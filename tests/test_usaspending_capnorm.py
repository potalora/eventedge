"""Cap-normalized USASpending, offline SEC crosswalk, and detail-lookup hygiene tests."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from tests.conftest import deny_live_sockets
from tradingagents.strategies._io import classify_cap_tier as common_tier
from tradingagents.strategies.data_sources import request_policy as rp
from tradingagents.strategies.data_sources import sec_issuer_crosswalk as sec_cw
from tradingagents.strategies.data_sources import usaspending_source as usa
from tradingagents.strategies.data_sources.award_identity import canonical_crosswalk_sha256
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.modules import govt_contracts as gc
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.govt_contracts import (
    GovtContractsStrategy,
    apply_cap_normalization,
    classify_cap_tier,
)
from tradingagents.strategies.orchestration.data_acquisition import (
    STRATEGY_REQUIRED_SOURCES,
    DataAcquisitionService,
)

SESSION_DATE = "2026-10-15"


@pytest.fixture(autouse=True)
def _no_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _contract(*, award_id: str, amount: float, recipient_name: str = "LOCKHEED MARTIN CORP",
              recipient_uei: str = "H7PNSVNN5827", identity_status: str = "search_recipient", **extra) -> dict:
    return {
        "award_id": award_id, "award_key": f"CONT_AWD_{award_id}_9700_NONE",
        "recipient_name": recipient_name, "recipient_uei": recipient_uei,
        "recipient_identity_status": identity_status,
        "recipient_identity_source": "https://api.usaspending.gov/api/v2/search/spending_by_award/",
        "amount": amount, "base_obligation_date": "2026-10-10",
        "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations",
        "observed_at": "2026-10-10T18:00:00+00:00", **extra,
    }


def _api_row(award_id: str, amount: float = 10_000_000, *, uei: str | None = "H7PNSVNN5827",
             name: str = "LOCKHEED MARTIN CORP", rec_id: str = "", idx: int | None = None) -> dict:
    row = {
        "Award ID": award_id, "generated_internal_id": f"CONT_{award_id}",
        "internal_id": idx if idx is not None else (abs(hash(award_id)) % 10000 + 1),
        "Base Obligation Date": "2026-10-10", "Recipient Name": name, "Recipient UEI": uei,
        "Award Amount": amount, "Awarding Agency": "DEPARTMENT OF DEFENSE",
        "Start Date": "2026-10-01", "Last Modified Date": "2026-10-10", "Description": "contract award",
    }
    if rec_id:
        row["recipient_id"] = rec_id
    return row


def _detail_resp(row: dict, *, uei: str, parent_uei: str | None = None, parent_name: str = "") -> httpx.Response:
    return httpx.Response(200, json={
        "generated_unique_award_id": row["generated_internal_id"], "id": row["internal_id"],
        "recipient": {
            "recipient_hash": row.get("recipient_id") or None,
            "recipient_uei": uei, "parent_recipient_uei": parent_uei, "parent_recipient_name": parent_name,
        },
    })


def _cw_doc(legal: dict[str, tuple[str, str]]) -> dict:
    return {
        "version": "test_cw_v1", "verified_uei_issuers": {}, "verified_uei_no_listed_target": {},
        "verified_legal_name_issuers": {
            name: {
                "cik": cik, "issuer_name": name,
                "provenance": ["https://data.sec.gov/files/company_tickers.json"],
                "reviewed_on": "2026-10-15", "ticker": ticker,
            }
            for name, (ticker, cik) in legal.items()
        },
    }


def test_legacy_default_parity_and_data_sources() -> None:
    strat = GovtContractsStrategy()
    assert strat.data_sources == ["usaspending"]
    assert tuple(strat.data_sources) == STRATEGY_REQUIRED_SOURCES["govt_contracts"]
    assert not hasattr(gc, "_admit_with_optional_tier_cap")
    assert "max_per_cap_tier" not in inspect.signature(apply_cap_normalization).parameters

    contracts = [
        _contract(award_id="SMALL", amount=5_000_000),
        _contract(award_id="BIG", amount=250_000_000),
        _contract(award_id="PRIV", amount=500_000_000, recipient_name="PRIVATE CO", recipient_uei="", identity_status="missing_native_recipient"),
    ]
    data = {"usaspending": {"data": {"contracts": contracts}}, "market_caps": {"LMT": 120e9}}
    imp = strat.screen(data, SESSION_DATE, {"analysis_budget": 5})
    exp = strat.screen(data, SESSION_DATE, {"scoring_mode": "absolute_legacy", "analysis_budget": 5})
    assert len(imp) == 1 and imp.admission_manifest == exp.admission_manifest
    assert imp.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1
    assert imp[0].ticker == "LMT" and imp[0].score == pytest.approx(0.25) and imp[0].journal_only is False
    assert not ({"scoring_mode", "cap_norm_status", "award_to_mcap", "market_cap", "cap_tier"} & set(imp[0].metadata))


@pytest.mark.parametrize("mcap,expected", [
    (1.0, "micro"), (299_999_999.99, "micro"), (300_000_000.0, "small"), (1_999_999_999.99, "small"),
    (2e9, "mid"), (9_999_999_999.99, "mid"), (10e9, "large"), (199_999_999_999.99, "large"),
    (200e9, "mega"), (None, "unknown"), (0, "unknown"), (-100e6, "unknown"), (float("nan"), "unknown"),
    (float("inf"), "unknown"), (True, "unknown"), ("500000000", "small"), (" 250000000 ", "micro"), ("bad", "unknown"),
])
def test_classify_cap_tier_boundaries(mcap, expected) -> None:
    assert classify_cap_tier(mcap) == expected
    mapped = "unknown" if common_tier(mcap) == "etf_or_unknown" else common_tier(mcap)
    assert classify_cap_tier(mcap) == mapped


def test_cap_normalized_scoring_filtering_and_pure_post_promotion() -> None:
    strat = GovtContractsStrategy()
    contracts = [
        _contract(award_id="TINY", amount=999_999, recipient_name="KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", recipient_uei="ABC123DEF456"),
        _contract(award_id="MEGA", amount=50_000_000, recipient_name="MICROSOFT CORPORATION", recipient_uei="ABC123DEF457"),
        _contract(award_id="KTOS", amount=25_000_000, recipient_name="KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", recipient_uei="ABC123DEF458"),
        _contract(award_id="PRM", amount=10_000_000, recipient_name="PERIMETER SOLUTIONS", recipient_uei="QGUQWSU5AHB4"),
        _contract(award_id="BAH", amount=25_000_000, recipient_name="BOOZ ALLEN HAMILTON INC.", recipient_uei="ABC123DEF459"),
    ]
    data = {
        "usaspending": {"data": {"contracts": contracts}},
        "market_caps": {"MSFT": 3e12, "KTOS": {"market_cap": 1e9}, "PRM": 1e8, "BAH": {"pre_session_market_cap": 5e9}},
    }
    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=AssertionError("no HTTP")):
        res = strat.screen(data, SESSION_DATE, {"scoring_mode": "cap_normalized", "analysis_budget": 10})
    assert [(c.ticker, round(c.score, 2), c.metadata["cap_tier"]) for c in res] == [
        ("PRM", 1.0, "micro"), ("KTOS", 0.5, "small"), ("BAH", 0.1, "mid")
    ]
    assert all(not c.journal_only and c.metadata["cap_norm_status"] == "scored" for c in res)

    # Pure post-screen promotion preserves non-mcap journal_only reasons and ranks verified missing mcap ahead.
    pre = strat.screen(
        {"usaspending": {"data": {"contracts": [
            _contract(award_id="KTOS-W", amount=20_000_000, recipient_name="KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", recipient_uei="ABC123DEF456"),
            _contract(award_id="MSFT-S", amount=20_000_000, recipient_name="MICROSOFT CORPORATION", recipient_uei="ABC123DEF457"),
            _contract(award_id="LMT-M", amount=20_000_000),
            _contract(award_id="PRIV", amount=500_000_000, recipient_name="PRIVATE CO", recipient_uei="", identity_status="missing_native_recipient"),
        ]}}},
        SESSION_DATE, {"scoring_mode": "cap_normalized", "analysis_budget": 10},
    )
    late_gd = Candidate(
        ticker="GD", date=SESSION_DATE, direction="long", score=0.0, journal_only=True,
        metadata={"contract_amount": 50_000_000, "award_id": "LATE-GD", "award_key": "CONT_LATE", "source": "usaspending",
                  "base_obligation_date": "2026-10-10", "observed_at": "2026-10-15T22:00:00+00:00",
                  "issuer_attribution": {"verified": True, "ticker": "GD"}, "non_actionable_reason": "late_signal"},
    )
    inputs = list(pre) + [late_gd]
    snap = deepcopy(inputs)
    post = apply_cap_normalization(inputs, {"KTOS": 8e8, "MSFT": 3e12, "GD": 2e9, "": 1e7}, budget=10)
    assert inputs == snap
    by_tk = {c.ticker: c for c in post}
    assert "MSFT" not in by_tk
    assert by_tk["KTOS"].journal_only is False and by_tk["KTOS"].score == pytest.approx(0.5)
    assert by_tk["LMT"].journal_only is True and by_tk["LMT"].metadata["non_actionable_reason"] == "missing_market_cap"
    assert by_tk["GD"].journal_only is True and by_tk["GD"].metadata["non_actionable_reason"] == "late_signal" and by_tk["GD"].score == pytest.approx(0.5)
    assert pre.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1


@pytest.mark.parametrize("bad_mcap", [None, 0, -5e8, float("nan"), float("inf"), True, "1000000000", 1e-320])
def test_invalid_market_cap_fails_closed(bad_mcap) -> None:
    c = _contract(award_id="BAD-MCAP", amount=50_000_000)
    c["pre_session_market_cap"] = 1e9 if bad_mcap is not None else None
    res = GovtContractsStrategy().screen(
        {"usaspending": {"data": {"contracts": [c]}}, "market_caps": {} if bad_mcap is None else {"LMT": bad_mcap}},
        SESSION_DATE, {"scoring_mode": "cap_normalized", "analysis_budget": 5},
    )
    assert len(res) == 1 and res[0].journal_only is True and res[0].score == 0.0
    assert res[0].metadata["cap_norm_status"] == "missing_market_cap" and res[0].metadata["market_cap"] is None


def test_ranking_tiebreak_duplicate_discovery_and_invalid_params() -> None:
    strat = GovtContractsStrategy()
    # Missing mcap ties rank by contract amount descending; verified ranks ahead of unverified.
    res = strat.screen(
        {"usaspending": {"data": {"contracts": [
            _contract(award_id="S-BA", amount=10_000_000, recipient_name="THE BOEING COMPANY", recipient_uei="WZWRLY4G3PL8"),
            _contract(award_id="L-LMT", amount=250_000_000),
            _contract(award_id="UNV", amount=900_000_000, recipient_name="UNLISTED", recipient_uei="", identity_status="missing_native_recipient"),
        ]}}},
        SESSION_DATE, {"scoring_mode": "cap_normalized", "analysis_budget": 2},
    )
    assert [c.ticker for c in res] == ["LMT", "BA"]

    # Duplicate discovery_id admission is order-invariant.
    c_low = Candidate(ticker="LMT", date="2026-10-10", event_key="ev1", metadata={"contract_amount": 10e6, "issuer_attribution": {"verified": True, "ticker": "LMT"}})
    c_high = Candidate(ticker="LMT", date="2026-10-10", event_key="ev1", metadata={"contract_amount": 50e6, "issuer_attribution": {"verified": True, "ticker": "LMT"}})
    fwd = apply_cap_normalization([c_low, c_high], {"LMT": 1e9}, budget=1)
    rev = apply_cap_normalization([c_high, c_low], {"LMT": 1e9}, budget=1)
    assert fwd[0].score == pytest.approx(1.0) and fwd.admission_manifest == rev.admission_manifest
    assert fwd.admission_manifest["excluded"][0]["reason"] == "analysis_budget"

    for bad in ({"scoring_mode": "cap_norm"}, {"scoring_mode": "cap_normalized", "min_award_amount": -1},
                {"scoring_mode": "cap_normalized", "min_award_to_mcap": float("nan")},
                {"scoring_mode": "cap_normalized", "full_score_ratio": 0}, {"scoring_mode": "cap_normalized", "full_score_ratio": True}):
        with pytest.raises(ValueError):
            strat.screen({"usaspending": {"data": {"contracts": []}}}, SESSION_DATE, bad)


@pytest.mark.parametrize("entry,expect_scored", [
    (1e9, True), ({"market_cap": 1e9}, True), ({"pre_session_market_cap": None, "market_cap": 1e9}, True),
    ({"pre_session_market_cap": -1, "market_cap": 1e9}, False), ({"pre_session_market_cap": None}, False),
    ({"market_cap": 1e9, "as_of_date": "2026-10-10"}, True), ({"market_cap": 1e9, "as_of_date": "2026-10-09"}, True),
    ({"market_cap": 1e9, "observed_at": "2026-10-10T18:00:00Z"}, True),
    ({"market_cap": 1e9, "as_of": "2026-10-10T21:00:00-04:00"}, True),
    ({"market_cap": 1e9, "observed_at": "2026-10-11T00:00:01Z"}, True),
    ({"market_cap": 1e9, "as_of_date": "2026-10-11"}, False),
    ({"market_cap": 1e9, "observed_at": "2026-10-11T04:00:01Z"}, False),
    ({"market_cap": 1e9, "as_of": "2026-10-10T12:00:00"}, False),
    ({"market_cap": 1e9, "as_of_date": ""}, False), ({"market_cap": 1e9, "as_of_date": None}, False),
])
def test_dated_market_cap_causality_and_edt_boundary(entry, expect_scored) -> None:
    cand = Candidate(
        ticker="LMT", date="2026-10-10",
        metadata={"contract_amount": 25_000_000, "award_id": "A1", "award_key": "CONT_A1", "source": "usaspending",
                  "base_obligation_date": "2026-10-09", "observed_at": "2026-10-09T18:00:00+00:00",
                  "issuer_attribution": {"verified": True, "ticker": "LMT"}},
    )
    out = apply_cap_normalization([cand], {"LMT": entry})
    assert len(out) == 1
    assert (out[0].journal_only is False and out[0].metadata["cap_norm_status"] == "scored") is expect_scored


@pytest.mark.parametrize("extra_meta,expect_scored", [
    ({"observed_at": "2026-08-01T12:00:00Z"}, False),
    ({"observed_at": "2026-07-01T12:00:00"}, False),
    ({"observed_at": "2026-07-01T18:00:00Z"}, True),
    ({"as_of_date": "2026-06-30", "observed_at": "2026-08-01T12:00:00Z"}, True),
    ({"as_of": "2026-06-30T15:00:00-04:00", "observed_at": "2026-08-01T12:00:00Z"}, True),
    ({"as_of_date": "2026-07-02", "observed_at": "2026-06-30T12:00:00Z"}, False),
    ({"as_of_date": None, "observed_at": "2026-06-30T12:00:00Z"}, False),
    ({}, True),
])
def test_embedded_and_nested_market_cap_causality(extra_meta, expect_scored) -> None:
    cand = Candidate(ticker="KTOS", date="2026-07-01", metadata={"contract_amount": 20_000_000, "market_cap": 1e9, **extra_meta})
    out = apply_cap_normalization([cand], market_caps=None)
    assert (out[0].metadata["cap_norm_status"] == "scored") is expect_scored


def test_two_phase_and_nested_outer_causal_dates_and_z_suffix_py310(monkeypatch) -> None:
    strat = GovtContractsStrategy()
    for extra, mcap, expect_key in (
        ({"market_cap": 1e8, "as_of_date": "2026-07-01"}, None, "as_of_date"),
        ({"market_cap": 1e8, "as_of": "2026-07-01T15:00:00-04:00"}, None, "as_of"),
        ({}, {"PRM": {"market_cap": 1e8, "observed_at": "2026-07-01T18:00:00Z"}}, "as_of_date"),
        ({"metadata": {"market_cap": 1e8, "as_of_date": "2026-07-01", "observed_at": "2026-07-02T12:00:00+00:00"}}, None, "as_of_date"),
    ):
        c = _contract(award_id="P2", amount=10_000_000, recipient_name="PERIMETER SOLUTIONS", recipient_uei="QGUQWSU5AHB4",
                      base_obligation_date="2026-06-30", observed_at="2026-07-02T12:00:00+00:00", **extra)
        p1 = strat.screen({"usaspending": {"data": {"contracts": [c]}}, **({"market_caps": mcap} if mcap else {})},
                          "2026-07-01", {"scoring_mode": "cap_normalized", "analysis_budget": None})
        p2 = apply_cap_normalization(p1, None, budget=3)
        assert p1[0].score == pytest.approx(1.0) and expect_key in p1[0].metadata
        assert p2[0].score == pytest.approx(1.0) and p2[0].journal_only is False

    # Undated nested market_cap validates outer causal dates across both phases.
    for outer, ok in (
        ({"observed_at": "2026-08-05T18:00:00+00:00"}, False),
        ({"observed_at": "2026-07-30T18:00:00Z", "as_of_date": "2026-08-05"}, False),
        ({"observed_at": "2026-08-05T18:00:00+00:00", "as_of_date": "2026-07-30"}, True),
    ):
        c = _contract(award_id="NEST", amount=50_000_000, recipient_name="PERIMETER SOLUTIONS", recipient_uei="QGUQWSU5AHB4",
                      base_obligation_date="2026-07-30", metadata={"market_cap": 1e9}, **outer)
        p1 = strat.screen({"usaspending": {"data": {"contracts": [c]}}}, "2026-07-31", {"scoring_mode": "cap_normalized", "analysis_budget": None})
        p2 = apply_cap_normalization(p1, None, budget=3)
        assert (p1[0].metadata["cap_norm_status"] == "scored") is ok
        assert (p2[0].metadata["cap_norm_status"] == "scored") is ok

    # Z/z suffix parsing via parse_utc_timestamp (Py 3.10 safe); naive/empty/datetime rejected.
    assert "datetime.fromisoformat" not in inspect.getsource(GovtContractsStrategy.screen)
    for ts in ("2026-07-31T14:00:00Z", "2026-07-31T14:00:00z"):
        c = _contract(award_id="Z", amount=25_000_000, recipient_name="PERIMETER SOLUTIONS", recipient_uei="QGUQWSU5AHB4",
                      base_obligation_date="2026-07-30", observed_at=ts)
        assert len(strat.screen({"usaspending": {"data": {"contracts": [c]}}}, "2026-07-31", {})) == 1
    for bad in ("2026-07-31T14:00:00", "", None, datetime(2026, 7, 31, 14, 0, tzinfo=timezone.utc)):
        c = _contract(award_id="B", amount=25_000_000, recipient_name="PERIMETER SOLUTIONS", recipient_uei="QGUQWSU5AHB4",
                      base_obligation_date="2026-07-30", observed_at=bad)
        assert len(strat.screen({"usaspending": {"data": {"contracts": [c]}}}, "2026-07-31", {})) == 0


def test_external_crosswalk_and_sec_builder_guards(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(rp, "PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _s: None)
    strat = GovtContractsStrategy()

    doc = _cw_doc({"ORBITAL WIDGETS INC": ("OWID", "0001999999")})
    cw_path = tmp_path / "custom_cw.json"
    cw_path.write_text(json.dumps(doc), encoding="utf-8")
    digest = canonical_crosswalk_sha256(doc)
    for bad in ({"crosswalk_path": str(cw_path)}, {"crosswalk_sha256": digest},
                {"crosswalk_path": str(cw_path), "crosswalk_sha256": "0" * 64}):
        with pytest.raises(ValueError):
            strat.screen({"usaspending": {"data": {"contracts": []}}}, SESSION_DATE, bad)

    contracts = [
        _contract(award_id="OK", amount=5_000_000, recipient_name="ORBITAL WIDGETS, INC.", recipient_uei="ABCD1234EFGH"),
        _contract(award_id="NO-UEI", amount=5_000_000, recipient_name="ORBITAL WIDGETS, INC.", recipient_uei=""),
        _contract(award_id="SUBSTR", amount=5_000_000, recipient_name="ORBITAL WIDGETS INC SERVICES", recipient_uei="ABCD1234EFGI"),
        _contract(award_id="FAIL", amount=5_000_000, recipient_name="ORBITAL WIDGETS, INC.", recipient_uei="ABCD1234EFGJ", identity_status="lookup_failed"),
    ]
    res = strat.screen(
        {"usaspending": {"data": {"contracts": contracts}}, "market_caps": {"OWID": 2e8}},
        SESSION_DATE, {"scoring_mode": "cap_normalized", "crosswalk_path": str(cw_path), "crosswalk_sha256": digest},
    )
    assert [(c.metadata["award_id"], c.ticker, c.score) for c in res] == [("OK", "OWID", pytest.approx(0.5))]
    assert res.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 2
    assert res.admission_manifest["scope_exclusions"]["lookup_failed"] == 1

    # SEC crosswalk builder: User-Agent required, ambiguous omitted, repo-root & symlink write blocked, 503 retried, strict JSON.
    monkeypatch.delenv(sec_cw.SEC_USER_AGENT_ENV, raising=False)
    with pytest.raises(SourceFetchError, match="EVENTEDGE_SEC_USER_AGENT"):
        sec_cw.fetch_sec_company_tickers()
    monkeypatch.setenv(sec_cw.SEC_USER_AGENT_ENV, "EventEdgeResearch research@example.com")

    sample = {
        "0": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet Inc."},
        "1": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet, Inc."},
        "2": {"cik_str": 1999001, "ticker": "NOVL", "title": "Novel Defense Systems, Inc."},
        "3": {"cik_str": "bad", "ticker": "BAD", "title": "Broken Corp"},
    }
    attempts = {"n": 0}

    def retry_transport(_u, **_kw):
        attempts["n"] += 1
        return httpx.Response(503, text="busy") if attempts["n"] == 1 else httpx.Response(200, content=json.dumps(sample).encode())

    raw = sec_cw.fetch_sec_company_tickers(transport=retry_transport)
    assert attempts["n"] == 2
    built = sec_cw.build_sec_legal_name_crosswalk(raw, base_crosswalk=_cw_doc({}), reviewed_on="2026-10-15")
    assert "ALPHABET INC" not in built["verified_legal_name_issuers"]
    assert built["verified_legal_name_issuers"]["NOVEL DEFENSE SYSTEMS INC"]["ticker"] == "NOVL"
    with pytest.raises(ValueError, match="inside repository tree"):
        sec_cw.write_sec_crosswalk(built, sec_cw.REPO_ROOT / "config" / "bad.json")
    escape = tmp_path / "link.json"
    escape.symlink_to(sec_cw.REPO_ROOT / "bad.json")
    with pytest.raises(ValueError, match="symlink"):
        sec_cw.write_sec_crosswalk(built, escape)
    out_path, sidecar, out_sha = sec_cw.write_sec_crosswalk(built, tmp_path / "sec.json")
    assert hashlib.sha256(out_path.read_bytes()).hexdigest() == out_sha
    assert sidecar.read_text(encoding="utf-8") == f"{out_sha}  {out_path.name}\n"

    for raw_bad in (b"[]", b'{"a": NaN}', b'{"0": {}, "0": {}}'):
        with pytest.raises(SourceFetchError) as err:
            sec_cw.fetch_sec_company_tickers(transport=lambda _u, b=raw_bad, **_kw: httpx.Response(200, content=b))
        assert err.value.reason_code == "invalid_response"


def test_usaspending_pagination_validation_budget_and_lookup_hygiene(monkeypatch) -> None:
    monkeypatch.setattr(rp, "PROVIDER_LIMITS", {})
    source = usa.USASpendingSource()
    assert inspect.signature(source.get_recent_large_contracts).parameters["min_amount"].default == 50_000_000
    assert inspect.signature(source.get_recent_large_contracts).parameters["max_pages"].default == 200
    assert "award_cache" not in inspect.getsource(usa.USASpendingSource)

    # Validation guards for min_amount, max_pages, max_detail_lookups, budget_seconds.
    for kw in ({"min_amount": -1}, {"min_amount": True}, {"max_pages": 0}, {"max_pages": 1001},
               {"max_detail_lookups": -1}, {"budget_seconds": 0}, {"budget_seconds": float("nan")}):
        with pytest.raises(SourceFetchError) as err:
            source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, **kw)
        assert err.value.reason_code == "invalid_response"

    # Pagination limit fails closed with partial_data; zero min_amount preserved through fetch().
    seen: list[dict] = []

    def paged_req(_p, _m, _u, **kw):
        seen.append(kw["json"])
        pg = kw["json"]["page"]
        return httpx.Response(200, json={"results": [_api_row(f"P{pg}", amount=1_500_000)], "page_metadata": {"page": pg, "hasNext": pg < 3}})

    with patch.object(usa, "provider_request", side_effect=paged_req):
        with pytest.raises(SourceFetchError) as err:
            source.get_recent_large_contracts(min_amount=1_000_000, days_back=10, as_of=SESSION_DATE, max_pages=2)
        assert err.value.reason_code == "invalid_response" and len(err.value.partial_data["contracts"]) == 2
        full = source.get_recent_large_contracts(min_amount=1_000_000, days_back=10, as_of=SESSION_DATE, max_pages=3)
        assert len(full) == 3 and full.coverage["complete"] is True
        seen.clear()
        assert "error" not in source.fetch({"method": "recent_large_contracts", "min_amount": 0, "as_of": SESSION_DATE, "max_pages": 3})
        assert seen[0]["filters"]["award_amounts"] == [{"lower_bound": 0}]

    # Outer provider budget is narrowed by smaller budget_seconds, never extended by larger.
    monkeypatch.setattr(rp, "PROVIDER_LIMITS", {"usaspending": ((1, 0.5),)})
    dls: list[float] = []
    with patch.object(usa, "provider_request", side_effect=lambda *_a, **_kw: (
        dls.append(rp.current_provider_deadline("usaspending") - time.monotonic()),
        httpx.Response(200, json={"results": [], "page_metadata": {"page": 1, "hasNext": False}}),
    )[1]):
        with rp.provider_budget("usaspending", time.monotonic() + 60.0):
            source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, max_pages=1000, budget_seconds=500.0)
            assert dls[-1] <= 60.5
            source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, max_pages=1000, budget_seconds=15.0)
            assert dls[-1] <= 15.5


def test_usaspending_detail_dedup_cap_sibling_identity_and_conflict(monkeypatch) -> None:
    monkeypatch.setattr(rp, "PROVIDER_LIMITS", {})
    source = usa.USASpendingSource()

    # Dedup + cap + partial error surfaced via DataAcquisitionService + repeated award_key rejected.
    rows = [
        _api_row("U1", 2e6, uei="AAAA1111AAAA", name="PRIV A", idx=1001),
        _api_row("U2", 2e6, uei="AAAA1111AAAA", name="PRIV A", idx=1002),
        _api_row("U3", 2e6, uei="BBBB2222BBBB", name="PRIV B", idx=1003),
        _api_row("U4", 2e6, uei="CCCC3333CCCC", name="PRIV C", idx=1004),
    ]
    gets: list[str] = []

    def cap_req(_p, m, u, **_kw):
        if m.upper() == "POST":
            return httpx.Response(200, json={"results": rows, "page_metadata": {"page": 1, "hasNext": False}})
        gets.append(u)
        return _detail_resp(rows[0], uei="AAAA1111AAAA", parent_name="PRIV A") if "CONT_U1" in u else httpx.Response(404, json={})

    with patch.object(usa, "provider_request", side_effect=cap_req):
        res = source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000, max_detail_lookups=2)
    assert len(gets) == 2 and res[3]["recipient_identity_status"] == "lookup_skipped"
    assert res.coverage["issuer_attribution"]["detail_lookups_deduplicated"] == 1
    assert res.coverage["issuer_attribution"]["detail_lookups_skipped"] == 1

    class _Capped(usa.USASpendingSource):
        def get_recent_large_contracts(self, *a, **kw):
            return super().get_recent_large_contracts(*a, max_detail_lookups=2, **kw)

    with patch.object(usa, "provider_request", side_effect=cap_req):
        payload = DataAcquisitionService(
            {"usaspending": {"scoring_mode": "cap_normalized"}},
            registry=SimpleNamespace(get=lambda n: _Capped() if n == "usaspending" else None),
        ).fetch_usaspending_data(SESSION_DATE)
    assert "cap exceeded" in payload["error"] and payload["_coverage"]["status"] == "partial"

    # Lookup failure is never cached across retries; lookup_failed/lookup_skipped fail closed.
    retry_row = _api_row("R1", 60e6, uei="SIBR11111111", name="ACCENTURE SUB LLC", idx=77)
    cnt = {"get": 0}

    def retry_req(_p, m, _u, **_kw):
        if m == "POST":
            return httpx.Response(200, json={"results": [retry_row], "page_metadata": {"page": 1, "hasNext": False}})
        cnt["get"] += 1
        if cnt["get"] == 1:
            raise SourceFetchError("timeout", reason_code="timeout")
        return _detail_resp(retry_row, uei="SIBR11111111", parent_uei="C47BNA8GM833", parent_name="ACCENTURE PLC")

    with patch.object(usa, "provider_request", side_effect=retry_req):
        r1 = source.get_recent_large_contracts(as_of=SESSION_DATE)
        r2 = source.get_recent_large_contracts(as_of=SESSION_DATE)
    assert r1[0]["recipient_identity_status"] == "lookup_failed" and r2[0]["recipient_identity_status"] == "native_award_verified"
    assert not hasattr(source, "_cache")

    # Normalized name keying prevents negative-cache hiding parent conflict on same-UEI sibling.
    c1 = _api_row("C1", 5e6, uei="UUUUUUUUUUU1", name="BETA INC", idx=2001)
    c2 = _api_row("C2", 5e6, uei="UUUUUUUUUUU1", name="ACME CORP", idx=2002)
    c3 = _api_row("C3", 5e6, uei="UUUUUUUUUUU1", name="  beta inc  ", idx=2003)
    by_awd = {r["generated_internal_id"]: r for r in (c1, c2, c3)}
    cw = _cw_doc({"BETA INC": ("BETA", "0002000001"), "ACME CORP": ("ACME", "0002000002")})
    with patch.object(usa, "provider_request", side_effect=lambda _p, m, u, **_kw: (
        httpx.Response(200, json={"results": [c1, c2, c3], "page_metadata": {"page": 1, "hasNext": False}})
        if m == "POST" else _detail_resp(by_awd[next(k for k in by_awd if k in u)], uei="UUUUUUUUUUU1", parent_name="BETA INC")
    )):
        sib = source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000)
    assert gc.resolve_govt_contract_issuer(sib[0], crosswalk=cw)["verified"] is True
    assert gc.resolve_govt_contract_issuer(sib[1], crosswalk=cw)["reason"] == "conflicting_recipient_issuer"
    assert gc.resolve_govt_contract_issuer(sib[2], crosswalk=cw)["verified"] is True
    for st in ("lookup_failed", "lookup_skipped"):
        blk = gc.resolve_govt_contract_issuer({"recipient_name": "BETA INC", "recipient_uei": "UUUUUUUUUUU1", "recipient_identity_status": st}, crosswalk=cw)
        assert blk["verified"] is False and blk["reason"] == "unverified_recipient_issuer"


def test_usaspending_partial_lookup_threshold_parity_and_detail_cap_config() -> None:
    """DC-M1: >= max(2, ceil(0.25*n)) lookup failures fail closed in BOTH layers; max_detail_lookups=300 default."""
    from datetime import date
    from tradingagents.strategies.config import GenerationConfig, USASpendingConfig
    from tradingagents.strategies.orchestration import staging_core as _sc

    assert usa.DEFAULT_MAX_DETAIL_LOOKUPS == 300
    assert USASpendingConfig().max_detail_lookups == 300

    class _CList(list):
        def __init__(self, items, coverage):
            super().__init__(items)
            self.coverage = coverage

    def _cov(lf: int, attempted: int) -> dict[str, Any]:
        return {
            "mode": "exhaustive_window",
            "complete": True,
            "issuer_attribution": {
                "complete": lf == 0,
                "unresolved": lf,
                "lookup_failures": lf,
                "detail_lookups_performed": attempted,
                "identity_mismatches": 0,
                "detail_lookups_skipped": 0,
            },
        }

    seen_caps: list[int | None] = []

    class _StubUSA(usa.USASpendingSource):
        def __init__(self, cov):
            super().__init__()
            self._cov = cov

        def get_recent_large_contracts(self, **kw):
            seen_caps.append(kw.get("max_detail_lookups"))
            return _CList([{"award_id": "A1", "amount": 50_000_000.0}], self._cov)

    # (lookup_failures, attempted, expect_fail_closed)
    cases = [
        (1, 2, False),   # 1 < max(2, ceil(0.5))=2 -> isolated
        (2, 2, True),    # all failed -> fail closed
        (1, 8, False),   # 1 < max(2, 2)=2 -> isolated
        (2, 8, True),    # 2 >= max(2, ceil(2.0))=2 -> fail closed
        (2, 10, False),  # 2 < max(2, ceil(2.5))=3 -> isolated
        (3, 10, True),   # 3 >= max(2, ceil(2.5))=3 -> fail closed
    ]
    for lf, attempted, expect_fail in cases:
        cov = _cov(lf, attempted)
        svc = DataAcquisitionService(
            GenerationConfig(),
            registry=SimpleNamespace(get=lambda n, _c=cov: _StubUSA(_c) if n == "usaspending" else None),
        )
        payload = svc.fetch_usaspending_data("2026-08-10")
        cont = _sc.classify_tier2_containment(
            strategy_name="govt_contracts",
            candidates=[],
            session=date(2026, 8, 10),
            base_provider_errors={},
            admission_manifest={"scope_exclusions": {"lookup_failed": lf}},
            usaspending_coverage=cov,
        )
        if expect_fail:
            assert payload.get("error") and payload["_coverage"]["status"] == "partial", (lf, attempted)
            assert cont.blocking_provider_errors == {"analysis": "required_evidence_unavailable"}, (lf, attempted)
        else:
            assert "error" not in payload, (lf, attempted)
            assert cont.blocking_provider_errors == {} and "lookup_failed" in cont.non_actionable_reasons, (lf, attempted)

    # Custom USASpendingConfig.max_detail_lookups threads into get_recent_large_contracts.
    seen_caps.clear()
    DataAcquisitionService(
        GenerationConfig(usaspending=USASpendingConfig(max_detail_lookups=450)),
        registry=SimpleNamespace(get=lambda n: _StubUSA(_cov(0, 5)) if n == "usaspending" else None),
    ).fetch_usaspending_data("2026-08-10")
    assert seen_caps == [450]


@pytest.mark.parametrize("bad_kind", ["conflicting_recipient_issuer", "lookup_skipped"])
def test_govt_contracts_systemic_fault_fails_closed_even_when_budget_3_full(bad_kind: str) -> None:
    """ST-B3: systemic conflicting_recipient_issuer / lookup_skipped below budget=3 cutoff still fails closed."""
    from datetime import date
    from tradingagents.strategies.orchestration import staging_core as _sc

    session = date(2026, 8, 10)
    cw = gc.load_govt_contracts_crosswalk()["verified_uei_issuers"]
    seen_tk: set[str] = set()
    listed_rows: list[dict[str, Any]] = []
    caps: dict[str, dict[str, Any]] = {}
    for uei, meta in cw.items():
        if meta["ticker"] in seen_tk:
            continue
        seen_tk.add(meta["ticker"])
        idx = len(listed_rows)
        listed_rows.append(
            {
                "award_id": f"AWD-LIST-{idx}",
                "award_key": f"k-list-{idx}",
                "amount": float(100_000_000 - idx * 5_000_000),
                "base_obligation_date": session.isoformat(),
                "observed_at": f"{session.isoformat()}T14:00:00Z",
                "award_scope": "new_awards_only",
                "amount_basis": "cumulative_award_obligations",
                "recipient_name": meta["issuer_name"],
                "recipient_uei": uei,
                "recipient_identity_status": "native_award_verified",
            }
        )
        caps[meta["ticker"]] = {"market_cap": 1_000_000_000.0, "as_of_date": session.isoformat()}
        if len(listed_rows) == 4:
            break

    if bad_kind == "conflicting_recipient_issuer":
        bad_row = {
            **listed_rows[0],
            "award_id": "AWD-BAD-CONF",
            "award_key": "k-bad-conf",
            "amount": 20_000_000.0,
            "parent_recipient_uei": listed_rows[1]["recipient_uei"],
        }
        cov = {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "unresolved": 1, "lookup_failures": 0}}
    else:
        bad_row = {
            **listed_rows[0],
            "award_id": "AWD-BAD-SKIP",
            "award_key": "k-bad-skip",
            "amount": 20_000_000.0,
            "recipient_uei": "ZZZZZZZZZZZZ",
            "recipient_name": "SKIPPED CONTRACTOR LLC",
            "recipient_identity_status": "lookup_skipped",
        }
        cov = {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "unresolved": 1, "lookup_failures": 0, "detail_lookups_skipped": 1}}

    pop = gc.GovtContractsStrategy().screen(
        {"usaspending": {"data": {"contracts": [*listed_rows, bad_row]}, "coverage": cov}, "market_caps": caps},
        session.isoformat(),
        {"scoring_mode": "cap_normalized", "analysis_budget": 3},
    )
    assert pop.admission_manifest["scope_exclusions"][bad_kind] == 1
    cont = _sc.classify_tier2_containment(
        strategy_name="govt_contracts",
        candidates=pop,
        session=session,
        base_provider_errors={},
        admission_manifest=pop.admission_manifest,
        usaspending_coverage=cov,
    )
    assert cont.blocking_provider_errors == {"analysis": "required_evidence_unavailable"}
