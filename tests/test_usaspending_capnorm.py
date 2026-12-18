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

    assert len(implicit) == 1
    assert implicit.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1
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
        ("500000000", "small"),
        (" 250000000 ", "micro"),
        ("not-a-number", "unknown"),
        ("nan", "unknown"),
        ("-5", "unknown"),
    ],
)
def test_classify_cap_tier_boundaries(market_cap, expected):
    from tradingagents.strategies._io import classify_cap_tier as common_tier

    assert classify_cap_tier(market_cap) == expected
    mapped = "unknown" if common_tier(market_cap) == "etf_or_unknown" else common_tier(market_cap)
    assert classify_cap_tier(market_cap) == mapped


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

    with patch("tradingagents.strategies.data_sources.http_client.httpx_request", side_effect=AssertionError("no live HTTP")):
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
    assert [c.ticker for c in both] == ["BA"]
    assert both.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1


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

    assert pre_screen.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1
    assert by_ticker["LMT"].journal_only is True
    assert by_ticker["LMT"].metadata["non_actionable_reason"] == "missing_market_cap"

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
    assert len([c for c in res if c.journal_only]) == 0
    scope = res.admission_manifest["scope_exclusions"]
    assert scope["unverified_recipient_issuer"] == 3
    assert scope["lookup_failed"] == 1


def test_sec_crosswalk_builder_omits_ambiguous_preserves_base_and_guards_repo_root(tmp_path, monkeypatch):
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    assert not hasattr(sec_cw, "stream_bounded_bytes")
    monkeypatch.delenv(sec_cw.SEC_USER_AGENT_ENV, raising=False)
    with patch.object(sec_cw, "fetch_strict_json", side_effect=AssertionError("must fail before HTTP")):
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

    def fake_transport(url, **kwargs):
        captured_headers.update(kwargs.get("headers") or {})
        return httpx.Response(200, content=json.dumps(sample).encode("utf-8"))

    raw = sec_cw.fetch_sec_company_tickers(transport=fake_transport)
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
    from tradingagents.strategies.data_sources import request_policy

    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _s: None)
    monkeypatch.setenv(sec_cw.SEC_USER_AGENT_ENV, "EventEdgeResearch research@example.com")

    # Routes through provider_request with "sec_edgar" provider policy and retries transient 503.
    seen_providers: list[str] = []
    orig_req = request_policy.provider_request

    def spy_req(provider, *args, **kwargs):
        seen_providers.append(provider)
        return orig_req(provider, *args, **kwargs)

    attempts = {"n": 0}

    def retry_transport(url, **_kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, content=b'{"0": {"cik_str": 1, "ticker": "AAA", "title": "AAA INC"}}')

    with patch.object(request_policy, "provider_request", side_effect=spy_req):
        ok = sec_cw.fetch_sec_company_tickers(transport=retry_transport)
    assert ok["0"]["ticker"] == "AAA"
    assert attempts["n"] == 2 and seen_providers == ["sec_edgar"]

    # Optional httpx.Client kwarg also works cleanly via fetch_strict_json.
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b'{"ok": 1}'))
    ) as mock_client:
        assert sec_cw.fetch_sec_company_tickers(client=mock_client) == {"ok": 1}

    with pytest.raises(SourceFetchError) as err:
        sec_cw.fetch_sec_company_tickers(transport=lambda _u, **_kw: httpx.Response(403, content=b""))
    assert err.value.reason_code == "http_error" and err.value.http_status == 403

    assert not hasattr(sec_cw, "_reject_constant")
    for raw_bad in (b"[]", b'{"a": NaN}', b'{"0": {}, "0": {}}', b'"/etc/hosts"'):
        with pytest.raises(SourceFetchError) as err:
            sec_cw.fetch_sec_company_tickers(
                transport=lambda _u, body=raw_bad, **_kw: httpx.Response(200, content=body)
            )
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
                        "parent_recipient_uei": None,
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

    # Dead per-call award_cache is deleted; duplicate award_key fails closed on pagination.
    assert "award_cache" not in inspect.getsource(usa.USASpendingSource)
    dup_rows = [unresolved_row(1, "AAAA1111AAAA", "PRIVATE A LLC"), unresolved_row(1, "AAAA1111AAAA", "PRIVATE A LLC")]
    with patch.object(
        usa,
        "provider_request",
        side_effect=lambda provider, method, url, **kw: (
            httpx.Response(200, json={"results": dup_rows, "page_metadata": {"page": 1, "hasNext": False}})
            if method.upper() == "POST"
            else fake_request(provider, method, url, **kw)
        ),
    ):
        with pytest.raises(SourceFetchError, match="repeated awards"):
            source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000)

    # R7: capped lookups mark partial error without tripping DataAcquisitionService exception paths.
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
    assert "cap exceeded" in payload["error"]
    assert payload["_coverage"]["status"] == "partial"
    assert payload["_coverage"]["reason_code"] == "provider_error"
    assert len(payload["data"]["contracts"]) == 6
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


# ---------------------------------------------------------------------------
# Round 3 regressions (#84 P1 #1, P2 #2, P2 #5, P2 #6)
# ---------------------------------------------------------------------------


def test_recipient_seen_negative_cache_preserves_sibling_identity_fields(monkeypatch):
    assert_worktree_import(usa)
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    source = usa.USASpendingSource()

    def _row(awd: str, *, uei: str | None, rec_id: str = "", name: str = "SIBLING CORP") -> dict:
        return {
            **_api_row(awd, amount=5_000_000),
            "generated_internal_id": f"CONT_{awd}",
            "internal_id": abs(hash(awd)) % 10000 + 1,
            "Recipient Name": name,
            "Recipient UEI": uei,
            "recipient_id": rec_id,
        }

    def _detail(row: dict, *, uei: str, parent_uei: str | None = None, parent_name: str = "") -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "generated_unique_award_id": row["generated_internal_id"],
                "id": row["internal_id"],
                "recipient": {
                    "recipient_hash": row["recipient_id"] or None,
                    "recipient_uei": uei,
                    "parent_recipient_uei": parent_uei,
                    "parent_recipient_name": parent_name,
                },
            },
        )

    # (A) recipient_id-only rows: detail supplies recipient_uei -> both A1 & A2 resolve via SEC legal-name crosswalk.
    a1 = _row("A1", uei=None, rec_id="hash-acme", name="ACME PUBLIC CORP")
    a2 = _row("A2", uei=None, rec_id="hash-acme", name="ACME PUBLIC CORP")
    sec_cw_doc = {
        "version": "sec_test_v1",
        "verified_uei_issuers": {},
        "verified_uei_no_listed_target": {},
        "verified_legal_name_issuers": {
            "ACME PUBLIC CORP": {
                "cik": "0001234567",
                "issuer_name": "ACME PUBLIC CORP",
                "provenance": ["https://data.sec.gov/files/company_tickers.json"],
                "reviewed_on": "2026-10-15",
                "ticker": "ACME",
            }
        },
    }
    with patch.object(
        usa,
        "provider_request",
        side_effect=lambda _p, method, url, **_kw: (
            httpx.Response(200, json={"results": [a1, a2], "page_metadata": {"page": 1, "hasNext": False}})
            if method == "POST"
            else _detail(a1 if "CONT_A1" in url else a2, uei="ABC123DEF456")
        ),
    ):
        res_a = source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000)
    assert [r["recipient_uei"] for r in res_a] == ["ABC123DEF456", "ABC123DEF456"]
    assert all(gc.resolve_govt_contract_issuer(r, crosswalk=sec_cw_doc)["verified"] for r in res_a)
    assert all(gc.resolve_govt_contract_issuer(r, crosswalk=sec_cw_doc)["ticker"] == "ACME" for r in res_a)

    # (B) Award-specific HTTP 404 on B1 must NOT negatively cache recipient_key for B2 (listed parent ACN).
    b1 = _row("B1", uei="SIBB11111111", name="ACCENTURE SUB LLC")
    b2 = _row("B2", uei="SIBB11111111", name="ACCENTURE SUB LLC")
    b_calls: list[str] = []
    with patch.object(
        usa,
        "provider_request",
        side_effect=lambda _p, method, url, **_kw: (
            httpx.Response(200, json={"results": [b1, b2], "page_metadata": {"page": 1, "hasNext": False}})
            if method == "POST"
            else (
                b_calls.append(url)
                or (
                    httpx.Response(404, json={})
                    if "CONT_B1" in url
                    else _detail(b2, uei="SIBB11111111", parent_uei="C47BNA8GM833", parent_name="ACCENTURE PLC")
                )
            )
        ),
    ):
        res_b = source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000)
    assert len(b_calls) == 2
    assert res_b[0]["recipient_identity_status"] == "search_recipient"
    assert res_b[1]["recipient_identity_status"] == "native_award_verified"
    assert res_b[1]["parent_recipient_uei"] == "C47BNA8GM833"
    assert res_b[1]["issuer_attribution"]["verified"] is True

    # (C) verified_no_listed_target parent (empty parent_name) is NOT negatively cached -> C1 & C2 both resolve.
    c1 = _row("C1", uei="SIBC11111111", name="PRIV SUB LLC")
    c2 = _row("C2", uei="SIBC11111111", name="PRIV SUB LLC")
    with patch.object(
        usa,
        "provider_request",
        side_effect=lambda _p, method, url, **_kw: (
            httpx.Response(200, json={"results": [c1, c2], "page_metadata": {"page": 1, "hasNext": False}})
            if method == "POST"
            else _detail(c1 if "CONT_C1" in url else c2, uei="SIBC11111111", parent_uei="DMFWBVTL9324", parent_name="")
        ),
    ):
        res_c = source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000)
    assert [r["issuer_attribution"]["status"] for r in res_c] == [
        "verified_no_listed_target",
        "verified_no_listed_target",
    ]
    assert res_c.coverage["issuer_attribution"]["complete"] is True
    assert res_c.coverage["issuer_attribution"]["resolved"] == 2

    # (D) External-crosswalk parent_recipient_uei is preserved on sibling awards.
    d1 = _row("D1", uei="SIBD11111111", name="EXT SUB LLC")
    d2 = _row("D2", uei="SIBD11111111", name="EXT SUB LLC")
    with patch.object(
        usa,
        "provider_request",
        side_effect=lambda _p, method, url, **_kw: (
            httpx.Response(200, json={"results": [d1, d2], "page_metadata": {"page": 1, "hasNext": False}})
            if method == "POST"
            else _detail(d1 if "CONT_D1" in url else d2, uei="SIBD11111111", parent_uei="PAR987654321", parent_name="")
        ),
    ):
        res_d = source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000)
    assert [r["parent_recipient_uei"] for r in res_d] == ["PAR987654321", "PAR987654321"]
    assert res_d.coverage["issuer_attribution"]["detail_lookups_deduplicated"] == 0


def test_resolve_govt_contract_issuer_fails_closed_on_lookup_skipped():
    assert_worktree_import(gc)
    cw = {
        "version": "sec_conflict_v1",
        "verified_uei_issuers": {},
        "verified_uei_no_listed_target": {},
        "verified_legal_name_issuers": {
            "SUB CORP": {
                "cik": "0001000001",
                "issuer_name": "SUB CORP",
                "provenance": ["https://data.sec.gov/files/company_tickers.json"],
                "reviewed_on": "2026-10-15",
                "ticker": "SUBT",
            },
            "PARENT CORP": {
                "cik": "0001000002",
                "issuer_name": "PARENT CORP",
                "provenance": ["https://data.sec.gov/files/company_tickers.json"],
                "reviewed_on": "2026-10-15",
                "ticker": "PRNT",
            },
        },
    }
    base = {
        "recipient_name": "SUB CORP",
        "recipient_uei": "ABCD1234EFGH",
        "parent_recipient_name": "PARENT CORP",
    }
    verified_conflict = gc.resolve_govt_contract_issuer(
        {**base, "recipient_identity_status": "native_award_verified"}, crosswalk=cw
    )
    assert verified_conflict["verified"] is False
    assert verified_conflict["reason"] == "conflicting_recipient_issuer"

    for status in ("lookup_failed", "lookup_skipped"):
        blocked = gc.resolve_govt_contract_issuer(
            {**base, "recipient_identity_status": status}, crosswalk=cw
        )
        assert blocked["verified"] is False
        assert blocked["resolved"] is False
        assert blocked["reason"] == "unverified_recipient_issuer"


def test_two_phase_cap_norm_persists_causal_dates_and_aligns_nested_metadata():
    assert_worktree_import(gc)
    strategy = GovtContractsStrategy()

    # Embedded as_of_date on late-observed award survives screen() -> apply_cap_normalization(pop1, None, budget=3).
    for label, contract_extra, market_caps, expect_key in (
        ("contract_as_of_date", {"market_cap": 1e8, "as_of_date": "2026-07-01"}, None, "as_of_date"),
        ("contract_as_of_ts", {"market_cap": 1e8, "as_of": "2026-07-01T15:00:00-04:00"}, None, "as_of"),
        ("map_as_of_date", {}, {"PRM": {"market_cap": 1e8, "as_of_date": "2026-07-01"}}, "as_of_date"),
        ("map_observed_at", {}, {"PRM": {"market_cap": 1e8, "observed_at": "2026-07-01T18:00:00Z"}}, "as_of_date"),
        (
            "nested_as_of_date",
            {"metadata": {"market_cap": 1e8, "as_of_date": "2026-07-01", "observed_at": "2026-07-02T12:00:00+00:00"}},
            None,
            "as_of_date",
        ),
    ):
        contract = _contract(
            award_id=f"LATE-{label}",
            amount=10_000_000,
            recipient_name="PERIMETER SOLUTIONS",
            recipient_uei="QGUQWSU5AHB4",
            base_obligation_date="2026-06-30",
            observed_at="2026-07-02T12:00:00+00:00",
            **contract_extra,
        )
        pop1 = strategy.screen(
            {"usaspending": {"data": {"contracts": [contract]}}, **({"market_caps": market_caps} if market_caps is not None else {})},
            "2026-07-01",
            {"scoring_mode": "cap_normalized", "analysis_budget": None},
        )
        assert len(pop1) == 1, label
        assert pop1[0].journal_only is False and pop1[0].score == pytest.approx(1.0), label
        assert pop1[0].metadata["cap_norm_status"] == "scored", label
        assert expect_key in pop1[0].metadata, label

        pop2 = apply_cap_normalization(pop1, None, budget=3)
        assert len(pop2) == 1, label
        assert pop2[0].journal_only is False and pop2[0].score == pytest.approx(1.0), label
        assert pop2[0].metadata["cap_norm_status"] == "scored", label

    # Direct _lookup_market_cap parity between top-level and nested fallback_metadata["metadata"].
    dated_meta = {"market_cap": 1e9, "as_of_date": "2026-07-01", "observed_at": "2026-08-01T12:00:00Z"}
    assert gc._lookup_market_cap("PRM", None, candidate_date="2026-07-01", fallback_metadata=dated_meta) == pytest.approx(1e9)
    assert gc._lookup_market_cap("PRM", None, candidate_date="2026-07-01", fallback_metadata={"metadata": dated_meta}) == pytest.approx(1e9)
    future_nested = {"market_cap": 1e9, "observed_at": "2026-08-01T12:00:00Z"}
    assert gc._lookup_market_cap("PRM", None, candidate_date="2026-07-01", fallback_metadata={"metadata": future_nested}) is None


def test_get_recent_large_contracts_does_not_cache_lookup_failures(monkeypatch):
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    source = usa.USASpendingSource()
    row = {
        **_api_row("RETRY-1", amount=60_000_000),
        "generated_internal_id": "CONT_RETRY_1",
        "internal_id": 77,
        "Recipient Name": "ACCENTURE SUB LLC",
        "Recipient UEI": "SIBR11111111",
    }
    call_count = {"post": 0, "get": 0}

    def fake_request(_provider, method, _url, **_kw):
        if method == "POST":
            call_count["post"] += 1
            return httpx.Response(200, json={"results": [row], "page_metadata": {"page": 1, "hasNext": False}})
        call_count["get"] += 1
        if call_count["get"] == 1:
            raise SourceFetchError("short budget detail timeout", reason_code="timeout")
        return httpx.Response(
            200,
            json={
                "generated_unique_award_id": "CONT_RETRY_1",
                "id": 77,
                "recipient": {
                    "recipient_uei": "SIBR11111111",
                    "parent_recipient_uei": "C47BNA8GM833",
                    "parent_recipient_name": "ACCENTURE PLC",
                },
            },
        )

    with patch.object(usa, "provider_request", side_effect=fake_request):
        r1 = source.get_recent_large_contracts(as_of=SESSION_DATE, budget_seconds=1.0)
        assert r1[0]["recipient_identity_status"] == "lookup_failed"
        assert r1.coverage["issuer_attribution"]["lookup_failures"] == 1
        assert source._cache == {}

        r2 = source.get_recent_large_contracts(as_of=SESSION_DATE, budget_seconds=120.0)
        assert r2[0]["recipient_identity_status"] == "native_award_verified"
        assert r2[0]["parent_recipient_uei"] == "C47BNA8GM833"
        assert r2.coverage["issuer_attribution"]["lookup_failures"] == 0
        assert call_count == {"post": 2, "get": 2}
        assert len(source._cache) == 1

        # Clean result IS now cached on third call.
        r3 = source.get_recent_large_contracts(as_of=SESSION_DATE, budget_seconds=120.0)
        assert r3[0]["recipient_identity_status"] == "native_award_verified"
        assert call_count == {"post": 2, "get": 2}


# ---------------------------------------------------------------------------
# Round 4 regressions (#98 P2 #3 & Material #1)
# ---------------------------------------------------------------------------


def test_undated_nested_market_cap_validates_outer_causal_dates_across_two_phases():
    assert_worktree_import(gc)
    strategy = GovtContractsStrategy()

    cases = [
        ("future_outer_observed_at", {"observed_at": "2026-08-05T18:00:00+00:00"}, False),
        ("future_outer_as_of_date", {"observed_at": "2026-07-30T18:00:00Z", "as_of_date": "2026-08-05"}, False),
        ("future_outer_as_of", {"observed_at": "2026-07-30T18:00:00Z", "as_of": "2026-08-05T12:00:00Z"}, False),
        ("causal_outer_as_of_date_late_obs", {"observed_at": "2026-08-05T18:00:00+00:00", "as_of_date": "2026-07-30"}, True),
        ("causal_outer_observed_at", {"observed_at": "2026-07-30T18:00:00Z"}, True),
    ]
    for field in ("market_cap", "pre_session_market_cap"):
        for label, outer_dates, expect_scored in cases:
            contract = _contract(
                award_id=f"NEST-{field}-{label}",
                amount=50_000_000,
                recipient_name="PERIMETER SOLUTIONS",
                recipient_uei="QGUQWSU5AHB4",
                base_obligation_date="2026-07-30",
                metadata={field: 1e9},
                **outer_dates,
            )
            pop1 = strategy.screen(
                {"usaspending": {"data": {"contracts": [contract]}}},
                "2026-07-31",
                {"scoring_mode": "cap_normalized", "analysis_budget": None},
            )
            pop2 = apply_cap_normalization(pop1, None, budget=3)
            for phase, pop in (("p1", pop1), ("p2", pop2)):
                assert len(pop) == 1, (field, label, phase)
                c = pop[0]
                if expect_scored:
                    assert (c.metadata["cap_norm_status"], c.journal_only) == ("scored", False), (field, label, phase)
                    assert c.score == pytest.approx(1.0), (field, label, phase)
                else:
                    assert (c.metadata["cap_norm_status"], c.score, c.journal_only) == (
                        "missing_market_cap", 0.0, True
                    ), (field, label, phase)

    # Direct helper checks.
    assert gc._lookup_market_cap(
        "PRM", None, candidate_date="2026-07-31",
        fallback_metadata={"observed_at": "2026-08-05T18:00:00Z", "metadata": {"market_cap": 1e9}},
    ) is None
    assert gc._lookup_market_cap(
        "PRM", None, candidate_date="2026-07-31",
        fallback_metadata={"as_of_date": "2026-08-05", "metadata": {"market_cap": 1e9}},
    ) is None
    assert gc._lookup_market_cap(
        "PRM", None, candidate_date="2026-07-31",
        fallback_metadata={"as_of_date": "2026-07-30", "observed_at": "2026-08-05T18:00:00Z", "metadata": {"market_cap": 1e9}},
    ) == pytest.approx(1e9)


def test_govt_contracts_screen_uses_parse_utc_timestamp_for_z_suffix_py310_safe(monkeypatch):
    assert_worktree_import(gc)
    from datetime import datetime, timezone

    assert "datetime.fromisoformat" not in inspect.getsource(GovtContractsStrategy.screen)
    seen: list[object] = []
    orig_parse = gc.parse_utc_timestamp

    def _spy(value, *, field_name="timestamp"):
        seen.append(value)
        return orig_parse(value, field_name=field_name)

    monkeypatch.setattr(gc, "parse_utc_timestamp", _spy)
    strategy = GovtContractsStrategy()

    for suffix_ts in ("2026-07-31T14:00:00Z", "2026-07-31T14:00:00z"):
        c = _contract(
            award_id=f"Z-{suffix_ts[-1]}",
            amount=25_000_000,
            recipient_name="PERIMETER SOLUTIONS",
            recipient_uei="QGUQWSU5AHB4",
            base_obligation_date="2026-07-30",
            observed_at=suffix_ts,
        )
        pop = strategy.screen({"usaspending": {"data": {"contracts": [c]}}}, "2026-07-31", {})
        assert len(pop) == 1
        assert suffix_ts in seen

    for bad_obs in ("2026-07-31T14:00:00", "", None, datetime(2026, 7, 31, 14, 0, tzinfo=timezone.utc)):
        c = _contract(
            award_id="BAD-OBS",
            amount=25_000_000,
            recipient_name="PERIMETER SOLUTIONS",
            recipient_uei="QGUQWSU5AHB4",
            base_obligation_date="2026-07-30",
            observed_at=bad_obs,
        )
        pop = strategy.screen({"usaspending": {"data": {"contracts": [c]}}}, "2026-07-31", {})
        assert len(pop) == 0, bad_obs


# ---------------------------------------------------------------------------
# Round 5 regression (#114 P2 #1)
# ---------------------------------------------------------------------------


def test_recipient_seen_keys_on_normalized_name_so_same_uei_sibling_detects_parent_conflict(monkeypatch):
    assert_worktree_import(usa)
    assert_worktree_import(gc)
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    source = usa.USASpendingSource()

    shared_uei = "UUUUUUUUUUU1"

    def _row(awd: str, idx: int, name: str) -> dict:
        return {
            **_api_row(awd, amount=5_000_000),
            "generated_internal_id": f"CONT_{awd}",
            "internal_id": idx,
            "Recipient Name": name,
            "Recipient UEI": shared_uei,
        }

    c1 = _row("C1", 2001, "BETA INC")
    c2 = _row("C2", 2002, "ACME CORP")
    c3 = _row("C3", 2003, "  beta inc  ")
    c4 = _row("C4", 2004, "ACME CORP")
    by_awd = {r["generated_internal_id"]: r for r in (c1, c2, c3, c4)}
    detail_calls: list[str] = []

    def fake_request(_provider, method, url, **_kw):
        if method == "POST":
            return httpx.Response(
                200,
                json={"results": [c1, c2, c3, c4], "page_metadata": {"page": 1, "hasNext": False}},
            )
        detail_calls.append(url)
        awd_key = next(k for k in by_awd if k in url)
        row = by_awd[awd_key]
        return httpx.Response(
            200,
            json={
                "generated_unique_award_id": row["generated_internal_id"],
                "id": row["internal_id"],
                "recipient": {
                    "recipient_uei": shared_uei,
                    "parent_recipient_uei": None,
                    "parent_recipient_name": "BETA INC",
                },
            },
        )

    sec_cw = {
        "version": "sec_conflict_r5",
        "verified_uei_issuers": {},
        "verified_uei_no_listed_target": {},
        "verified_legal_name_issuers": {
            "BETA INC": {
                "cik": "0002000001",
                "issuer_name": "BETA INC",
                "provenance": ["https://data.sec.gov/files/company_tickers.json"],
                "reviewed_on": "2026-10-15",
                "ticker": "BETA",
            },
            "ACME CORP": {
                "cik": "0002000002",
                "issuer_name": "ACME CORP",
                "provenance": ["https://data.sec.gov/files/company_tickers.json"],
                "reviewed_on": "2026-10-15",
                "ticker": "ACME",
            },
        },
    }

    with patch.object(usa, "provider_request", side_effect=fake_request):
        res = source.search_contracts(date_from="2026-10-01", date_to=SESSION_DATE, min_amount=1_000_000)

    # C1 (BETA INC) negatively cached for (uei, "beta inc"); C2 & C4 (ACME CORP) both fetched
    # because distinct_parent_name is True; C3 ("  beta inc  ") deduplicates against C1.
    assert len(detail_calls) == 3
    assert any("CONT_C1" in u for u in detail_calls)
    assert any("CONT_C2" in u for u in detail_calls)
    assert not any("CONT_C3" in u for u in detail_calls)
    assert any("CONT_C4" in u for u in detail_calls)

    attr = res.coverage["issuer_attribution"]
    assert attr["detail_lookups_performed"] == 3
    assert attr["detail_lookups_deduplicated"] == 1
    assert attr["detail_lookups_skipped"] == 0

    assert [r["recipient_identity_status"] for r in res] == [
        "native_award_verified",
        "native_award_verified",
        "search_recipient",
        "native_award_verified",
    ]

    r1 = gc.resolve_govt_contract_issuer(res[0], crosswalk=sec_cw)
    r2 = gc.resolve_govt_contract_issuer(res[1], crosswalk=sec_cw)
    r3 = gc.resolve_govt_contract_issuer(res[2], crosswalk=sec_cw)
    r4 = gc.resolve_govt_contract_issuer(res[3], crosswalk=sec_cw)
    assert r1["verified"] is True and r1["ticker"] == "BETA"
    assert r2["verified"] is False and r2["reason"] == "conflicting_recipient_issuer"
    assert r3["verified"] is True and r3["ticker"] == "BETA"
    assert r4["verified"] is False and r4["reason"] == "conflicting_recipient_issuer"

