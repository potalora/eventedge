"""Behavioral and regression tests for bounded two-hop Tier B pull search."""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

import httpx
import pytest

from tests.conftest import assert_worktree_import, deny_live_sockets
from tradingagents.strategies.data_sources import request_policy
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.ids import sha256_canonical
from tradingagents.strategies.experiments import pull_search as pull_search_mod
from tradingagents.strategies.experiments._common import load_readonly_corpus, xnys_sessions_between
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
    resolve_prev_args,
    run_pull_search,
    session_close_cutoff_utc,
    truncate_payload_to_bytes,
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


def test_r2_causal_filter_envelope_keys_nested_data_and_multi_date() -> None:
    """Bug #6: published_at/timestamp in envelope, recursive nested filtering, all date keys."""
    cutoff = session_close_cutoff_utc("2026-06-15")

    # (a) published_at and timestamp checked fail-closed alongside recorded_at.
    for extra_key in ("published_at", "timestamp"):
        out, fut, und = filter_causal_payload(
            {"recorded_at": "2026-06-15T12:00:00Z", extra_key: "2026-09-01T00:00:00Z", "summary": "FUTURE MERGER", "items": []},
            tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
        )
        assert out == {} and fut == 1 and und == 0

        out_bad, fut_bad, und_bad = filter_causal_payload(
            {"recorded_at": "2026-06-15T12:00:00Z", extra_key: "not-a-ts", "summary": "BAD", "items": []},
            tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
        )
        assert out_bad == {} and fut_bad == 0 and und_bad == 1

    # (b) has_env_ts=True filters ALL nested lists/dicts recursively (not only _ENVELOPE_LIST_KEYS).
    nested_out, fut2, und2 = filter_causal_payload(
        {
            "recorded_at": "2026-06-15T12:00:00Z",
            "items": [],
            "data": [
                {"id": "ok", "available_at": "2026-06-15T10:00:00Z"},
                {"id": "future", "available_at": "2026-09-01T00:00:00Z"},
                {"id": "undated"},
            ],
            "nested_future": {"available_at": "2026-09-01T00:00:00Z", "secret": "LEAK"},
            "nested_box": {"rows": [{"available_at": "2026-09-01T00:00:00Z"}]},
        },
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert [x["id"] for x in nested_out["data"]] == ["ok"]
    assert "nested_future" not in nested_out
    assert nested_out["nested_box"] == {"rows": []}
    assert fut2 == 3 and und2 == 1

    # Envelope with recorded_at and NO _ENVELOPE_LIST_KEYS still filters "data".
    no_std_list, fut_ns, und_ns = filter_causal_payload(
        {"recorded_at": "2026-06-15T12:00:00Z", "data": [{"available_at": "2026-09-01T00:00:00Z"}]},
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert no_std_list["data"] == [] and fut_ns == 1 and und_ns == 0

    # (c) _DATE_FALLBACK_KEYS checks ALL present date keys fail-closed (no early return on first key).
    multi_date, fut3, und3 = filter_causal_payload(
        {
            "items": [
                {"id": "bad_session", "date": "2026-06-12", "session": "2026-06-20"},
                {"id": "bad_settle", "date": "2026-06-12", "settlement_date": "2026-06-15"},
                {"id": "bad_parse", "date": "2026-06-12", "session": "not-a-date"},
                {"id": "all_past", "date": "2026-06-11", "session": "2026-06-12", "settlement_date": "2026-06-12"},
            ]
        },
        tool="get_company_news", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert [x["id"] for x in multi_date["items"]] == ["all_past"]
    assert fut3 == 2 and und3 == 1


def test_r2_cache_key_and_read_verify_as_of_cutoff(tmp_path: Path) -> None:
    """Bug #7: intraday (15:00Z) and EOD (20:00Z) runs sharing cache_dir never cross-contaminate."""
    cal = list(xnys_sessions_between("2026-05-01", "2026-05-20"))
    sess = cal[5]
    db_path = tmp_path / "gen.sqlite3"
    with GenerationDB(db_path) as db, db.connect() as conn:
        conn.execute("INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, payload_json) VALUES ('ep1', 'g', 3, 'active', ?, '{}')", (cal[0],))
        for i, s in enumerate(cal[:7]):
            px = 100.0 + i
            conn.execute(
                "INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted) VALUES (?, 'AAPL', ?, ?, ?, ?, ?, 'test', ?, 1)",
                (f"m-{s}", s, f"{px}", f"{px}", f"{px}", f"{px}", f"{s}T20:00:00Z"),
            )

    reg = build_local_db_tool_registry(db_path, include_sec=False)
    plan = [PullCallSpec("r1", "get_trailing_returns", {"ticker": "AAPL", "windows": [2]}, hop=1)]

    # Canonical cutoff equality across timezone offsets and distinction across instants.
    k_intra = compute_cache_key("get_trailing_returns", {"ticker": "AAPL"}, sess, f"{sess}T15:00:00Z")
    k_intra_offset = compute_cache_key("get_trailing_returns", {"ticker": "AAPL"}, sess, f"{sess}T17:00:00+02:00")
    k_eod = compute_cache_key("get_trailing_returns", {"ticker": "AAPL"}, sess, f"{sess}T20:00:00Z")
    assert k_intra == k_intra_offset
    assert k_intra != k_eod
    assert k_eod == compute_cache_key("get_trailing_returns", {"ticker": "AAPL"}, sess)

    # Intraday -> EOD
    cache1 = tmp_path / "c1"
    b_intra = run_pull_search(plan, as_of_session=sess, as_of_cutoff=f"{sess}T15:00:00Z", now_utc="2026-06-01T00:00:00Z", registry=reg, cache_dir=cache1)
    b_eod = run_pull_search(plan, as_of_session=sess, as_of_cutoff=f"{sess}T20:00:00Z", now_utc="2026-06-01T00:00:00Z", registry=reg, cache_dir=cache1)
    assert b_intra.outputs["r1"]["items"][0]["end_session"] == cal[4]
    assert b_eod.receipts[0].cache_hit is False
    assert b_eod.outputs["r1"]["items"][0]["end_session"] == cal[5]

    # EOD -> Intraday
    cache2 = tmp_path / "c2"
    b_eod2 = run_pull_search(plan, as_of_session=sess, as_of_cutoff=f"{sess}T20:00:00Z", now_utc="2026-06-01T00:00:00Z", registry=reg, cache_dir=cache2)
    b_intra2 = run_pull_search(plan, as_of_session=sess, as_of_cutoff=f"{sess}T15:00:00Z", now_utc="2026-06-01T00:00:00Z", registry=reg, cache_dir=cache2)
    assert b_eod2.outputs["r1"]["items"][0]["end_session"] == cal[5]
    assert b_intra2.receipts[0].cache_hit is False
    assert b_intra2.receipts[0].dropped_future_items == 0
    assert b_intra2.outputs["r1"]["items"][0]["end_session"] == cal[4]

    # Tampered stored as_of_cutoff in cache file is rejected on read.
    ckey = b_eod.receipts[0].cache_key
    assert ckey is not None
    cfile = cache1 / f"{ckey}.json"
    tampered = json.loads(cfile.read_text(encoding="utf-8"))
    tampered["as_of_cutoff"] = f"{sess}T15:00:00.000000Z"
    cfile.write_text(json.dumps(tampered), encoding="utf-8")
    b_re = run_pull_search(plan, as_of_session=sess, as_of_cutoff=f"{sess}T20:00:00Z", now_utc="2026-06-01T00:00:00Z", registry=reg, cache_dir=cache1)
    assert b_re.receipts[0].cache_hit is False


def test_r2_prev_deepcopy_resolved_args_cap_utf8_cache_date_args_and_validators(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bug #13: deepcopy prev:, bounded receipt.resolved_args, UTF-8 cache cap, date args, ticker=None, ASCII CIK."""
    # (a) Hop-2 handler mutating resolved prev: arg must NOT mutate bundle.outputs["c1"] after SHA hashing.
    def _h1(_a: dict[str, Any], _c: Any) -> dict[str, Any]:
        return {"items": [{"val": "orig", "blob": "X" * 1000, "available_at": "2026-06-15T12:00:00Z"}]}

    def _h2_mutate(args: dict[str, Any], _c: Any) -> dict[str, Any]:
        args["ref_items"].append({"injected": True})
        args["ref_items"][0]["val"] = "MUTATED"
        return {"items": [{"ok": True, "available_at": "2026-06-15T12:00:00Z"}]}

    b_iso = run_pull_search(
        [
            PullCallSpec("c1", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
            PullCallSpec("c2", "get_company_news", {"ref_items": "prev:c1.items"}, hop=2),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": _h1, "get_company_news": _h2_mutate},
    )
    assert len(b_iso.outputs["c1"]["items"]) == 1
    assert b_iso.outputs["c1"]["items"][0]["val"] == "orig"
    assert sha256_canonical(b_iso.outputs["c1"])[1] == b_iso.receipts[0].payload_sha256

    # (b) Fan-out prev:c1 across 10 keys keeps receipt.resolved_args bounded <= max_output_bytes.
    b_cap = run_pull_search(
        [
            PullCallSpec("c1", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
            PullCallSpec("c2", "get_company_news", {"ticker": "AAPL", **{f"k{i}": "prev:c1" for i in range(10)}}, hop=2),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_output_bytes=128,
        handlers={
            "get_prior_journal": lambda _a, _c: {"items": [{"blob": "Z" * 10_000, "available_at": "2026-06-15T12:00:00Z"}]},
            "get_company_news": lambda _a, _c: {"items": [{"ok": True, "available_at": "2026-06-15T12:00:00Z"}]},
        },
    )
    r2_args = b_cap.receipts[1].resolved_args
    assert r2_args is not None and r2_args.get("truncated") is True and r2_args.get("ticker") == "AAPL"
    assert len(json.dumps(r2_args, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) <= 128

    # (c) Multibyte UTF-8 (~1.43 MB of "é", which would expand to >4.2 MB under ensure_ascii=True) hits cache cleanly!
    utf8_calls = 0
    big_text = "é" * 716_000  # ~1,432,000 UTF-8 bytes (> 4.29 MB if ASCII-escaped)

    def _big_utf8(_a: dict[str, Any], _c: Any) -> dict[str, Any]:
        nonlocal utf8_calls
        utf8_calls += 1
        return {"recorded_at": "2026-06-15T12:00:00Z", "note": big_text}

    cache_u = tmp_path / "utf8_cache"
    u_plan = [PullCallSpec("u1", "get_company_news", {"ticker": "AAPL"}, hop=1)]
    u1 = run_pull_search(u_plan, as_of_session="2026-06-15", now_utc="2026-06-16T00:00:00Z", cache_dir=cache_u, handlers={"get_company_news": _big_utf8})
    u2 = run_pull_search(u_plan, as_of_session="2026-06-15", now_utc="2026-06-16T00:00:00Z", cache_dir=cache_u, handlers={"get_company_news": _big_utf8})
    assert utf8_calls == 1 and u1.receipts[0].cache_hit is False and u2.receipts[0].cache_hit is True
    assert u1.bundle_sha256 == u2.bundle_sha256

    # (d) date/datetime args with snapshots={} do NOT raise uncaught TypeError.
    d_bundle = run_pull_search(
        [PullCallSpec("d1", "get_company_news", {"since": date(2026, 6, 1), "at": datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        snapshots={},
        handlers={"get_company_news": lambda _a, _c: {"items": [{"ok": True, "available_at": "2026-06-15T12:00:00Z"}]}},
    )
    assert d_bundle.receipts[0].status == "ok"

    # (e) ticker=None / non-str / empty rejected explicitly (never coerced to "NONE").
    db_path = tmp_path / "empty_gen.sqlite3"
    with GenerationDB(db_path):
        pass
    reg = build_local_db_tool_registry(db_path, include_sec=False)
    bad_tkr = run_pull_search(
        [
            PullCallSpec("t_none", "get_prior_journal", {"ticker": None}, hop=1),
            PullCallSpec("t_int", "get_trailing_returns", {"ticker": 123}, hop=1),
            PullCallSpec("t_blank", "get_prior_journal", {"ticker": "   "}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        registry=reg,
    )
    assert [r.status for r in bad_tkr.receipts] == ["source_error", "source_error", "source_error"]
    assert all("ticker" in (r.error or "") for r in bad_tkr.receipts)

    # (f) _normalize_cik rejects non-ASCII digits (Arabic-Indic "٠١٢٣") and huge ints.
    monkeypatch.setenv(SEC_USER_AGENT_ENV, "EventEdgeResearch/1.0 test@example.com")
    for bad_cik in ("٠١٢٣", "²³", -1, 10**10, 10**5000, True):
        with pytest.raises(ValueError, match="cik"):
            fetch_sec_submissions(bad_cik)  # type: ignore[arg-type]


def test_r2_build_local_db_tool_registry_reuses_preloaded_corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Material #1: passing preloaded AuditCorpus avoids calling load_readonly_corpus again."""
    cal = list(xnys_sessions_between("2026-05-01", "2026-05-15"))
    db_path = tmp_path / "gen.sqlite3"
    with GenerationDB(db_path) as db, db.connect() as conn:
        conn.execute("INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, payload_json) VALUES ('ep1', 'g', 3, 'active', ?, '{}')", (cal[0],))
        for i, s in enumerate(cal[:5]):
            px = 100.0 + 5.0 * i
            conn.execute("INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted) VALUES (?, 'AAPL', ?, ?, ?, ?, ?, 'test', ?, 1)", (f"m-{s}", s, f"{px}", f"{px}", f"{px}", f"{px}", f"{s}T20:00:00Z"))

    preloaded = load_readonly_corpus([db_path])
    monkeypatch.setattr(pull_search_mod, "load_readonly_corpus", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not reload corpus")))
    reg = build_local_db_tool_registry(db_path, include_sec=False, corpus=preloaded)
    res = run_pull_search(
        [PullCallSpec("r1", "get_trailing_returns", {"ticker": "AAPL", "windows": [2]}, hop=1)],
        as_of_session=cal[4],
        now_utc="2026-06-01T00:00:00Z",
        registry=reg,
    )
    assert res.receipts[0].status == "ok" and res.outputs["r1"]["items"][0]["total_return"] == pytest.approx(120.0 / 110.0 - 1.0, abs=1e-6)


def test_r3_sec_causal_filter_top_level_env_multi_keys_and_seq_envelope() -> None:
    """R3 P1 #1: top-level env checks SEC keys, all SEC/datetime/date keys checked, _filter_seq checks envelope keys."""
    cutoff = datetime(2025, 1, 2, 21, 0, tzinfo=timezone.utc)

    # Top-level has_env_ts=True MUST still fail closed on future, invalid, or missing acceptanceDateTime.
    fut_top, nf, nu = filter_causal_payload(
        {"recorded_at": "2025-01-02T20:00:00Z", "acceptanceDateTime": "2025-01-03T15:00:00Z", "form": "8-K", "secret": "LEAKED"},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert (fut_top, nf, nu) == ({}, 1, 0)

    bad_top, nf2, nu2 = filter_causal_payload(
        {"recorded_at": "2025-01-02T20:00:00Z", "acceptanceDateTime": "not-a-date", "form": "8-K", "secret": "LEAKED"},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert (bad_top, nf2, nu2) == ({}, 0, 1)

    missing_sec_top, nf3, nu3 = filter_causal_payload(
        {"recorded_at": "2025-01-02T20:00:00Z", "form": "8-K", "secret": "LEAKED"},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert (missing_sec_top, nf3, nu3) == ({}, 0, 1)

    ok_top, nf4, nu4 = filter_causal_payload(
        {"recorded_at": "2025-01-02T20:00:00Z", "acceptanceDateTime": "2025-01-02T14:00:00Z", "form": "8-K"},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert ok_top["form"] == "8-K" and (nf4, nu4) == (0, 0)

    # Top-level list envelope with future acceptanceDateTime (without recorded_at) also fails closed.
    env_sec_fut, nf_env, nu_env = filter_causal_payload(
        {"acceptanceDateTime": "2025-01-03T15:00:00Z", "items": [{"acceptanceDateTime": "2025-01-02T14:00:00Z", "form": "8-K"}]},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert (env_sec_fut, nf_env, nu_env) == ({}, 1, 0)

    # Sequence items check BOTH acceptanceDateTime and acceptance_datetime.
    both_fut, f_b, u_b = filter_causal_payload(
        {"items": [{"acceptanceDateTime": "2025-01-02T14:00:00Z", "acceptance_datetime": "2099-01-01T00:00:00Z", "form": "8-K"}]},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert both_fut == {"items": []} and (f_b, u_b) == (1, 0)

    both_bad, f_bb, u_bb = filter_causal_payload(
        {"items": [{"acceptanceDateTime": "2025-01-02T14:00:00Z", "acceptance_datetime": "not-a-date", "form": "8-K"}]},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert both_bad == {"items": []} and (f_bb, u_bb) == (0, 1)

    # Sequence items also check all envelope/datetime keys and date fallback keys fail-closed.
    for ek in ("recorded_at", "observed_at", "published_at", "timestamp", "available_at", "captured_at"):
        out_f, ff, uu = filter_causal_payload(
            {"items": [{"acceptanceDateTime": "2025-01-02T14:00:00Z", ek: "2099-01-01T00:00:00Z", "form": "8-K"}]},
            tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
        )
        assert out_f == {"items": []} and (ff, uu) == (1, 0), ek
        out_u, ff2, uu2 = filter_causal_payload(
            {"items": [{"acceptanceDateTime": "2025-01-02T14:00:00Z", ek: "not-a-date", "form": "8-K"}]},
            tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
        )
        assert out_u == {"items": []} and (ff2, uu2) == (0, 1), ek

    date_fut, fd, ud = filter_causal_payload(
        {"items": [
            {"acceptanceDateTime": "2025-01-02T14:00:00Z", "date": "2099-01-01", "form": "8-K"},
            {"acceptanceDateTime": "2025-01-02T14:00:00Z", "session": "bad-date", "form": "8-K"},
            {"acceptanceDateTime": "2025-01-02T14:00:00Z", "date": "2024-12-31", "recorded_at": "2025-01-02T20:00:00Z", "form": "10-K"},
        ]},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2025-01-02", is_historical=True,
    )
    assert [x["form"] for x in date_fut["items"]] == ["10-K"] and (fd, ud) == (1, 1)


def test_r3_snapshot_envelope_checks_all_env_ts_keys() -> None:
    """R3 P2 #2: wrapped {payload, recorded_at} snapshots check ALL sibling _ENV_TS_KEYS via max() fail-closed."""
    ckey = compute_cache_key("get_company_profile", {"ticker": "AAPL"}, "2025-01-02")
    plan = [PullCallSpec("p1", "get_company_profile", {"ticker": "AAPL"}, hop=1)]
    inner = {"sector": "Tech", "available_at": "2025-01-02T12:00:00Z"}

    bad_snaps = [
        {"recorded_at": "2025-01-02T12:00:00Z", "observed_at": "2099-01-01T00:00:00Z", "payload": inner},
        {"recorded_at": "2025-01-02T12:00:00Z", "published_at": "2099-01-01T00:00:00Z", "payload": inner},
        {"recorded_at": "2025-01-02T12:00:00Z", "timestamp": "2099-01-01T00:00:00Z", "payload": inner},
        {"recorded_at": "2025-01-02T12:00:00Z", "observed_at": "not-a-date", "payload": inner},
        {"recorded_at": "2025-01-02T12:00:00Z", "observed_at": "2025-01-02T12:00:00", "payload": inner},  # naive
        {"recorded_at": None, "observed_at": "2025-01-02T12:00:00Z", "payload": inner},
    ]
    for snap in bad_snaps:
        res = run_pull_search(plan, as_of_session="2025-01-02", now_utc="2025-01-10T00:00:00Z", snapshots={ckey: snap})
        assert res.receipts[0].status == "non_pit_endpoint_blocked", snap

    ok_snap = {
        "recorded_at": "2025-01-02T12:00:00Z",
        "observed_at": "2025-01-02T18:30:00Z",
        "published_at": "2025-01-02T15:00:00Z",
        "payload": inner,
    }
    ok_res = run_pull_search(plan, as_of_session="2025-01-02", now_utc="2025-01-10T00:00:00Z", snapshots={ckey: ok_snap})
    assert ok_res.receipts[0].status == "ok"
    assert ok_res.receipts[0].recorded_at == "2025-01-02T18:30:00.000000Z"


def test_r3_truncated_live_sec_output_deepcopies_allowed_keys() -> None:
    """R3 P2 #3: truncated live SEC output never aliases raw input allowed metadata (e.g. tickers)."""
    raw_live_sec: dict[str, Any] = {
        "cik": "0000320193",
        "tickers": ["AAPL"],
        "items": [
            {"form": "8-K", "primaryDocDescription": "X" * 300, "acceptanceDateTime": "2026-06-15T14:00:00-04:00"}
        ],
    }
    filtered, nf, nu = filter_causal_payload(
        raw_live_sec, tool="get_sec_submissions",
        as_of_cutoff_utc=session_close_cutoff_utc("2026-06-15"),
        as_of_session="2026-06-15", is_historical=False,
    )
    assert (nf, nu) == (0, 0) and filtered["tickers"] == ["AAPL"]
    assert filtered["tickers"] is not raw_live_sec["tickers"]

    bundle = run_pull_search(
        [PullCallSpec("c1", "get_sec_submissions", {"cik": "320193"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-15T19:00:00Z",
        max_output_bytes=120,
        handlers={"get_sec_submissions": lambda _a, _c: raw_live_sec},
    )
    assert bundle.receipts[0].status == "ok" and bundle.receipts[0].truncated is True
    assert bundle.outputs["c1"]["tickers"] == ["AAPL"]
    assert bundle.outputs["c1"]["tickers"] is not raw_live_sec["tickers"]
    bundle.outputs["c1"]["tickers"].append("MUTATED")
    assert raw_live_sec["tickers"] == ["AAPL"]


def test_r3_trailing_returns_preserves_history_when_cutoff_multi_sessions_before_session(tmp_path: Path) -> None:
    """R3 P2 #4 + Material #1: latest_completed_session preserves valid returns when cutoff >1 session before as_of_session."""
    sessions = list(xnys_sessions_between("2024-12-23", "2025-01-06"))
    db_path = tmp_path / "year_end.sqlite3"
    with GenerationDB(db_path) as db, db.connect() as conn:
        conn.execute("INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, payload_json) VALUES ('ep1', 'g', 3, 'active', ?, '{}')", (sessions[0],))
        for i, s in enumerate(sessions):
            px = 100.0 + 10.0 * i
            conn.execute(
                "INSERT INTO marks (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted) VALUES (?, 'MSFT', ?, ?, ?, ?, ?, 'test', ?, 1)",
                (f"m-{s}", s, f"{px}", f"{px}", f"{px}", f"{px}", f"{s}T21:00:00Z"),
            )

    reg = build_local_db_tool_registry(db_path, include_sec=False)
    plan = [PullCallSpec("r1", "get_trailing_returns", {"ticker": "MSFT", "windows": [2]}, hop=1)]

    # Exact #83 repro: as_of_session=2025-01-06, as_of_cutoff=2024-12-31T21:00:00Z (>1 session earlier).
    res = run_pull_search(plan, as_of_session="2025-01-06", as_of_cutoff="2024-12-31T21:00:00Z", now_utc="2025-02-01T00:00:00Z", registry=reg)
    assert res.receipts[0].status == "ok" and res.receipts[0].dropped_future_items == 0
    items = res.outputs["r1"]["items"]
    assert len(items) == 1 and items[0]["end_session"] == "2024-12-31"
    idx_end = sessions.index("2024-12-31")
    expected_ret = round((100.0 + 10.0 * idx_end) / (100.0 + 10.0 * (idx_end - 2)) - 1.0, 6)
    assert items[0]["total_return"] == pytest.approx(expected_ret)

    # New Year's Day holiday cutoff also resolves back to 2024-12-31.
    hol = run_pull_search(plan, as_of_session="2025-01-06", as_of_cutoff="2025-01-01T15:00:00Z", now_utc="2025-02-01T00:00:00Z", registry=reg)
    assert hol.outputs["r1"]["items"][0]["end_session"] == "2024-12-31" and hol.receipts[0].dropped_future_items == 0

    # Far-past cutoff before calendar bounds returns empty cleanly; far-future cutoff clamps to as_of_session.
    ancient = run_pull_search(plan, as_of_session="2025-01-06", as_of_cutoff="1900-01-01T00:00:00Z", now_utc="2025-02-01T00:00:00Z", registry=reg)
    assert ancient.receipts[0].status == "ok" and ancient.outputs["r1"]["items"] == []
    future_cut = run_pull_search(plan, as_of_session="2025-01-06", as_of_cutoff="2099-01-01T00:00:00Z", now_utc="2025-02-01T00:00:00Z", registry=reg)
    assert future_cut.outputs["r1"]["items"][0]["end_session"] == "2025-01-06"


def test_r3_deeply_nested_args_and_cached_payloads_avoid_recursion_error(tmp_path: Path) -> None:
    """R3 P2 #5: 1,200-deep nested lists/dicts in call.args, handler outputs, and cache files never raise RecursionError."""
    deep: Any = "leaf"
    for _ in range(1200):
        deep = [deep]
    cyclic: list[Any] = []
    cyclic.append(cyclic)

    with pytest.raises(ValueError, match="nesting depth"):
        resolve_prev_args({"x": deep}, current_call_id="c1", current_hop=1, known_hops={"c1": 1}, completed_outputs={}, cyclic_ids=set())
    with pytest.raises(ValueError, match="nesting depth"):
        compute_cache_key("get_prior_journal", {"x": deep}, "2026-06-15")
    with pytest.raises(ValueError, match="nesting depth"):
        truncate_payload_to_bytes(deep)

    bundle = run_pull_search(
        [
            PullCallSpec("c_deep", "get_prior_journal", {"x": deep}, hop=1),
            PullCallSpec("c_cyc", "get_prior_journal", {"x": cyclic}, hop=1),
            PullCallSpec("c_ok", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
            PullCallSpec("c_over", "get_prior_journal", {"x": deep}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_calls=3,
        handlers={"get_prior_journal": lambda _a, _c: {"items": [{"ok": True, "available_at": "2026-06-15T12:00:00Z"}]}},
    )
    assert [r.status for r in bundle.receipts] == ["invalid_payload", "invalid_payload", "ok", "call_limit_exceeded"]
    assert bundle.executed_calls == 1
    assert isinstance(bundle.to_dict()["receipts"], list)

    # Handler returning 1,200-deep payload with cache_dir enabled yields structured invalid_payload receipt.
    cache_dir = tmp_path / "deep_cache"
    b_cache_write = run_pull_search(
        [PullCallSpec("c1", "get_company_news", {"ticker": "AAPL"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        cache_dir=cache_dir,
        handlers={"get_company_news": lambda _a, _c: {"recorded_at": "2026-06-15T12:00:00Z", "data": deep}},
    )
    assert b_cache_write.receipts[0].status == "invalid_payload"

    # Pre-existing 1,200-deep cache JSON file degrades cleanly to a cache miss.
    ckey = compute_cache_key("get_company_news", {"ticker": "MSFT"}, "2026-06-15")
    cache_dir.mkdir(parents=True, exist_ok=True)
    deep_json = "[" * 1200 + "1" + "]" * 1200
    (cache_dir / f"{ckey}.json").write_text(
        f'{{"cache_key":"{ckey}","tool":"get_company_news","as_of_session":"2026-06-15","as_of_cutoff":"2026-06-15T20:00:00.000000Z","recorded_at":"2026-06-15T12:00:00Z","payload":{deep_json}}}',
        encoding="utf-8",
    )
    b_cache_read = run_pull_search(
        [PullCallSpec("c1", "get_company_news", {"ticker": "MSFT"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        cache_dir=cache_dir,
        handlers={"get_company_news": lambda _a, _c: {"items": [{"ok": True, "available_at": "2026-06-15T12:00:00Z"}]}},
    )
    assert b_cache_read.receipts[0].status == "ok" and b_cache_read.receipts[0].cache_hit is False


def test_r4_prior_journal_immutable_0555_zero_sidecars_and_live_wal_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 P1 #1: _prior_journal resolves symlinks and passes immutable=True (0555 dir, 0 sidecars, live WAL)."""
    deny_live_sockets(monkeypatch)
    cal = list(xnys_sessions_between("2026-05-01", "2026-05-20"))
    ro_dir = tmp_path / "wal_dir"
    ro_dir.mkdir()
    db_path = ro_dir / "generation.sqlite3"
    with GenerationDB(db_path) as db, db.connect() as conn:
        conn.execute(
            "INSERT INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, payload_json) "
            "VALUES ('ep1', 'g', 3, 'active', ?, '{}')",
            (cal[0],),
        )
        conn.execute(
            "INSERT INTO signals (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction, "
            "event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash) "
            "VALUES ('sig_prior', 'ep1', 'p', 'ev-1', 'earnings_call', 'AAPL', 'long', ?, ?, ?, '100', ?, 'eh')",
            (f"{cal[1]}T15:00:00Z", f"{cal[1]}T15:05:00Z", cal[1], f"{cal[1]}T20:00:00Z"),
        )
        conn.execute(
            "INSERT INTO signal_candidate_contexts (signal_id, payload_json, payload_hash, captured_at) "
            "VALUES ('sig_prior', ?, 'ph', ?)",
            (json.dumps({"signal": {"ticker": "AAPL", "score": 0.8, "metadata": {"thesis": "clean"}}}), f"{cal[1]}T20:00:00Z"),
        )

    assert sorted(p.name for p in ro_dir.iterdir()) == ["generation.sqlite3"]
    plan = [PullCallSpec("j1", "get_prior_journal", {"ticker": "AAPL"}, hop=1)]

    # (a) Writable directory: cleanly-closed WAL DB produces ZERO stray -wal/-shm sidecars.
    reg_rw = build_local_db_tool_registry(db_path, include_sec=False)
    res_rw = run_pull_search(plan, as_of_session=cal[3], now_utc="2026-06-01T00:00:00Z", registry=reg_rw)
    assert res_rw.receipts[0].status == "ok"
    assert [x["signal_id"] for x in res_rw.outputs["j1"]["items"]] == ["sig_prior"]
    assert sorted(p.name for p in ro_dir.iterdir()) == ["generation.sqlite3"]

    # (b) 0555 directory + 0444 file: direct path AND symlink both succeed without OperationalError.
    link_ro = tmp_path / "ro_link.sqlite3"
    link_ro.symlink_to(db_path)
    os.chmod(db_path, 0o444)
    os.chmod(ro_dir, 0o555)
    try:
        for target in (db_path, link_ro):
            reg_ro = build_local_db_tool_registry(target, include_sec=False)
            res_ro = run_pull_search(plan, as_of_session=cal[3], now_utc="2026-06-01T00:00:00Z", registry=reg_ro)
            assert res_ro.receipts[0].status == "ok"
            assert [x["signal_id"] for x in res_ro.outputs["j1"]["items"]] == ["sig_prior"]
    finally:
        os.chmod(ro_dir, 0o755)
        os.chmod(db_path, 0o644)

    # (c) Live uncheckpointed WAL: both direct path AND symlink resolve real sidecars and observe new committed row.
    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO signals (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction, "
            "event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash) "
            "VALUES ('sig_wal_live', 'ep1', 'p', 'ev-2', 'earnings_call', 'AAPL', 'long', ?, ?, ?, '105', ?, 'eh2')",
            (f"{cal[2]}T15:00:00Z", f"{cal[2]}T15:05:00Z", cal[2], f"{cal[2]}T20:00:00Z"),
        )
        writer.execute(
            "INSERT INTO signal_candidate_contexts (signal_id, payload_json, payload_hash, captured_at) "
            "VALUES ('sig_wal_live', ?, 'ph2', ?)",
            (json.dumps({"signal": {"ticker": "AAPL", "score": 0.9, "metadata": {"thesis": "live wal"}}}), f"{cal[2]}T20:00:00Z"),
        )
        writer.commit()
        wal_file = Path(f"{db_path}-wal")
        assert wal_file.exists() and wal_file.stat().st_size > 0

        for target in (db_path, link_ro):
            reg_live = build_local_db_tool_registry(target, include_sec=False)
            res_live = run_pull_search(plan, as_of_session=cal[3], now_utc="2026-06-01T00:00:00Z", registry=reg_live)
            assert res_live.receipts[0].status == "ok"
            assert [x["signal_id"] for x in res_live.outputs["j1"]["items"]] == ["sig_wal_live", "sig_prior"]
    finally:
        writer.close()


def test_r4_sec_allowed_metadata_validates_primitive_types_fail_closed() -> None:
    """R4 P2 #5: filter_causal_payload rejects unexpected types/nested containers under allowed SEC metadata keys."""
    cutoff = session_close_cutoff_utc("2026-06-15")

    # Exact #97 Bug #5 repro (historical mode).
    out_fut, nf, nu = filter_causal_payload(
        {"cik": {"available_at": "2099-01-01T00:00:00Z", "leak": "future"}, "items": []},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert out_fut == {"items": []} and (nf, nu) == (1, 0)

    # Undated nested dicts/lists under safe SEC metadata keys are dropped fail-closed.
    out_und, nf2, nu2 = filter_causal_payload(
        {
            "cik": {"leak": "undated"},
            "has_archived_filings": [{"leak": "undated"}],
            "archived_file_count": {"nested": 2},
            "items": [],
        },
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert out_und == {"items": []} and (nf2, nu2) == (0, 3)

    # Wrong scalar types (int for cik, int for bool, bool for int) are rejected.
    out_scalar, nf3, nu3 = filter_causal_payload(
        {"cik": 320193, "has_archived_filings": 1, "archived_file_count": True, "items": []},
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
    )
    assert out_scalar == {"items": []} and (nf3, nu3) == (0, 3)

    # Live mode retains exact expected primitive types and deep-copies tickers list.
    live_tickers = ["AAPL", "AAPLW"]
    out_ok, nf4, nu4 = filter_causal_payload(
        {
            "cik": "0000320193", "has_archived_filings": False, "archived_file_count": 0,
            "name": "Apple Inc.", "sic": "3571", "sicDescription": "Electronic Computers",
            "tickers": live_tickers, "items": [],
        },
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=False,
    )
    assert (nf4, nu4) == (0, 0)
    assert out_ok["cik"] == "0000320193" and out_ok["has_archived_filings"] is False and out_ok["archived_file_count"] == 0
    assert out_ok["name"] == "Apple Inc." and out_ok["sic"] == "3571" and out_ok["sicDescription"] == "Electronic Computers"
    assert out_ok["tickers"] == ["AAPL", "AAPLW"] and out_ok["tickers"] is not live_tickers

    # Live mode drops unexpected containers under _SEC_LIVE_META_KEYS (including non-str tickers).
    out_live_bad, nf5, nu5 = filter_causal_payload(
        {
            "name": {"available_at": "2099-01-01T00:00:00Z", "leak": "future"},
            "sic": ["3571"],
            "sicDescription": {"leak": "undated"},
            "tickers": ["AAPL", {"available_at": "2099-01-01T00:00:00Z", "leak": "future"}],
            "items": [],
        },
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=False,
    )
    assert out_live_bad == {"items": []} and (nf5, nu5) == (2, 2)

    # Raw SEC filings.recent envelope must not stringify nested dicts inside tickers.
    out_raw_sec, nf6, nu6 = filter_causal_payload(
        {
            "cik": "0000320193",
            "tickers": ["AAPL", {"available_at": "2099-01-01T00:00:00Z", "leak": "future"}],
            "filings": {"recent": {"accessionNumber": []}, "files": []},
        },
        tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=False,
    )
    assert "tickers" not in out_raw_sec and "leak" not in json.dumps(out_raw_sec)
    assert (nf6, nu6) == (1, 0)

    # Deeply nested (1,200) and cyclic containers under cik do not raise RecursionError.
    deep: Any = "x"
    for _ in range(1200):
        deep = {"k": deep}
    cyc: dict[str, Any] = {}
    cyc["self"] = cyc
    for bad in (deep, cyc):
        cleaned, nf_d, nu_d = filter_causal_payload(
            {"cik": bad, "items": []},
            tool="get_sec_submissions", as_of_cutoff_utc=cutoff, as_of_session="2026-06-15", is_historical=True,
        )
        assert cleaned == {"items": []} and (nf_d, nu_d) == (0, 1)


def test_r4_find_cyclic_call_ids_iterative_handles_1200_call_chain_and_cycle() -> None:
    """R4 P2 #9: iterative 3-color DFS avoids RecursionError on 1,200-call chains and cycles."""
    n = 1200
    forward_chain = [
        PullCallSpec(f"c{i}", "get_prior_journal", {"x": f"prev:c{i + 1}.items.0.v"} if i + 1 < n else {"ticker": "AAPL"}, hop=1)
        for i in range(n)
    ]
    assert pull_search_mod._find_cyclic_call_ids(forward_chain) == set()
    bundle = run_pull_search(
        forward_chain,
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_calls=6,
        handlers={"get_prior_journal": lambda _a, _c: {"items": [{"v": 1, "available_at": "2026-06-15T12:00:00Z"}]}},
    )
    assert len(bundle.receipts) == n
    assert [r.status for r in bundle.receipts[:6]] == ["invalid_ref"] * 6
    assert all(r.status == "call_limit_exceeded" for r in bundle.receipts[6:])

    # Reverse chain (c1199 -> c1198 -> ... -> c0).
    rev_chain = [
        PullCallSpec(f"c{i}", "get_prior_journal", {"ticker": "AAPL"} if i == 0 else {"x": f"prev:c{i - 1}.items.0.v"}, hop=1)
        for i in range(n)
    ]
    assert pull_search_mod._find_cyclic_call_ids(rev_chain) == set()

    # Full 1,200-node cycle detects every node without RecursionError.
    big_cycle = [
        PullCallSpec(f"c{i}", "get_prior_journal", {"x": f"prev:c{(i + 1) % n}.items.0.v"}, hop=1)
        for i in range(n)
    ]
    found = pull_search_mod._find_cyclic_call_ids(big_cycle)
    assert found == {f"c{i}" for i in range(n)}
    cyc_bundle = run_pull_search(
        big_cycle,
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_calls=6,
        handlers={"get_prior_journal": lambda _a, _c: {"items": []}},
    )
    assert [r.status for r in cyc_bundle.receipts[:6]] == ["invalid_ref"] * 6
    assert all("cyclic" in (r.error or "") for r in cyc_bundle.receipts[:6])

    # Mixed graph preserves exact cycle membership (self-loop + 2-cycle; excludes entry node and acyclic pair).
    mixed = [
        PullCallSpec("s1", "get_prior_journal", {"x": "prev:s1.items.0"}, hop=1),
        PullCallSpec("entry", "get_prior_journal", {"x": "prev:a.items.0"}, hop=1),
        PullCallSpec("a", "get_prior_journal", {"x": "prev:b.items.0"}, hop=1),
        PullCallSpec("b", "get_prior_journal", {"x": "prev:a.items.0"}, hop=2),
        PullCallSpec("ok1", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
        PullCallSpec("ok2", "get_prior_journal", {"x": "prev:ok1.items.0"}, hop=2),
    ]
    assert pull_search_mod._find_cyclic_call_ids(mixed) == {"s1", "a", "b"}


def test_r5_tarjan_scc_detects_chorded_and_overlapping_cycles() -> None:
    """R5 P2 #4: iterative Tarjan SCC marks every vertex in chorded/overlapping cycles."""
    assert_worktree_import(pull_search_mod)
    chorded = [
        PullCallSpec("a", "get_prior_journal", {"x": "prev:b.items.0", "y": "prev:c.items.0"}, hop=1),
        PullCallSpec("b", "get_prior_journal", {"x": "prev:a.items.0"}, hop=1),
        PullCallSpec("c", "get_prior_journal", {"x": "prev:b.items.0"}, hop=2),
    ]
    assert pull_search_mod._find_cyclic_call_ids(chorded) == {"a", "b", "c"}
    assert pull_search_mod._find_cyclic_call_ids(list(reversed(chorded))) == {"a", "b", "c"}

    bundle = run_pull_search(
        chorded,
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": lambda _a, _c: {"items": []}},
    )
    by_id = {r.call_id: r for r in bundle.receipts}
    for cid in ("a", "b", "c"):
        assert by_id[cid].status == "invalid_ref"
        assert f"cyclic reference involving {cid!r}" in (by_id[cid].error or "")

    # Direct resolve_prev_args rejects 'c' as cyclic even when 'b' is pre-populated.
    with pytest.raises(pull_search_mod.InvalidRefError, match="cyclic reference involving 'c'"):
        pull_search_mod.resolve_prev_args(
            {"x": "prev:b.items.0"},
            current_call_id="c",
            current_hop=2,
            known_hops={"a": 1, "b": 1, "c": 2},
            completed_outputs={"b": {"items": [1]}},
            cyclic_ids=pull_search_mod._find_cyclic_call_ids(chorded),
        )

    # One-way bridge between two 2-cycles excludes bridge; closing return edge joins all 5 into one SCC.
    bridged = [
        PullCallSpec("x1", "get_prior_journal", {"x": "prev:x2.items.0"}, hop=1),
        PullCallSpec("x2", "get_prior_journal", {"x": "prev:x1.items.0", "y": "prev:mid.items.0"}, hop=1),
        PullCallSpec("mid", "get_prior_journal", {"x": "prev:y1.items.0"}, hop=1),
        PullCallSpec("y1", "get_prior_journal", {"x": "prev:y2.items.0"}, hop=1),
        PullCallSpec("y2", "get_prior_journal", {"x": "prev:y1.items.0"}, hop=1),
    ]
    assert pull_search_mod._find_cyclic_call_ids(bridged) == {"x1", "x2", "y1", "y2"}
    closed_bridge = [
        *bridged[:-1],
        PullCallSpec("y2", "get_prior_journal", {"x": "prev:y1.items.0", "y": "prev:x1.items.0"}, hop=1),
    ]
    assert pull_search_mod._find_cyclic_call_ids(closed_bridge) == {"x1", "x2", "mid", "y1", "y2"}

    # Multi-chord SCC excludes entry and exit nodes.
    multi = [
        PullCallSpec("entry", "get_prior_journal", {"x": "prev:a.items.0"}, hop=1),
        PullCallSpec("a", "get_prior_journal", {"x": "prev:b.items.0", "y": "prev:d.items.0"}, hop=1),
        PullCallSpec("b", "get_prior_journal", {"x": "prev:c.items.0", "y": "prev:e.items.0"}, hop=1),
        PullCallSpec("c", "get_prior_journal", {"x": "prev:a.items.0", "y": "prev:exit.items.0"}, hop=1),
        PullCallSpec("d", "get_prior_journal", {"x": "prev:c.items.0"}, hop=1),
        PullCallSpec("e", "get_prior_journal", {"x": "prev:a.items.0"}, hop=1),
        PullCallSpec("exit", "get_prior_journal", {"ticker": "AAPL"}, hop=1),
    ]
    assert pull_search_mod._find_cyclic_call_ids(multi) == {"a", "b", "c", "d", "e"}

    # 1,200-node acyclic chain leading into chorded tail cycle (no RecursionError).
    deep_tail = [
        PullCallSpec(f"n{i}", "get_prior_journal", {"x": f"prev:n{i + 1}.items.0" if i < 1199 else "prev:a.items.0"}, hop=1)
        for i in range(1200)
    ] + chorded
    assert pull_search_mod._find_cyclic_call_ids(deep_tail) == {"a", "b", "c"}
