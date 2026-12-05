"""Behavioral and regression tests for bounded two-hop Tier B pull search."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from typing import Any

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.experiments._common import xnys_sessions_between
from tradingagents.strategies.experiments.pull_search import (
    EASTERN_TZ,
    MAX_CALL_OUTPUT_BYTES,
    PullCallSpec,
    SEC_USER_AGENT_ENV,
    build_default_tool_registry,
    build_local_db_tool_registry,
    build_pull_signal_metadata,
    compute_cache_key,
    fetch_sec_submissions,
    filter_causal_payload,
    normalize_sec_submissions,
    normalize_utc,
    run_pull_search,
    session_close_cutoff_utc,
)
from tradingagents.strategies.runtime_deadline import model_budget
from tradingagents.strategies.state.generation_db import GenerationDB


def test_worktree_import_resolution() -> None:
    assert_worktree_import()


def test_two_hop_prev_chaining_and_no_re_resolution() -> None:
    seen_args: dict[str, dict[str, Any]] = {}

    def _journal(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        seen_args["c1"] = dict(args)
        return {
            "items": [
                {
                    "cik": "0000320193",
                    "injected": "prev:c1.items.0.cik",
                    "available_at": "2026-06-15T18:00:00Z",
                }
            ]
        }

    def _sec(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        seen_args["c2"] = dict(args)
        return {
            "cik": args["cik"],
            "items": [
                {
                    "form": "8-K",
                    "filingDate": "2026-06-15",
                    "acceptanceDateTime": "2026-06-15T15:30:00-04:00",
                }
            ],
        }

    bundle = run_pull_search(
        [
            PullCallSpec("c1", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
            PullCallSpec(
                "c2",
                "get_sec_submissions",
                {"cik": "prev:c1.items.0.cik", "nested": {"echo": ["prev:c1.items.0.injected"]}},
                hop=2,
            ),
        ],
        as_of_session="2026-06-15",
        now_utc=datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc),
        handlers={"get_prior_journal": _journal, "get_sec_submissions": _sec},
    )

    assert bundle.executed_calls == 2
    assert [r.status for r in bundle.receipts] == ["ok", "ok"]
    assert seen_args["c2"]["cik"] == "0000320193"
    assert seen_args["c2"]["nested"]["echo"] == ["prev:c1.items.0.cik"]
    assert len(bundle.outputs["c2"]["items"]) == 1
    assert isinstance(bundle.to_dict()["receipts"], list)
    assert bundle.receipts[0].to_dict()["call_id"] == "c1"


@pytest.mark.parametrize(
    "bad_ref",
    [
        "prev:", "prev:c1.", "prev:c1..items", "prev:unknown.items.0",
        "prev:c1._secret", "prev:c1.__class__.__mro__", "prev:_hidden.x",
        "prev:c1.items.99", "prev:c1.items.-1", "prev:c1.items.not_an_int",
        "prev:c1.items.0.cik.deep", "prev:c1.missing_key",
    ],
)
def test_invalid_prev_refs_rejected_without_handler_invocation(bad_ref: str) -> None:
    hop2_called = False

    def _journal(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {"_secret": "nope", "items": [{"cik": "0000320193", "available_at": "2026-06-15T18:00:00Z"}]}

    def _news(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        nonlocal hop2_called
        hop2_called = True
        return {"items": []}

    bundle = run_pull_search(
        [
            PullCallSpec("c1", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
            PullCallSpec("c2", "get_company_news", {"q": bad_ref}, hop=2),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": _journal, "get_company_news": _news},
    )
    assert not hop2_called
    assert [r.status for r in bundle.receipts] == ["ok", "invalid_ref"]
    assert "c2" not in bundle.outputs


def test_forward_self_and_mutual_cyclic_refs_rejected() -> None:
    calls_made: list[str] = []

    def _ok(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        calls_made.append(str(args))
        return {"items": [{"val": "x", "available_at": "2026-06-15T12:00:00Z"}]}

    fwd = run_pull_search(
        [
            PullCallSpec("c1", "get_prior_journal", {"x": "prev:c2.items.0.val"}, hop=1),
            PullCallSpec("c2", "get_prior_journal", {"ticker": "AAPL"}, hop=2),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": _ok},
    )
    assert [r.status for r in fwd.receipts] == ["invalid_ref", "ok"]

    calls_made.clear()
    cyc = run_pull_search(
        [
            PullCallSpec("s1", "get_prior_journal", {"x": "prev:s1.items.0"}, hop=1),
            PullCallSpec("a", "get_prior_journal", {"x": "prev:b.items.0"}, hop=1),
            PullCallSpec("b", "get_prior_journal", {"x": "prev:a.items.0"}, hop=2),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": _ok},
    )
    assert calls_made == []
    assert [r.status for r in cyc.receipts] == ["invalid_ref", "invalid_ref", "invalid_ref"]


def test_hop_cap_blocks_same_hop_chain_and_large_item_hop2_chaining() -> None:
    """Regression: max_hops=1 cannot run a 4-hop same-hop chain; large items[0] still chains to hop 2."""
    executed: list[str] = []

    def _chain(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        executed.append(str(args))
        return {"items": [{"v": len(executed) + 1, "available_at": "2026-06-15T12:00:00Z"}]}

    same_hop = run_pull_search(
        [
            PullCallSpec("c1", "get_prior_journal", {"v": 1}, hop=1),
            PullCallSpec("c2", "get_prior_journal", {"v": "prev:c1.items.0.v"}, hop=1),
            PullCallSpec("c3", "get_prior_journal", {"v": "prev:c2.items.0.v"}, hop=1),
            PullCallSpec("c4", "get_prior_journal", {"v": "prev:c3.items.0.v"}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_hops=1,
        handlers={"get_prior_journal": _chain},
    )
    assert len(executed) == 1
    assert [r.status for r in same_hop.receipts] == ["ok", "invalid_ref", "invalid_ref", "invalid_ref"]

    seen_cik: list[str] = []

    def _huge_item(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {
            "items": [
                {"cik": "0000320193", "blob": "X" * 500, "available_at": "2026-06-15T12:00:00Z"},
                {"cik": "0000999999", "available_at": "2026-06-16T12:00:00Z"},  # future -> filtered!
            ]
        }

    def _sec(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        seen_cik.append(args["cik"])
        return {"cik": args["cik"], "items": []}

    chained = run_pull_search(
        [
            PullCallSpec("c1", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
            PullCallSpec("c2", "get_sec_submissions", {"cik": "prev:c1.items.0.cik"}, hop=2),
            PullCallSpec("c3", "get_sec_submissions", {"cik": "prev:c1.items.1.cik"}, hop=2),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_output_bytes=128,
        handlers={"get_prior_journal": _huge_item, "get_sec_submissions": _sec},
    )
    assert chained.receipts[0].truncated is True
    assert chained.receipts[0].output_bytes <= 128
    assert chained.outputs["c1"]["items"] == []  # bounded output truncated items[0]
    assert chained.receipts[1].status == "ok"
    assert seen_cik == ["0000320193"]  # hop 2 resolved untruncated causally-filtered payload
    assert chained.receipts[2].status == "invalid_ref"  # future item stayed unreachable


def test_bounds_max_calls_max_hops_allowlist_and_deadline() -> None:
    for kw in ({"max_calls": 2}, {"max_calls": 7}, {"max_calls": True}, {"max_hops": 3}):
        with pytest.raises(ValueError):
            run_pull_search([], as_of_session="2026-06-15", **kw)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_pull_search(
            [PullCallSpec("dup", "get_prior_journal", {}, hop=1), PullCallSpec("dup", "get_prior_journal", {}, hop=1)],
            as_of_session="2026-06-15",
        )

    invocations = 0

    def _handler(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        nonlocal invocations
        invocations += 1
        return {"items": [{"ok": True, "available_at": "2026-06-15T15:00:00Z"}]}

    bundle = run_pull_search(
        [PullCallSpec(f"c{i}", "get_prior_journal", {"i": i}, hop=1) for i in range(5)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_calls=3,
        handlers={"get_prior_journal": _handler},
    )
    assert invocations == 3
    assert [r.status for r in bundle.receipts] == ["ok", "ok", "ok", "call_limit_exceeded", "call_limit_exceeded"]

    hop_and_tool = run_pull_search(
        [PullCallSpec("h3", "get_prior_journal", {}, hop=3), PullCallSpec("bad", "exec_shell", {}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": _handler},
    )
    assert [r.status for r in hop_and_tool.receipts] == ["hop_limit_exceeded", "tool_not_allowed"]

    invocations = 0
    with model_budget(time.monotonic() - 1.0):
        expired = run_pull_search(
            [PullCallSpec("c0", "get_prior_journal", {}, hop=1)],
            as_of_session="2026-06-15",
            now_utc="2026-06-16T00:00:00Z",
            handlers={"get_prior_journal": _handler},
        )
    assert invocations == 0 and expired.receipts[0].status == "deadline_exceeded"


def test_eight_kib_utf8_output_cap_and_nonfinite_rejection() -> None:
    bundle = run_pull_search(
        [
            PullCallSpec("list_cap", "get_company_news", {"t": "AAPL"}, hop=1),
            PullCallSpec("uni_cap", "get_trailing_returns", {"t": "AAPL"}, hop=1),
            PullCallSpec("bad_nan", "get_short_interest", {"t": "AAPL"}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={
            "get_company_news": lambda _a, _c: {
                "items": [{"id": i, "text": "x" * 200, "available_at": "2026-06-15T12:00:00Z"} for i in range(80)]
            },
            "get_trailing_returns": lambda _a, _c: {"note": "🚀é" * 5000, "observed_at": "2026-06-15T12:00:00Z"},
            "get_short_interest": lambda _a, _c: {"val": float("nan"), "observed_at": "2026-06-15T12:00:00Z"},
        },
    )
    r_list, r_uni, r_nan = bundle.receipts
    assert r_list.status == "ok" and r_list.truncated and r_list.raw_bytes > MAX_CALL_OUTPUT_BYTES >= r_list.output_bytes
    assert len(bundle.outputs["list_cap"]["items"]) > 0
    assert r_uni.status == "ok" and r_uni.truncated and r_uni.output_bytes <= MAX_CALL_OUTPUT_BYTES
    encoded = json.dumps(bundle.outputs["uni_cap"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= MAX_CALL_OUTPUT_BYTES and encoded.decode("utf-8")
    assert r_nan.status == "invalid_payload"


def test_file_cache_snapshot_fallthrough_symlink_and_timeout_status(tmp_path: Path) -> None:
    cache_dir = tmp_path / "pull_cache"
    calls = 0

    def _news(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"items": [{"headline": f"item-{args['ticker']}", "available_at": "2026-06-15T16:00:00Z"}]}

    plan = [PullCallSpec("n1", "get_company_news", {"ticker": "MSFT"}, hop=1)]
    first = run_pull_search(plan, as_of_session="2026-06-15", now_utc="2026-06-16T10:00:00Z", cache_dir=cache_dir, handlers={"get_company_news": _news})
    second = run_pull_search(plan, as_of_session="2026-06-15", now_utc="2026-06-19T23:00:00Z", cache_dir=cache_dir, handlers={"get_company_news": _news})
    assert calls == 1 and first.cache_misses == 1 and second.cache_hits == 1
    assert first.bundle_sha256 == second.bundle_sha256

    # Poisoned post-cutoff cache hit blocks when no valid snapshot is provided...
    ckey = compute_cache_key("get_company_profile", {"ticker": "MSFT"}, "2026-06-15")
    (cache_dir / f"{ckey}.json").write_text(
        json.dumps({
            "cache_key": ckey, "tool": "get_company_profile", "as_of_session": "2026-06-15",
            "as_of_cutoff": "2026-06-15T20:00:00.000000Z", "recorded_at": "2026-06-18T12:00:00Z",
            "payload": {"sector": "Tech", "observed_at": "2026-06-15T12:00:00Z"},
        }),
        encoding="utf-8",
    )
    prof_plan = [PullCallSpec("p1", "get_company_profile", {"ticker": "MSFT"}, hop=1)]
    blocked = run_pull_search(prof_plan, as_of_session="2026-06-15", now_utc="2026-06-20T00:00:00Z", cache_dir=cache_dir)
    assert blocked.receipts[0].status == "non_pit_endpoint_blocked"

    # ...and falls through cleanly to a valid pre-cutoff caller snapshot!
    snap_ok = run_pull_search(
        prof_plan,
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        cache_dir=cache_dir,
        snapshots={ckey: {"recorded_at": "2026-06-15T18:00:00Z", "payload": {"sector": "Software", "observed_at": "2026-06-15T18:00:00Z"}}},
    )
    assert snap_ok.receipts[0].status == "ok" and snap_ok.receipts[0].cache_hit is False
    assert snap_ok.outputs["p1"]["sector"] == "Software"

    # SourceFetchError(reason_code="timeout") maps to receipt status "timeout"; missing handler -> "unconfigured_tool".
    err_bundle = run_pull_search(
        [
            PullCallSpec("t1", "get_company_news", {"q": "slow"}, hop=1),
            PullCallSpec("u1", "get_prior_journal", {"ticker": "MSFT"}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        handlers={"get_company_news": lambda _a, _c: (_ for _ in ()).throw(SourceFetchError("timed out", reason_code="timeout"))},
    )
    assert [r.status for r in err_bundle.receipts] == ["timeout", "unconfigured_tool"]

    link = tmp_path / "cache_link"
    link.symlink_to(cache_dir)
    with pytest.raises(ValueError, match="symlink"):
        run_pull_search(plan, as_of_session="2026-06-15", cache_dir=link)


def test_historical_non_pit_endpoints_blocked_unless_prec_cutoff_snapshot() -> None:
    live_calls = 0

    def _live_profile(_a: dict[str, Any], _c: Any) -> dict[str, Any]:
        nonlocal live_calls
        live_calls += 1
        return {"ticker": "AAPL", "sector": "Tech", "observed_at": "2026-06-15T12:00:00Z"}

    plan = [
        PullCallSpec("prof", "get_company_profile", {"ticker": "AAPL"}, hop=1),
        PullCallSpec("pm", "get_prediction_market", {"ticker": "AAPL"}, hop=1),
    ]
    blocked = run_pull_search(
        plan, as_of_session="2026-06-15", now_utc="2026-06-20T00:00:00Z",
        handlers={"get_company_profile": _live_profile, "get_prediction_market": lambda _a, _c: {"items": []}},
    )
    assert live_calls == 0
    assert [r.status for r in blocked.receipts] == ["non_pit_endpoint_blocked", "non_pit_endpoint_blocked"]

    ck_prof = compute_cache_key("get_company_profile", {"ticker": "AAPL"}, "2026-06-15")
    ck_pm = compute_cache_key("get_prediction_market", {"ticker": "AAPL"}, "2026-06-15")
    mixed = run_pull_search(
        plan, as_of_session="2026-06-15", now_utc="2026-06-20T00:00:00Z",
        snapshots={
            ck_prof: {"recorded_at": "2026-06-15T19:00:00Z", "payload": {"ticker": "AAPL", "sector": "Tech", "observed_at": "2026-06-15T19:00:00Z"}},
            ck_pm: {"recorded_at": "2026-06-15T20:05:00Z", "payload": {"items": [{"market_id": "M1", "observed_at": "2026-06-15T19:00:00Z"}]}},
        },
        handlers={"get_company_profile": _live_profile},
    )
    assert live_calls == 0 and [r.status for r in mixed.receipts] == ["ok", "non_pit_endpoint_blocked"]

    reg = build_default_tool_registry({"get_company_profile": _live_profile}, snapshot_backed_tools=("get_company_profile",))
    assert run_pull_search([plan[0]], as_of_session="2026-06-15", now_utc="2026-06-20T00:00:00Z", registry=reg).receipts[0].status == "ok"
    assert run_pull_search([plan[0]], as_of_session="2026-06-15", now_utc="2026-06-15T19:30:00Z", handlers={"get_company_profile": _live_profile}).receipts[0].status == "ok"
    assert live_calls == 2


def test_causal_filter_date_only_half_day_envelope_leak_and_overflow() -> None:
    def _news(_a: dict[str, Any], _c: Any) -> dict[str, Any]:
        return {
            "items": [
                {"id": "ok_utc", "available_at": "2026-06-15T19:59:59Z"},
                {"id": "ok_offset", "observed_at": "2026-06-15T22:00:00+02:00"},
                {"id": "ok_prev_date", "date": "2026-06-12"},
                {"id": "same_day_date_dropped", "date": "2026-06-15"},
                {"id": "future_ts", "available_at": "2026-06-15T20:00:01Z"},
                {"id": "future_date", "date": "2026-06-16"},
                {"id": "mixed_future", "available_at": "2026-06-15T18:00:00Z", "published_at": "2026-06-15T20:05:00Z"},
                {"id": "undated_missing"},
                {"id": "undated_blank", "available_at": "   "},
                {"id": "undated_naive", "available_at": "2026-06-15T12:00:00", "date": "2026-06-12"},
                "raw-scalar-undated",
            ]
        }

    bundle = run_pull_search(
        [PullCallSpec("n", "get_company_news", {"ticker": "AAPL"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        handlers={"get_company_news": _news},
    )
    assert [x["id"] for x in bundle.outputs["n"]["items"]] == ["ok_utc", "ok_offset", "ok_prev_date"]
    assert bundle.receipts[0].dropped_future_items == 4
    assert bundle.receipts[0].dropped_undated_items == 4

    # Envelope leak regressions: post-cutoff / invalid envelope returns {} with ZERO leaked top-level keys.
    cutoff = session_close_cutoff_utc("2026-06-15")
    leaked, fut, und = filter_causal_payload(
        {"recorded_at": "2026-09-01T00:00:00Z", "summary": "FUTURE MERGER!", "pull_score": 0.99, "items": [{"id": "a", "available_at": "2026-06-15T12:00:00Z"}]},
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert leaked == {} and fut == 1 and und == 0

    bad_env, fut2, und2 = filter_causal_payload(
        {"recorded_at": "not-a-timestamp", "summary": "LEAK", "items": []},
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert bad_env == {} and fut2 == 0 and und2 == 1

    # Undated top-level scalars are stripped from list envelopes and empty non-list envelopes.
    stripped, _, und3 = filter_causal_payload(
        {"summary": "UNDATED MERGER!", "pull_score": 0.99, "items": [{"id": "ok", "available_at": "2026-06-15T18:00:00Z"}]},
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert stripped == {"items": [{"id": "ok", "available_at": "2026-06-15T18:00:00Z"}]} and und3 == 2

    scalar_undated, _, und4 = filter_causal_payload(
        {"summary": "UNDATED", "pull_score": 0.99},
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert scalar_undated == {} and und4 == 1

    # Verified <= cutoff envelope keeps top-level summary while still filtering items.
    ok_env, fut5, _ = filter_causal_payload(
        {"recorded_at": "2026-06-15T18:00:00Z", "summary": "VALID", "items": [{"id": "late", "available_at": "2026-06-16T00:00:00Z"}]},
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert ok_env == {"recorded_at": "2026-06-15T18:00:00Z", "summary": "VALID", "items": []} and fut5 == 1

    # Half-day Black Friday 2026-11-27 closes at 18:00Z (13:00 EST), NOT 21:00Z!
    bf_close = session_close_cutoff_utc("2026-11-27")
    assert bf_close == datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    bf_bundle = run_pull_search(
        [PullCallSpec("bf", "get_company_news", {"ticker": "AAPL"}, hop=1)],
        as_of_session="2026-11-27",
        now_utc="2026-12-01T00:00:00Z",
        handlers={"get_company_news": lambda _a, _c: {"items": [
            {"id": "pre", "available_at": "2026-11-27T17:59:00Z"},
            {"id": "post_halfday", "available_at": "2026-11-27T18:30:00Z"},
        ]}},
    )
    assert [x["id"] for x in bf_bundle.outputs["bf"]["items"]] == ["pre"]
    assert bf_bundle.receipts[0].dropped_future_items == 1

    # Winter EST close & non-XNYS holiday/weekend rejection + overflow guard.
    assert session_close_cutoff_utc("2026-01-15") == datetime(2026, 1, 15, 21, 0, tzinfo=timezone.utc)
    assert session_close_cutoff_utc("2026-06-15").astimezone(EASTERN_TZ).hour == 16
    with pytest.raises(ValueError, match="XNYS"):
        session_close_cutoff_utc("2026-11-26")  # Thanksgiving
    with pytest.raises(ValueError, match="timezone-aware"):
        normalize_utc(datetime(2026, 6, 15, 16, 0))
    with pytest.raises(ValueError):
        normalize_utc("9999-12-31T23:00:00-02:00")


def test_sec_et_as_z_safeguard_archive_metadata_and_historical_issuer_stripping() -> None:
    raw_sec = {
        "cik": "0000320193",
        "name": "Apple Inc.",
        "tickers": ["AAPL"],
        "sic": "3571",
        "sicDescription": "Electronic Computers",
        "filings": {
            "files": [
                {"name": "CIK0000320193-submissions-001.json", "filingCount": 500},
                {"name": "CIK0000320193-submissions-002.json", "filingCount": 500},
            ],
            "recent": {
                "accessionNumber": ["EXPLICIT_PRE", "Z_SAFE", "Z_EDT_POST", "Z_UTC_1930_AMBIG", "EXPLICIT_POST", "EMPTY", "NAIVE"],
                "form": ["8-K"] * 7,
                "filingDate": ["2026-06-15"] * 7,
                "acceptanceDateTime": [
                    "2026-06-15T15:30:00-04:00",  # unambiguous 19:30Z <= 20:00Z -> KEEP
                    "2026-06-15T15:30:00.000Z",   # max(15:30Z, 19:30Z) = 19:30Z <= 20:00Z -> KEEP
                    "2026-06-15T16:30:00.000Z",   # 16:30 EDT stamped Z -> max=20:30Z > 20:00Z -> DROP!
                    "2026-06-15T19:30:00Z",       # real UTC 19:30Z ambiguous w/ 19:30 EDT (23:30Z) -> DROP fail-closed!
                    "2026-06-15T16:05:00-04:00",  # explicit 20:05Z -> DROP
                    "",                           # undated
                    "2026-06-15T14:00:00",        # naive -> undated
                ],
            },
        },
    }

    hist = run_pull_search(
        [PullCallSpec("s", "get_sec_submissions", {"cik": "320193"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        handlers={"get_sec_submissions": lambda _a, _c: raw_sec},
    )
    out = hist.outputs["s"]
    assert [x["accessionNumber"] for x in out["items"]] == ["EXPLICIT_PRE", "Z_SAFE"]
    assert hist.receipts[0].dropped_future_items == 3
    assert hist.receipts[0].dropped_undated_items == 2
    assert out["has_archived_filings"] is True and out["archived_file_count"] == 2
    # Live mutable issuer metadata omitted on historical replay.
    for live_key in ("name", "tickers", "sic", "sicDescription"):
        assert live_key not in out

    # Next session (2026-06-16 close 20:00Z) admits 2026-06-15 19:30Z (max=23:30Z <= next-day 20:00Z).
    next_day = run_pull_search(
        [PullCallSpec("s", "get_sec_submissions", {"cik": "320193"}, hop=1)],
        as_of_session="2026-06-16",
        now_utc="2026-06-20T00:00:00Z",
        handlers={"get_sec_submissions": lambda _a, _c: raw_sec},
    )
    assert "Z_UTC_1930_AMBIG" in [x["accessionNumber"] for x in next_day.outputs["s"]["items"]]

    # Live call (cutoff >= now_utc) retains issuer metadata; empty archive files reported False/0.
    live_norm = normalize_sec_submissions({"cik": "0000320193", "name": "Apple Inc.", "tickers": ["AAPL"], "sic": "3571", "filings": {"recent": {"accessionNumber": []}, "files": []}}, is_historical=False)
    assert live_norm["name"] == "Apple Inc." and live_norm["has_archived_filings"] is False and live_norm["archived_file_count"] == 0

    # Winter EST explicit offset: 15:30-05:00 == 20:30Z <= 21:00Z kept; 16:01-05:00 == 21:01Z dropped.
    winter = run_pull_search(
        [PullCallSpec("sw", "get_sec_submissions", {"cik": "320193"}, hop=1)],
        as_of_session="2026-01-15",
        now_utc="2026-01-20T00:00:00Z",
        handlers={"get_sec_submissions": lambda _a, _c: {"items": [
            {"accessionNumber": "PRE", "acceptanceDateTime": "2026-01-15T15:30:00-05:00"},
            {"accessionNumber": "POST", "acceptanceDateTime": "2026-01-15T16:01:00-05:00"},
        ]}},
    )
    assert [x["accessionNumber"] for x in winter.outputs["sw"]["items"]] == ["PRE"]


def test_sec_fetch_routes_through_provider_request_and_slot_with_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)
    monkeypatch.delenv(SEC_USER_AGENT_ENV, raising=False)
    with pytest.raises(SourceFetchError) as exc_info:
        fetch_sec_submissions("320193")
    assert exc_info.value.reason_code == "provider_error" and SEC_USER_AGENT_ENV in str(exc_info.value)

    res = run_pull_search([PullCallSpec("s1", "get_sec_submissions", {"cik": "320193"}, hop=1)], as_of_session="2026-06-15", now_utc="2026-06-16T00:00:00Z")
    assert res.receipts[0].status == "source_error" and SEC_USER_AGENT_ENV in (res.receipts[0].error or "")

    monkeypatch.setenv(SEC_USER_AGENT_ENV, "EventEdgeResearch/1.0 test@example.com")
    with pytest.raises(ValueError, match="cik"):
        fetch_sec_submissions("../etc/passwd")

    slot_providers: list[tuple[str, tuple[Any, ...]]] = []
    orig_slot = request_policy._slot

    def _spy_slot(budget: Any) -> Any:
        slot_providers.append((budget.provider, budget.limits))
        return orig_slot(budget)

    monkeypatch.setattr(request_policy, "_slot", _spy_slot)

    attempts = 0
    captured: dict[str, str] = {}

    def _transport(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        captured["url"] = str(request.url)
        captured["ua"] = request.headers.get("User-Agent", "")
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limited"})
        return httpx.Response(200, json={
            "cik": "0000320193", "name": "Apple Inc.",
            "filings": {"files": [{"name": "a.json"}], "recent": {
                "accessionNumber": ["0001-26-000001"], "form": ["10-Q"],
                "filingDate": ["2026-06-10"], "acceptanceDateTime": ["2026-06-10T14:00:00-04:00"],
            }},
        })

    with request_policy.provider_budget("sec_edgar", time.monotonic() + 10.0, max_attempts=3, sleep=lambda _: None, base_backoff=0.0, jitter=0.0):
        with httpx.Client(transport=httpx.MockTransport(_transport)) as client:
            doc = fetch_sec_submissions("320193", client=client)

    assert attempts == 2
    assert slot_providers == [("sec_edgar", ((8, 1),)), ("sec_edgar", ((8, 1),))]
    assert captured == {"url": "https://data.sec.gov/submissions/CIK0000320193.json", "ua": "EventEdgeResearch/1.0 test@example.com"}
    assert doc["items"][0]["form"] == "10-Q" and doc["has_archived_filings"] is True and doc["archived_file_count"] == 1


def test_build_local_db_tool_registry_readonly_and_causal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)
    cal = list(xnys_sessions_between("2026-05-01", "2026-05-20"))
    db_path = tmp_path / "gen.sqlite3"
    with GenerationDB(db_path) as db, db.connect() as conn:
        conn.execute("INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, payload_json) VALUES ('ep1', 'g', 3, 'active', ?, '{}')", (cal[0],))
        # Raw adjusted=0 marks for AAPL with verified 2:1 split on cal[4] and $2 dividend on cal[5].
        for i, sess in enumerate(cal[:9]):
            px = 100.0 if i < 4 else (55.0 if i == 4 else 60.0)
            conn.execute(
                "INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted) VALUES (?, 'AAPL', ?, ?, ?, ?, ?, 'test', ?, 0)",
                (f"m-a-{sess}", sess, f"{px}", f"{px}", f"{px}", f"{px}", f"{sess}T20:00:00Z"),
            )
            # NVDA has an unverified split on cal[4] -> must fail closed.
            conn.execute(
                "INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted) VALUES (?, 'NVDA', ?, '100', '100', '100', '50', 'test', ?, 0)",
                (f"m-n-{sess}", sess, f"{sess}T20:00:00Z"),
            )
        conn.execute("INSERT INTO corporate_actions (action_id, ticker, session, action_type, ratio, cash_per_share, source, fetched_at, verified) VALUES ('s1', 'AAPL', ?, 'split', '2.0', NULL, 'test', ?, 1)", (cal[4], f"{cal[4]}T20:00:00Z"))
        conn.execute("INSERT INTO corporate_actions (action_id, ticker, session, action_type, ratio, cash_per_share, source, fetched_at, verified) VALUES ('d1', 'AAPL', ?, 'cash_dividend', NULL, '2.0', 'test', ?, 1)", (cal[5], f"{cal[5]}T20:00:00Z"))
        conn.execute("INSERT INTO corporate_actions (action_id, ticker, session, action_type, ratio, cash_per_share, source, fetched_at, verified) VALUES ('s2', 'NVDA', ?, 'split', '2.0', NULL, 'test', ?, 0)", (cal[4], f"{cal[4]}T20:00:00Z"))
        # Prior signal (< cal[5]), same-day signal (== cal[5]), and future signal (> cal[5]).
        for sid, sess, note in (("sig_prior", cal[2], "prior beat"), ("sig_same", cal[5], "same-day"), ("sig_future", cal[7], "FUTURE")):
            conn.execute(
                "INSERT INTO signals (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction, event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash) "
                "VALUES (?, 'ep1', 'p', ?, 'earnings_call', 'AAPL', 'long', ?, ?, ?, '100', ?, 'eh')",
                (sid, f"ev-{sid}", f"{sess}T15:00:00Z", f"{sess}T15:05:00Z", sess, f"{sess}T20:00:00Z"),
            )
            ctx = {"signal": {"ticker": "AAPL", "score": 0.77, "metadata": {"cik": "320193", "thesis": note}}}
            conn.execute("INSERT INTO signal_candidate_contexts (signal_id, payload_json, payload_hash, captured_at) VALUES (?, ?, 'ph', ?)", (sid, json.dumps(ctx), f"{sess}T20:00:00Z"))

    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    reg = build_local_db_tool_registry(db_path, include_sec=False)
    assert reg["get_company_profile"].snapshot_only and reg["get_company_profile"].non_pit
    assert reg["get_prediction_market"].snapshot_only and reg["get_prediction_market"].non_pit
    assert reg["get_short_interest"].snapshot_only and reg["get_company_news"].snapshot_only
    assert not reg["get_prior_journal"].snapshot_only and not reg["get_trailing_returns"].snapshot_only
    assert reg["get_sec_submissions"].handler is None

    bundle = run_pull_search(
        [
            PullCallSpec("j1", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
            PullCallSpec("r_aapl", "get_trailing_returns", {"ticker": "AAPL", "windows": [5]}, hop=1),
            PullCallSpec("r_nvda", "get_trailing_returns", {"ticker": "NVDA", "windows": [5]}, hop=1),
        ],
        as_of_session=cal[5],
        now_utc="2026-06-01T00:00:00Z",
        registry=reg,
    )
    assert [r.status for r in bundle.receipts] == ["ok", "ok", "ok"]
    j_items = bundle.outputs["j1"]["items"]
    assert [x["signal_id"] for x in j_items] == ["sig_prior"]
    assert j_items[0]["cik"] == "0000320193" and j_items[0]["summary"] == "prior beat"
    # AAPL cal[0]=100 -> 2:1 split -> 2 shares * 60 + 2 * $2 div = 124 -> +0.24!
    assert bundle.outputs["r_aapl"]["items"][0]["total_return"] == pytest.approx(0.24)
    # NVDA unverified split -> fails closed with None + skip_reason.
    nvda_item = bundle.outputs["r_nvda"]["items"][0]
    assert nvda_item["total_return"] is None and nvda_item["skip_reason"] == "unadjusted_corporate_action"
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha

    # Intraday cutoff before cal[5] close cannot peek at cal[5]'s closing mark!
    intraday = run_pull_search(
        [PullCallSpec("r_intra", "get_trailing_returns", {"ticker": "AAPL", "windows": [4]}, hop=1)],
        as_of_session=cal[5],
        as_of_cutoff=f"{cal[5]}T15:00:00Z",
        now_utc="2026-06-01T00:00:00Z",
        registry=reg,
    )
    assert intraday.outputs["r_intra"]["items"][0]["end_session"] == cal[4]

    # db_path=None leaves local DB handlers unconfigured while honoring include_sec.
    no_db = build_local_db_tool_registry(None, include_sec=True)
    assert no_db["get_prior_journal"].handler is None and no_db["get_trailing_returns"].handler is None
    assert no_db["get_sec_submissions"].handler is not None


def test_build_pull_signal_metadata_canonical_and_validation() -> None:
    bundle = run_pull_search(
        [PullCallSpec("j1", "get_prior_journal", {"ticker": "NVDA"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": lambda _a, _c: {"items": [{"note": "prior beat", "available_at": "2026-06-14T18:00:00Z"}]}},
    )
    meta = build_pull_signal_metadata(bundle, pull_llm_conviction=0.84, pull_score=0.80, pull_direction="long")
    assert meta["pull_llm_conviction"] == pytest.approx(0.84)
    assert meta["pull_direction"] == "long"
    assert meta["pull_evidence"]["bundle_sha256"] == bundle.bundle_sha256
    assert len(meta["pull_evidence"]["items"]) == 1

    with pytest.raises(ValueError):
        build_pull_signal_metadata(bundle, pull_llm_conviction=1.5)
    with pytest.raises(ValueError):
        build_pull_signal_metadata(bundle, pull_direction="sideways")
