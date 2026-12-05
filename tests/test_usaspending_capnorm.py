"""Behavior tests for Slice S3: cap-normalized USASpending & offline SEC crosswalk."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import inspect
import json
import math
from unittest.mock import patch

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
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
from tradingagents.strategies.orchestration.data_acquisition import STRATEGY_REQUIRED_SOURCES

SESSION_DATE = "2026-10-15"


@pytest.fixture(autouse=True)
def _no_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _contract(
    *,
    award_id: str,
    amount: float,
    recipient_name: str = "LOCKHEED MARTIN CORP",
    recipient_uei: str = "H7PNSVNN5827",
    identity_status: str = "search_recipient",
    **extra,
) -> dict:
    return {
        "award_id": award_id,
        "award_key": f"CONT_AWD_{award_id}_9700_NONE",
        "recipient_name": recipient_name,
        "recipient_uei": recipient_uei,
        "recipient_identity_status": identity_status,
        "recipient_identity_source": "https://api.usaspending.gov/api/v2/search/spending_by_award/",
        "amount": amount,
        "base_obligation_date": "2026-10-10",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "observed_at": "2026-10-10T18:00:00+00:00",
        **extra,
    }


def _api_row(award_id: str, amount: float = 10_000_000) -> dict:
    return {
        "Award ID": award_id,
        "generated_internal_id": f"CONT_AWD_{award_id}_9700",
        "internal_id": hash(award_id) & 0xFFFF or 1,
        "Base Obligation Date": "2026-10-10",
        "Recipient Name": "LOCKHEED MARTIN CORP",
        "Recipient UEI": "H7PNSVNN5827",
        "Award Amount": amount,
        "Awarding Agency": "DEPARTMENT OF DEFENSE",
        "Start Date": "2026-10-01",
        "Last Modified Date": "2026-10-10",
        "Description": "contract award",
    }


# ---------------------------------------------------------------------------
# T3 parity & legacy default preservation
# ---------------------------------------------------------------------------


def test_data_sources_matches_required_sources_parity():
    strategy = GovtContractsStrategy()
    assert strategy.data_sources == ["usaspending"]
    assert tuple(strategy.data_sources) == STRATEGY_REQUIRED_SOURCES["govt_contracts"]


def test_absolute_legacy_default_is_identical_and_adds_no_cap_norm_keys():
    strategy = GovtContractsStrategy()
    contracts = [
        _contract(award_id="SMALL-DROP", amount=5_000_000),
        _contract(award_id="BIG-LMT", amount=250_000_000),
        _contract(
            award_id="UNKNOWN-BIG",
            amount=500_000_000,
            recipient_name="PRIVATE CONTRACTOR LLC",
            recipient_uei="",
            identity_status="missing_native_recipient",
        ),
    ]
    data = {"usaspending": {"data": {"contracts": contracts}}, "market_caps": {"LMT": 120_000_000_000}}

    implicit = strategy.screen(data, SESSION_DATE, {"analysis_budget": 5})
    explicit = strategy.screen(
        data, SESSION_DATE, {"scoring_mode": "absolute_legacy", "analysis_budget": 5}
    )

    assert len(implicit) == 2
    assert [(c.ticker, c.score, c.raw_signal_score, c.journal_only, c.metadata) for c in implicit] == [
        (c.ticker, c.score, c.raw_signal_score, c.journal_only, c.metadata) for c in explicit
    ]
    assert implicit.admission_manifest == explicit.admission_manifest
    assert implicit[0].ticker == "LMT"
    assert implicit[0].score == pytest.approx(0.25)
    assert implicit[0].journal_only is False
    for forbidden in ("scoring_mode", "cap_norm_status", "award_to_mcap", "market_cap", "cap_tier"):
        assert forbidden not in implicit[0].metadata


# ---------------------------------------------------------------------------
# Cap-tier classification & cap-normalized scoring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "market_cap,expected",
    [
        (1.0, "micro"),
        (299_999_999.99, "micro"),
        (300_000_000.0, "small"),
        (1_999_999_999.99, "small"),
        (2_000_000_000.0, "mid"),
        (9_999_999_999.99, "mid"),
        (10_000_000_000.0, "large"),
        (199_999_999_999.99, "large"),
        (200_000_000_000.0, "mega"),
        (None, "unknown"),
        (0, "unknown"),
        (-100_000_000, "unknown"),
        (float("nan"), "unknown"),
        (float("inf"), "unknown"),
        (True, "unknown"),
        ("500000000", "unknown"),
    ],
)
def test_classify_cap_tier_boundaries(market_cap, expected):
    assert classify_cap_tier(market_cap) == expected


def test_cap_normalized_filters_and_scores_by_award_to_mcap():
    strategy = GovtContractsStrategy()
    contracts = [
        # Below $1M default cap-norm floor -> filtered out
        _contract(
            award_id="TINY",
            amount=999_999,
            recipient_name="KRATOS DEFENSE & SECURITY SOLUTIONS, INC.",
            recipient_uei="ABC123DEF456",
        ),
        # Mega-cap MSFT ($3T) winning $50M -> ratio 1.67e-5 < 0.005 -> filtered out
        _contract(
            award_id="MEGA-MSFT",
            amount=50_000_000,
            recipient_name="MICROSOFT CORPORATION",
            recipient_uei="ABC123DEF457",
        ),
        # Small-cap KTOS ($1B) winning $25M -> ratio 0.025 -> score 0.5
        _contract(
            award_id="SMALL-KTOS",
            amount=25_000_000,
            recipient_name="KRATOS DEFENSE & SECURITY SOLUTIONS, INC.",
            recipient_uei="ABC123DEF458",
        ),
        # Micro-cap PRM ($100M) winning $10M -> ratio 0.10 >= 0.05 -> score clamped to 1.0
        _contract(
            award_id="MICRO-PRM",
            amount=10_000_000,
            recipient_name="PERIMETER SOLUTIONS",
            recipient_uei="QGUQWSU5AHB4",
        ),
        # Mid-cap BAH ($5B) at exact boundary $25M -> ratio 0.005 -> score 0.1
        _contract(
            award_id="MID-BAH",
            amount=25_000_000,
            recipient_name="BOOZ ALLEN HAMILTON INC.",
            recipient_uei="ABC123DEF459",
        ),
    ]
    data = {
        "usaspending": {"data": {"contracts": contracts}},
        "market_caps": {
            "MSFT": 3_000_000_000_000,
            "KTOS": {"market_cap": 1_000_000_000},
            "PRM": 100_000_000,
            "BAH": {"pre_session_market_cap": 5_000_000_000},
        },
    }

    with patch("tradingagents.strategies.http_client.httpx_request", side_effect=AssertionError("no live HTTP")):
        result = strategy.screen(
            data,
            SESSION_DATE,
            {"scoring_mode": "cap_normalized", "analysis_budget": 10},
        )

    assert [c.ticker for c in result] == ["PRM", "KTOS", "BAH"]
    prm, ktos, bah = result
    assert prm.score == pytest.approx(1.0)
    assert prm.raw_signal_score == pytest.approx(1.0)
    assert prm.journal_only is False
    assert prm.metadata["award_to_mcap"] == pytest.approx(0.10)
    assert prm.metadata["market_cap"] == pytest.approx(100_000_000.0)
    assert prm.metadata["cap_tier"] == "micro"
    assert prm.metadata["cap_norm_status"] == "scored"

    assert ktos.score == pytest.approx(0.5)
    assert ktos.metadata["award_to_mcap"] == pytest.approx(0.025)
    assert ktos.metadata["cap_tier"] == "small"

    assert bah.score == pytest.approx(0.1)
    assert bah.metadata["award_to_mcap"] == pytest.approx(0.005)
    assert bah.metadata["cap_tier"] == "mid"


@pytest.mark.parametrize(
    "bad_mcap",
    [None, 0, -500_000_000, float("nan"), float("inf"), float("-inf"), True, "1000000000", 1e-320],
)
def test_missing_or_invalid_market_cap_fails_closed_without_imputing_zero(bad_mcap):
    strategy = GovtContractsStrategy()
    contract = _contract(award_id="LMT-BAD-MCAP", amount=50_000_000)
    market_caps = {} if bad_mcap is None else {"LMT": bad_mcap}
    # Explicit bad entry in market_caps must override any fallback on contract
    contract["pre_session_market_cap"] = 1_000_000_000 if bad_mcap is not None else None

    result = strategy.screen(
        {"usaspending": {"data": {"contracts": [contract]}}, "market_caps": market_caps},
        SESSION_DATE,
        {"scoring_mode": "cap_normalized", "analysis_budget": 5},
    )

    assert len(result) == 1
    cand = result[0]
    assert cand.ticker == "LMT"
    assert cand.journal_only is True
    assert cand.metadata["non_actionable_reason"] == "missing_market_cap"
    assert cand.metadata["cap_norm_status"] == "missing_market_cap"
    assert cand.metadata["market_cap"] is None
    assert cand.metadata["award_to_mcap"] is None
    assert cand.metadata["cap_tier"] == "unknown"
    assert math.isfinite(cand.score) and cand.score == 0.0


def test_verified_missing_mcap_ranks_ahead_of_unverified_contractor():
    strategy = GovtContractsStrategy()
    contracts = [
        _contract(
            award_id="UNVERIFIED",
            amount=500_000_000,
            recipient_name="UNLISTED PRIVATE CO",
            recipient_uei="",
            identity_status="missing_native_recipient",
        ),
        _contract(award_id="VERIFIED-BA", amount=20_000_000, recipient_name="THE BOEING COMPANY", recipient_uei="WZWRLY4G3PL8"),
    ]
    result = strategy.screen(
        {"usaspending": {"data": {"contracts": contracts}}},
        SESSION_DATE,
        {"scoring_mode": "cap_normalized", "analysis_budget": 1},
    )
    assert len(result) == 1
    assert result[0].ticker == "BA"
    assert result[0].journal_only is True
    assert result[0].metadata["cap_norm_status"] == "missing_market_cap"

    both = strategy.screen(
        {"usaspending": {"data": {"contracts": contracts}}},
        SESSION_DATE,
        {"scoring_mode": "cap_normalized", "analysis_budget": 5},
    )
    assert [c.ticker for c in both] == ["BA", ""]
    assert both[1].metadata["non_actionable_reason"] == "unverified_recipient_issuer"
    assert both[1].metadata["cap_norm_status"] == "unverified_issuer"


def test_apply_cap_normalization_is_pure_and_promotes_post_screen_candidates():
    strategy = GovtContractsStrategy()
    contracts = [
        _contract(award_id="KTOS-WIN", amount=20_000_000, recipient_name="KRATOS DEFENSE & SECURITY SOLUTIONS, INC.", recipient_uei="ABC123DEF456"),
        _contract(award_id="MSFT-SMALL", amount=20_000_000, recipient_name="MICROSOFT CORPORATION", recipient_uei="ABC123DEF457"),
        _contract(award_id="LMT-STILL-MISSING", amount=20_000_000),
        _contract(award_id="PRIV", amount=20_000_000, recipient_name="PRIVATE CO", recipient_uei="", identity_status="missing_native_recipient"),
    ]
    pre_screen = strategy.screen(
        {"usaspending": {"data": {"contracts": contracts}}},
        SESSION_DATE,
        {"scoring_mode": "cap_normalized", "analysis_budget": 10},
    )
    late_verified = Candidate(
        ticker="GD",
        date=SESSION_DATE,
        direction="long",
        score=0.0,
        journal_only=True,
        metadata={
            "contract_amount": 50_000_000,
            "award_id": "LATE-GD",
            "award_key": "CONT_AWD_LATE_GD",
            "source": "usaspending",
            "base_obligation_date": "2026-10-10",
            "observed_at": "2026-10-15T22:00:00+00:00",
            "issuer_attribution": {"verified": True, "ticker": "GD"},
            "non_actionable_reason": "late_signal",
        },
    )
    inputs = list(pre_screen) + [late_verified]
    snapshot = deepcopy(inputs)

    post = apply_cap_normalization(
        inputs,
        {"KTOS": 800_000_000, "MSFT": 3_000_000_000_000, "GD": 2_000_000_000, "": 10_000_000},
        budget=10,
    )

    # Pure: inputs are untouched
    assert inputs == snapshot

    by_ticker = {c.ticker: c for c in post}
    assert "MSFT" not in by_ticker  # filtered below 0.005 ratio
    assert by_ticker["KTOS"].journal_only is False
    assert "non_actionable_reason" not in by_ticker["KTOS"].metadata
    assert by_ticker["KTOS"].score == pytest.approx(0.5)
    assert by_ticker["KTOS"].metadata["cap_tier"] == "small"

    assert by_ticker["LMT"].journal_only is True
    assert by_ticker["LMT"].metadata["non_actionable_reason"] == "missing_market_cap"

    assert by_ticker[""].journal_only is True
    assert by_ticker[""].metadata["non_actionable_reason"] == "unverified_recipient_issuer"

    # Non-market-cap journal_only reason must NOT be cleared on enrichment
    assert by_ticker["GD"].journal_only is True
    assert by_ticker["GD"].metadata["non_actionable_reason"] == "late_signal"
    assert by_ticker["GD"].score == pytest.approx(0.5)


def test_unreachable_tier_cap_helper_removed():
    assert_worktree_import(gc)
    assert not hasattr(gc, "_admit_with_optional_tier_cap")
    assert "max_per_cap_tier" not in inspect.signature(apply_cap_normalization).parameters


@pytest.mark.parametrize(
    "bad_params",
    [
        {"scoring_mode": "cap_norm"},
        {"scoring_mode": "cap_normalized", "min_award_amount": -1},
        {"scoring_mode": "cap_normalized", "min_award_to_mcap": float("nan")},
        {"scoring_mode": "cap_normalized", "full_score_ratio": 0},
        {"scoring_mode": "cap_normalized", "full_score_ratio": True},
    ],
)
def test_invalid_cap_norm_params_fail_closed(bad_params):
    with pytest.raises(ValueError):
        GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": []}}}, SESSION_DATE, bad_params)


# ---------------------------------------------------------------------------
# External crosswalk override & offline SEC crosswalk builder
# ---------------------------------------------------------------------------


def test_external_crosswalk_requires_both_path_and_matching_sha256(tmp_path):
    strategy = GovtContractsStrategy()
    doc = {
        "version": "custom_test_v1",
        "verified_uei_issuers": {},
        "verified_uei_no_listed_target": {},
        "verified_legal_name_issuers": {
            "ORBITAL WIDGETS INC": {
                "cik": "0001999999",
                "issuer_name": "ORBITAL WIDGETS, INC.",
                "provenance": ["https://data.sec.gov/files/company_tickers.json"],
                "reviewed_on": "2026-10-15",
                "ticker": "OWID",
            }
        },
    }
    cw_path = tmp_path / "custom_cw.json"
    cw_path.write_text(json.dumps(doc), encoding="utf-8")
    digest = canonical_crosswalk_sha256(doc)

    # Missing sha256, missing path, malformed sha256, wrong sha256 all fail closed
    for bad in (
        {"crosswalk_path": str(cw_path)},
        {"crosswalk_sha256": digest},
        {"crosswalk_path": str(cw_path), "crosswalk_sha256": "not-a-sha"},
        {"crosswalk_path": str(cw_path), "crosswalk_sha256": "0" * 64},
    ):
        with pytest.raises(ValueError):
            strategy.screen({"usaspending": {"data": {"contracts": []}}}, SESSION_DATE, bad)

    # Valid path + sha256 resolves exact legal name ONLY with native 12-char UEI
    contracts = [
        _contract(award_id="OK", amount=5_000_000, recipient_name="ORBITAL WIDGETS, INC.", recipient_uei="ABCD1234EFGH"),
        _contract(award_id="NO-UEI", amount=5_000_000, recipient_name="ORBITAL WIDGETS, INC.", recipient_uei=""),
        _contract(award_id="BAD-UEI", amount=5_000_000, recipient_name="ORBITAL WIDGETS, INC.", recipient_uei="short"),
        _contract(award_id="SUBSTR", amount=5_000_000, recipient_name="ORBITAL WIDGETS INC SERVICES", recipient_uei="ABCD1234EFGI"),
        _contract(award_id="FAIL-LKP", amount=5_000_000, recipient_name="ORBITAL WIDGETS, INC.", recipient_uei="ABCD1234EFGJ", identity_status="lookup_failed"),
    ]
    res = strategy.screen(
        {"usaspending": {"data": {"contracts": contracts}}, "market_caps": {"OWID": 200_000_000}},
        SESSION_DATE,
        {
            "scoring_mode": "cap_normalized",
            "crosswalk_path": str(cw_path),
            "crosswalk_sha256": digest,
            "analysis_budget": 10,
        },
    )
    actionable = [c for c in res if not c.journal_only]
    assert [(c.metadata["award_id"], c.ticker, c.score) for c in actionable] == [("OK", "OWID", pytest.approx(0.5))]
    assert len([c for c in res if c.journal_only]) == 4


def test_sec_crosswalk_builder_omits_ambiguous_preserves_base_and_guards_repo_root(tmp_path, monkeypatch):
    monkeypatch.delenv(sec_cw.SEC_USER_AGENT_ENV, raising=False)
    with patch.object(sec_cw, "stream_bounded_bytes", side_effect=AssertionError("must fail before HTTP")):
        with pytest.raises(SourceFetchError, match="EVENTEDGE_SEC_USER_AGENT"):
            sec_cw.fetch_sec_company_tickers()

    monkeypatch.setenv(sec_cw.SEC_USER_AGENT_ENV, "EventEdgeResearch research@example.com")
    sample = {
        "0": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet Inc."},
        "1": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet, Inc."},  # dual-class ambiguous
        "2": {"cik_str": 111, "ticker": "DUPA", "title": "ACME CORP"},
        "3": {"cik_str": 222, "ticker": "DUPB", "title": "ACME CORP."},         # cross-CIK ambiguous
        "4": {"cik_str": 1999001, "ticker": "NOVL", "title": "Novel Defense Systems, Inc."},
        "5": {"cik_str": 9999999, "ticker": "FAKE", "title": "MICROSOFT CORPORATION"},  # collides w/ base
        "6": {"cik_str": "bad", "ticker": "BAD", "title": "Broken Corp"},
    }
    captured_headers = {}

    def fake_stream(url, *, headers, **kwargs):
        captured_headers.update(headers)
        return 200, {}, json.dumps(sample).encode("utf-8")

    with patch.object(sec_cw, "stream_bounded_bytes", side_effect=fake_stream):
        raw = sec_cw.fetch_sec_company_tickers()
    assert captured_headers["User-Agent"] == "EventEdgeResearch research@example.com"

    base = {
        "version": "base_v2",
        "verified_uei_issuers": {"H7PNSVNN5827": {"ticker": "LMT", "cik": "0000936468", "reviewed_on": "2026-10-22", "provenance": []}},
        "verified_uei_no_listed_target": {},
        "verified_legal_name_issuers": {
            "MICROSOFT CORPORATION": {"ticker": "MSFT", "cik": "0000789019", "issuer_name": "MICROSOFT CORPORATION", "reviewed_on": "2026-11-21", "provenance": []},
        },
    }
    doc = sec_cw.build_sec_legal_name_crosswalk(raw, base_crosswalk=base, reviewed_on="2026-10-15")
    legal = doc["verified_legal_name_issuers"]
    assert "ALPHABET INC" not in legal
    assert "ACME CORP" not in legal
    assert legal["NOVEL DEFENSE SYSTEMS INC"]["ticker"] == "NOVL"
    assert legal["NOVEL DEFENSE SYSTEMS INC"]["cik"] == "0001999001"
    assert legal["MICROSOFT CORPORATION"]["ticker"] == "MSFT"  # base preserved
    assert list(doc["verified_uei_issuers"]) == ["H7PNSVNN5827"]
    assert doc["metadata"]["contains_ueis"] is False
    assert doc["metadata"]["ambiguous_or_duplicate_omitted"] == 2
    assert doc["metadata"]["invalid_rows_skipped"] == 1
    assert doc["metadata"]["sec_entries_added"] == 1

    # Refuse writes inside repo tree (direct or via symlink)
    with pytest.raises(ValueError, match="inside repository tree"):
        sec_cw.write_sec_crosswalk(doc, sec_cw.REPO_ROOT / "config" / "should_not_exist.json")
    escape_link = tmp_path / "link_into_repo.json"
    escape_link.symlink_to(sec_cw.REPO_ROOT / "should_not_exist.json")
    with pytest.raises(ValueError, match="symlink"):
        sec_cw.write_sec_crosswalk(doc, escape_link)

    # Write outside repo -> raw file SHA-256 matches canonical digest & sidecar (sha256sum -c compatible)
    out_path, sidecar, digest = sec_cw.write_sec_crosswalk(doc, tmp_path / "sec_cw.json")
    assert out_path.exists() and sidecar.exists()
    assert hashlib.sha256(out_path.read_bytes()).hexdigest() == digest
    assert sidecar.read_text(encoding="utf-8") == f"{digest}  {out_path.name}\n"

    screened = GovtContractsStrategy().screen(
        {
            "usaspending": {
                "data": {
                    "contracts": [
                        _contract(
                            award_id="NOVL-1",
                            amount=15_000_000,
                            recipient_name="NOVEL DEFENSE SYSTEMS, INC.",
                            recipient_uei="ZXCV1234BNMK",
                        )
                    ]
                }
            },
            "market_caps": {"NOVL": 500_000_000},
        },
        SESSION_DATE,
        {
            "scoring_mode": "cap_normalized",
            "crosswalk_path": out_path,
            "crosswalk_sha256": digest,
        },
    )
    assert len(screened) == 1
    assert screened[0].ticker == "NOVL"
    assert screened[0].journal_only is False
    assert screened[0].score == pytest.approx(0.6)
    assert screened[0].metadata["cap_tier"] == "small"


def test_sec_fetch_http_and_invalid_json_fail_closed(monkeypatch):
    monkeypatch.setenv(sec_cw.SEC_USER_AGENT_ENV, "EventEdgeResearch research@example.com")
    with patch.object(sec_cw, "stream_bounded_bytes", return_value=(403, {}, b"")):
        with pytest.raises(SourceFetchError) as err:
            sec_cw.fetch_sec_company_tickers()
        assert err.value.reason_code == "http_error" and err.value.http_status == 403

    assert not hasattr(sec_cw, "_reject_constant")
    for raw_bad in (b"[]", b'{"a": NaN}', b'{"0": {}, "0": {}}', b'"/etc/hosts"'):
        with patch.object(sec_cw, "stream_bounded_bytes", return_value=(200, {}, raw_bad)):
            with pytest.raises(SourceFetchError) as err:
                sec_cw.fetch_sec_company_tickers()
            assert err.value.reason_code == "invalid_response"


# ---------------------------------------------------------------------------
# USASpendingSource default & lower min_amount / bounded max_pages guards
# ---------------------------------------------------------------------------


def test_usaspending_defaults_lower_min_amount_and_bounded_max_pages(monkeypatch):
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    source = usa.USASpendingSource()
    sig_recent = inspect.signature(source.get_recent_large_contracts)
    assert sig_recent.parameters["min_amount"].default == 50_000_000
    assert sig_recent.parameters["max_pages"].default == 200
    assert inspect.signature(source.search_contracts).parameters["max_pages"].default == 200

    seen_payloads = []

    def fake_request(provider, method, url, **kwargs):
        assert provider == "usaspending"
        seen_payloads.append(kwargs["json"])
        page = kwargs["json"]["page"]
        has_next = page < 3
        return httpx.Response(
            200,
            json={
                "results": [_api_row(f"AWD-P{page}", amount=1_500_000)],
                "page_metadata": {"page": page, "hasNext": has_next},
            },
        )

    with patch.object(usa, "provider_request", side_effect=fake_request):
        # Default min_amount sends $50M lower_bound when omitted
        default_page = source.get_recent_large_contracts(days_back=10, as_of=SESSION_DATE, max_pages=3)
        assert len(default_page) == 3
        assert seen_payloads[0]["filters"]["award_amounts"] == [{"lower_bound": 50_000_000}]
        seen_payloads.clear()

        # Exceeding caller-passed max_pages=2 fails closed with partial_data
        with pytest.raises(SourceFetchError) as err:
            source.get_recent_large_contracts(min_amount=1_000_000, days_back=10, as_of=SESSION_DATE, max_pages=2)
        assert err.value.reason_code == "invalid_response"
        assert len(err.value.partial_data["contracts"]) == 2
        assert seen_payloads[0]["filters"]["award_amounts"] == [{"lower_bound": 1_000_000}]

        # Raising max_pages=3 succeeds across all 3 pages (and isn't masked by cache)
        full = source.get_recent_large_contracts(min_amount=1_000_000, days_back=10, as_of=SESSION_DATE, max_pages=3)
        assert len(full) == 3
        assert full.coverage["complete"] is True and full.coverage["pages"] == 3

        # Zero min_amount passes through dispatch without falling back to default $50M
        seen_payloads.clear()
        zero_env = source.fetch({"method": "recent_large_contracts", "min_amount": 0, "as_of": SESSION_DATE, "max_pages": 3})
        assert "error" not in zero_env
        assert seen_payloads[0]["filters"]["award_amounts"] == [{"lower_bound": 0}]


@pytest.mark.parametrize("bad_min", [-1, -0.01, True, float("nan"), float("inf"), "1000"])
def test_usaspending_rejects_invalid_min_amount(bad_min):
    source = usa.USASpendingSource()
    with pytest.raises(SourceFetchError) as err:
        source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=bad_min)
    assert err.value.reason_code == "invalid_response"
    assert "error" in source.fetch({"method": "recent_large_contracts", "min_amount": bad_min})


@pytest.mark.parametrize("bad_pages", [0, -1, True, 1.5, 1001, "10"])
def test_usaspending_rejects_invalid_max_pages(bad_pages):
    source = usa.USASpendingSource()
    with pytest.raises(SourceFetchError) as err:
        source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, max_pages=bad_pages)
    assert err.value.reason_code == "invalid_response"
    assert "error" in source.fetch({"method": "search_contracts", "max_pages": bad_pages})


# ---------------------------------------------------------------------------
# Regressions for #17 review findings (duplicate discovery_id, dated mcap, tie-break)
# ---------------------------------------------------------------------------


def test_duplicate_discovery_id_budget_admission_is_order_invariant():
    c_low = Candidate(
        ticker="LMT",
        date="2026-10-10",
        event_key="ev1",
        metadata={"contract_amount": 10_000_000, "issuer_attribution": {"verified": True, "ticker": "LMT"}},
    )
    c_high = Candidate(
        ticker="LMT",
        date="2026-10-10",
        event_key="ev1",
        metadata={"contract_amount": 50_000_000, "issuer_attribution": {"verified": True, "ticker": "LMT"}},
    )
    fwd = apply_cap_normalization([c_low, c_high], {"LMT": 1_000_000_000}, budget=1)
    rev = apply_cap_normalization([c_high, c_low], {"LMT": 1_000_000_000}, budget=1)

    assert len(fwd) == 1 and len(rev) == 1
    assert fwd[0].score == pytest.approx(1.0)
    assert rev[0].score == pytest.approx(1.0)
    assert fwd[0].score == fwd.admission_manifest["admitted"][0]["score"]
    assert fwd.admission_manifest == rev.admission_manifest
    assert fwd.admission_manifest["excluded"][0]["reason"] == "analysis_budget"
    assert fwd.admission_manifest["excluded"][0]["score"] == pytest.approx(0.2)


@pytest.mark.parametrize(
    "entry,expect_scored",
    [
        (1_000_000_000, True),
        ({"market_cap": 1_000_000_000}, True),
        ({"pre_session_market_cap": None, "market_cap": 1_000_000_000}, True),  # None falls through
        ({"pre_session_market_cap": -1, "market_cap": 1_000_000_000}, False),  # explicit invalid fails closed
        ({"pre_session_market_cap": None}, False),
        ({"market_cap": 1_000_000_000, "as_of_date": "2026-10-10"}, True),
        ({"market_cap": 1_000_000_000, "as_of_date": "2026-10-09"}, True),
        ({"market_cap": 1_000_000_000, "observed_at": "2026-10-10T18:00:00Z"}, True),
        ({"market_cap": 1_000_000_000, "as_of": "2026-10-10T15:00:00-04:00"}, True),
        # 21:00 EDT == 01:00Z next UTC day, still same XNYS exchange date (2026-10-10)!
        ({"market_cap": 1_000_000_000, "as_of": "2026-10-10T21:00:00-04:00"}, True),
        ({"market_cap": 1_000_000_000, "observed_at": "2026-10-11T00:00:01Z"}, True),
        ({"market_cap": 1_000_000_000, "as_of_date": "2026-10-11"}, False),
        ({"market_cap": 1_000_000_000, "as_of_date": "2026-12-01"}, False),
        # 04:00:01Z == 00:00:01 EDT on 2026-10-11 -> next exchange date -> rejected!
        ({"market_cap": 1_000_000_000, "observed_at": "2026-10-11T04:00:01Z"}, False),
        ({"market_cap": 1_000_000_000, "as_of": "2026-10-10T12:00:00"}, False),  # naive
        ({"market_cap": 1_000_000_000, "as_of_date": "not-a-date"}, False),
        ({"market_cap": 1_000_000_000, "as_of_date": ""}, False),
        ({"market_cap": 1_000_000_000, "as_of_date": None}, False),
    ],
)
def test_dated_market_cap_dicts_reject_future_naive_or_malformed_timestamps(entry, expect_scored):
    cand = Candidate(
        ticker="LMT",
        date="2026-10-10",
        metadata={
            "contract_amount": 25_000_000,
            "award_id": "A1",
            "award_key": "CONT_AWD_A1",
            "source": "usaspending",
            "base_obligation_date": "2026-10-09",
            "observed_at": "2026-10-09T18:00:00+00:00",
            "issuer_attribution": {"verified": True, "ticker": "LMT"},
        },
    )
    out = apply_cap_normalization([cand], {"LMT": entry})
    assert len(out) == 1
    if expect_scored:
        assert out[0].journal_only is False
        assert out[0].metadata["cap_norm_status"] == "scored"
        assert out[0].score == pytest.approx(0.5)
    else:
        assert out[0].journal_only is True
        assert out[0].metadata["cap_norm_status"] == "missing_market_cap"
        assert out[0].metadata["non_actionable_reason"] == "missing_market_cap"
        assert out[0].metadata["market_cap"] is None


def test_missing_market_cap_ties_rank_by_contract_amount_descending():
    strategy = GovtContractsStrategy()
    contracts = [
        _contract(award_id="SMALL-BA", amount=10_000_000, recipient_name="THE BOEING COMPANY", recipient_uei="WZWRLY4G3PL8"),
        _contract(award_id="LARGE-LMT", amount=250_000_000, recipient_name="LOCKHEED MARTIN CORP", recipient_uei="H7PNSVNN5827"),
    ]
    res = strategy.screen(
        {"usaspending": {"data": {"contracts": contracts}}},
        SESSION_DATE,
        {"scoring_mode": "cap_normalized", "analysis_budget": 2},
    )
    assert [c.ticker for c in res] == ["LMT", "BA"]


def test_parse_causal_date_accepts_late_evening_edt_same_session():
    cand = Candidate(
        ticker="LMT",
        date="2026-08-12",
        metadata={
            "contract_amount": 25_000_000,
            "award_id": "EDT1",
            "award_key": "CONT_AWD_EDT1",
            "source": "usaspending",
            "base_obligation_date": "2026-08-12",
            "observed_at": "2026-08-12T18:00:00+00:00",
            "issuer_attribution": {"verified": True, "ticker": "LMT"},
        },
    )
    out = apply_cap_normalization(
        [cand],
        {"LMT": {"market_cap": 1_000_000_000, "observed_at": "2026-08-12T21:00:00-04:00"}},
    )
    assert len(out) == 1
    assert out[0].journal_only is False
    assert out[0].metadata["cap_norm_status"] == "scored"
    assert out[0].score == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Round 2 regressions (#68 Bug #6 & Material #1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra_meta,expect_scored",
    [
        ({"observed_at": "2026-08-01T12:00:00Z"}, False),  # future observed_at without as_of_date/as_of
        ({"observed_at": "2026-07-01T12:00:00"}, False),   # naive observed_at without as_of_date/as_of
        ({"observed_at": "2026-07-01T18:00:00Z"}, True),   # causal same-session observed_at
        ({"as_of_date": "2026-06-30", "observed_at": "2026-08-01T12:00:00Z"}, True),   # back-dated as_of_date wins
        ({"as_of": "2026-06-30T15:00:00-04:00", "observed_at": "2026-08-01T12:00:00Z"}, True),  # back-dated as_of wins
        ({"as_of_date": "2026-07-02", "observed_at": "2026-06-30T12:00:00Z"}, False),  # future as_of_date rejected
        ({"as_of_date": None, "observed_at": "2026-06-30T12:00:00Z"}, False),          # explicit None as_of_date fails closed
        ({}, True),                                                                     # undated embedded cap
    ],
)
def test_embedded_metadata_market_cap_falls_back_to_observed_at_causality(extra_meta, expect_scored):
    cand = Candidate(
        ticker="KTOS",
        date="2026-07-01",
        metadata={"contract_amount": 20_000_000, "market_cap": 1_000_000_000, **extra_meta},
    )
    out = apply_cap_normalization([cand], market_caps=None)
    assert len(out) == 1
    if expect_scored:
        assert out[0].journal_only is False
        assert out[0].metadata["cap_norm_status"] == "scored"
        assert out[0].score == pytest.approx(0.4)
    else:
        assert out[0].journal_only is True
        assert out[0].metadata["cap_norm_status"] == "missing_market_cap"
        assert out[0].score == 0.0

    # Same rule for raw contract dicts with valid tz-aware observed_at passed into screen().
    if "observed_at" in extra_meta and extra_meta["observed_at"].endswith(("Z", "+00:00")):
        raw_contract = _contract(
            award_id="EMB-1",
            amount=20_000_000,
            recipient_name="KRATOS DEFENSE & SECURITY SOLUTIONS, INC.",
            recipient_uei="ABC123DEF456",
            base_obligation_date="2026-06-30",
            market_cap=1_000_000_000,
        )
        raw_contract.update(extra_meta)
        screened = GovtContractsStrategy().screen(
            {"usaspending": {"data": {"contracts": [raw_contract]}}},
            "2026-07-01",
            {"scoring_mode": "cap_normalized", "analysis_budget": 5},
        )
        assert len(screened) == 1
        assert (screened[0].metadata["cap_norm_status"] == "scored") is expect_scored


def test_usaspending_budget_scales_with_max_pages_and_respects_outer_budget(monkeypatch):
    import time
    from tradingagents.strategies.data_sources import request_policy as rp

    monkeypatch.setattr(rp, "PROVIDER_LIMITS", {"usaspending": ((1, 0.5),)})
    source = usa.USASpendingSource()
    observed: list[float] = []

    def fake_request(provider, method, url, **kwargs):
        dl = rp.current_provider_deadline("usaspending")
        assert dl is not None
        observed.append(dl - time.monotonic())
        return httpx.Response(200, json={"results": [], "page_metadata": {"page": 1, "hasNext": False}})

    with patch.object(usa, "provider_request", side_effect=fake_request):
        source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, max_pages=400)
        assert observed[-1] > 400 * 0.5  # > 200s pacing floor

        source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, max_pages=1000)
        assert observed[-1] > 1000 * 0.5  # > 500s pacing floor

        # Active outer provider_budget is never extended by larger budget_seconds,
        # and IS narrowed by smaller budget_seconds.
        outer_now = time.monotonic()
        with rp.provider_budget("usaspending", outer_now + 60.0):
            source.search_contracts(
                date_from="2026-10-01", date_to=SESSION_DATE, max_pages=1000, budget_seconds=500.0
            )
            assert observed[-1] <= 60.5
            source.search_contracts(
                date_from="2026-10-01", date_to=SESSION_DATE, max_pages=1000, budget_seconds=15.0
            )
            assert observed[-1] <= 15.5


def test_usaspending_dedupes_and_caps_unresolved_detail_lookups_without_tripping_breaker(monkeypatch):
    from types import SimpleNamespace
    from tradingagents.strategies.data_sources import request_policy as rp
    from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService

    monkeypatch.setattr(rp, "PROVIDER_LIMITS", {})
    source = usa.USASpendingSource()

    def unresolved_row(idx: int, uei: str, name: str = "PRIVATE CONTRACTOR LLC") -> dict:
        return {
            **_api_row(f"UNR-{idx}", amount=2_000_000),
            "generated_internal_id": f"CONT_AWD_UNR-{idx}_9700",
            "internal_id": 1000 + idx,
            "Recipient Name": name,
            "Recipient UEI": uei,
        }

    # 3 awards share UEI A (deduped to 1 GET), 1 award has UEI B (GET #2), 2 more distinct UEIs (capped/skipped)
    rows = [
        unresolved_row(1, "AAAA1111AAAA", "PRIVATE A LLC"),
        unresolved_row(2, "AAAA1111AAAA", "PRIVATE A LLC"),
        unresolved_row(3, "AAAA1111AAAA", "PRIVATE A LLC"),
        unresolved_row(4, "BBBB2222BBBB", "PRIVATE B LLC"),
        unresolved_row(5, "CCCC3333CCCC", "PRIVATE C LLC"),
        unresolved_row(6, "DDDD4444DDDD", "PRIVATE D LLC"),
    ]
    detail_gets: list[str] = []

    def fake_request(provider, method, url, **kwargs):
        if method.upper() == "POST":
            return httpx.Response(200, json={"results": rows, "page_metadata": {"page": 1, "hasNext": False}})
        detail_gets.append(url)
        if "UNR-1" in url:
            return httpx.Response(
                200,
                json={
                    "generated_unique_award_id": "CONT_AWD_UNR-1_9700",
                    "id": 1001,
                    "recipient": {
                        "recipient_uei": "AAAA1111AAAA",
                        "parent_recipient_uei": "AAAA1111AAAA",
                        "parent_recipient_name": "PRIVATE A LLC",
                    },
                },
            )
        return httpx.Response(404, json={})

    with patch.object(usa, "provider_request", side_effect=fake_request):
        res = source.search_contracts(
            date_from="2026-10-01",
            date_to=SESSION_DATE,
            min_amount=1_000_000,
            max_detail_lookups=2,
        )

    assert len(res) == 6
    assert len(detail_gets) == 2
    assert res[0]["recipient_identity_status"] == "native_award_verified"
    assert res[1]["recipient_identity_status"] == "search_recipient"
    assert res[2]["recipient_identity_status"] == "search_recipient"
    assert res[3]["recipient_identity_status"] == "search_recipient"
    assert res[4]["recipient_identity_status"] == "lookup_skipped"
    assert res[5]["recipient_identity_status"] == "lookup_skipped"

    attr = res.coverage["issuer_attribution"]
    assert attr["lookup_failures"] == 0
    assert attr["detail_lookups_performed"] == 2
    assert attr["detail_lookups_deduplicated"] == 2
    assert attr["detail_lookups_skipped"] == 2
    assert attr["max_detail_lookups"] == 2
    assert attr["complete"] is False

    # Same-award native_key cache reuse avoids a second GET when called directly.
    detail_gets.clear()
    shared_state = {
        "award_cache": {},
        "recipient_seen": set(),
        "lookups_used": 0,
        "max_lookups": 5,
        "deduplicated": 0,
        "skipped": 0,
    }
    c_dup1 = {
        "award_id": "UNR-1",
        "generated_internal_id": "CONT_AWD_UNR-1_9700",
        "internal_id": 1001,
        "recipient_name": "PRIVATE A LLC",
        "recipient_uei": "AAAA1111AAAA",
        "recipient_id": "",
    }
    c_dup2 = dict(c_dup1)
    with patch.object(usa, "provider_request", side_effect=fake_request):
        source._enrich_recipient_identity(c_dup1, detail_state=shared_state)
        source._enrich_recipient_identity(c_dup2, detail_state=shared_state)
    assert len(detail_gets) == 1
    assert c_dup2["recipient_identity_status"] == "native_award_verified"
    assert shared_state["deduplicated"] == 1

    # Capped lookups do NOT trip DataAcquisitionService's circuit breaker.
    class CappedSource(usa.USASpendingSource):
        def get_recent_large_contracts(self, min_amount=usa.DEFAULT_MIN_AMOUNT, days_back=30, as_of=None, max_pages=usa.DEFAULT_MAX_PAGES, **kw):
            return super().get_recent_large_contracts(
                min_amount=min_amount, days_back=days_back, as_of=as_of, max_pages=max_pages, max_detail_lookups=2
            )

    with patch.object(usa, "provider_request", side_effect=fake_request):
        payload = DataAcquisitionService(
            {"usaspending": {"scoring_mode": "cap_normalized"}},
            registry=SimpleNamespace(get=lambda n: CappedSource() if n == "usaspending" else None),
        ).fetch_usaspending_data(SESSION_DATE)
    assert "error" not in payload
    assert payload["coverage"]["issuer_attribution"]["detail_lookups_skipped"] == 2


@pytest.mark.parametrize("bad_cap", [-1, True, 1.5, "10"])
def test_usaspending_rejects_invalid_max_detail_lookups(bad_cap):
    source = usa.USASpendingSource()
    with pytest.raises(SourceFetchError) as err:
        source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, max_detail_lookups=bad_cap)
    assert err.value.reason_code == "invalid_response"
    assert "error" in source.fetch({"method": "search_contracts", "max_detail_lookups": bad_cap})


@pytest.mark.parametrize("bad_budget", [0, -1, True, float("nan"), float("inf"), "30"])
def test_usaspending_rejects_invalid_budget_seconds(bad_budget):
    source = usa.USASpendingSource()
    with pytest.raises(SourceFetchError) as err:
        source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, budget_seconds=bad_budget)
    assert err.value.reason_code == "invalid_response"
    assert "error" in source.fetch({"method": "recent_large_contracts", "budget_seconds": bad_budget})
