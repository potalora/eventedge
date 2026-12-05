"""Behavioral tests for bounded two-hop Tier B pull search."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any

import httpx
import pytest

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.experiments.pull_search import (
    EASTERN_TZ,
    MAX_CALL_OUTPUT_BYTES,
    PullCallSpec,
    SEC_USER_AGENT_ENV,
    build_default_tool_registry,
    build_pull_signal_metadata,
    compute_cache_key,
    fetch_sec_submissions,
    normalize_utc,
    run_pull_search,
    session_close_cutoff_utc,
)
from tradingagents.strategies.orchestration.daily_pipeline import _project_signal_for_view
from tradingagents.strategies.runtime_deadline import model_budget

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_worktree_import_resolution() -> None:
    import tradingagents

    assert REPO_ROOT in Path(tradingagents.__file__).resolve().parents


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
                {
                    "cik": "prev:c1.items.0.cik",
                    "nested": {"echo": ["prev:c1.items.0.injected"]},
                },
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
    # Single-pass resolution: external string starting with "prev:" is NOT re-resolved.
    assert seen_args["c2"]["nested"]["echo"] == ["prev:c1.items.0.cik"]
    assert len(bundle.outputs["c2"]["items"]) == 1
    bdict = bundle.to_dict()
    assert isinstance(bdict["receipts"], list) and len(bdict["receipts"]) == 2
    assert bundle.receipts[0].to_dict()["call_id"] == "c1"


@pytest.mark.parametrize(
    "bad_ref",
    [
        "prev:",
        "prev:c1.",
        "prev:c1..items",
        "prev:unknown.items.0",
        "prev:c1._secret",
        "prev:c1.__class__.__mro__",
        "prev:_hidden.x",
        "prev:c1.items.99",
        "prev:c1.items.-1",
        "prev:c1.items.not_an_int",
        "prev:c1.items.0.cik.deep",
        "prev:c1.missing_key",
    ],
)
def test_invalid_prev_refs_rejected_without_handler_invocation(bad_ref: str) -> None:
    hop2_called = False

    def _journal(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {
            "_secret": "nope",
            "items": [{"cik": "0000320193", "available_at": "2026-06-15T18:00:00Z"}],
        }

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
    assert bundle.receipts[0].status == "ok"
    assert bundle.receipts[1].status == "invalid_ref"
    assert "c2" not in bundle.outputs


def test_forward_self_and_mutual_cyclic_refs_rejected() -> None:
    calls_made: list[str] = []

    def _ok(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        calls_made.append(str(args))
        return {"items": [{"val": "x", "available_at": "2026-06-15T12:00:00Z"}]}

    # Forward reference (c1 -> c2 where c2 executes after c1)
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

    # Self and mutual 2-cycle: zero handlers execute for any cyclic call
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


def test_bounds_max_calls_max_hops_allowlist_and_deadline() -> None:
    with pytest.raises(ValueError):
        run_pull_search([], as_of_session="2026-06-15", max_calls=2)
    with pytest.raises(ValueError):
        run_pull_search([], as_of_session="2026-06-15", max_calls=7)
    with pytest.raises(ValueError):
        run_pull_search([], as_of_session="2026-06-15", max_calls=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_pull_search([], as_of_session="2026-06-15", max_hops=3)
    with pytest.raises(ValueError):
        run_pull_search(
            [
                PullCallSpec("dup", "get_prior_journal", {}, hop=1),
                PullCallSpec("dup", "get_prior_journal", {}, hop=1),
            ],
            as_of_session="2026-06-15",
        )

    invocations = 0

    def _handler(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        nonlocal invocations
        invocations += 1
        return {"items": [{"ok": True, "available_at": "2026-06-15T15:00:00Z"}]}

    plan = [PullCallSpec(f"c{i}", "get_prior_journal", {"i": i}, hop=1) for i in range(5)]
    bundle = run_pull_search(
        plan,
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        max_calls=3,
        handlers={"get_prior_journal": _handler},
    )
    assert invocations == 3
    assert [r.status for r in bundle.receipts] == [
        "ok",
        "ok",
        "ok",
        "call_limit_exceeded",
        "call_limit_exceeded",
    ]

    hop_and_tool = run_pull_search(
        [
            PullCallSpec("h3", "get_prior_journal", {}, hop=3),
            PullCallSpec("bad", "exec_shell", {}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={"get_prior_journal": _handler},
    )
    assert [r.status for r in hop_and_tool.receipts] == ["hop_limit_exceeded", "tool_not_allowed"]

    # Expired model_budget stops execution deterministically via model_timeout().
    invocations = 0
    with model_budget(time.monotonic() - 1.0):
        expired = run_pull_search(
            [PullCallSpec("c0", "get_prior_journal", {}, hop=1)],
            as_of_session="2026-06-15",
            now_utc="2026-06-16T00:00:00Z",
            handlers={"get_prior_journal": _handler},
        )
    assert invocations == 0
    assert expired.receipts[0].status == "deadline_exceeded"


def test_eight_kib_utf8_output_cap_and_nonfinite_rejection() -> None:
    def _big_list(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {
            "items": [
                {"id": i, "text": "x" * 200, "available_at": "2026-06-15T12:00:00Z"}
                for i in range(80)
            ]
        }

    def _big_unicode(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {
            "note": "🚀é" * 5000,
            "observed_at": "2026-06-15T12:00:00Z",
        }

    def _nan_payload(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {"val": float("nan"), "observed_at": "2026-06-15T12:00:00Z"}

    bundle = run_pull_search(
        [
            PullCallSpec("list_cap", "get_company_news", {"t": "AAPL"}, hop=1),
            PullCallSpec("uni_cap", "get_trailing_returns", {"t": "AAPL"}, hop=1),
            PullCallSpec("bad_nan", "get_short_interest", {"t": "AAPL"}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={
            "get_company_news": _big_list,
            "get_trailing_returns": _big_unicode,
            "get_short_interest": _nan_payload,
        },
    )

    r_list, r_uni, r_nan = bundle.receipts
    assert r_list.status == "ok" and r_list.truncated is True
    assert r_list.raw_bytes > MAX_CALL_OUTPUT_BYTES
    assert r_list.output_bytes <= MAX_CALL_OUTPUT_BYTES
    assert len(json.dumps(bundle.outputs["list_cap"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) <= MAX_CALL_OUTPUT_BYTES
    assert len(bundle.outputs["list_cap"]["items"]) > 0

    assert r_uni.status == "ok" and r_uni.truncated is True
    assert r_uni.output_bytes <= MAX_CALL_OUTPUT_BYTES
    encoded_uni = json.dumps(bundle.outputs["uni_cap"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert len(encoded_uni) <= MAX_CALL_OUTPUT_BYTES
    encoded_uni.decode("utf-8")

    assert r_nan.status == "invalid_payload"


def test_file_cache_hit_miss_bundle_sha_and_poison_guard(tmp_path: Path) -> None:
    cache_dir = tmp_path / "pull_cache"
    calls = 0

    def _news(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "items": [
                {"headline": f"item-{args['ticker']}", "available_at": "2026-06-15T16:00:00Z"}
            ]
        }

    plan = [PullCallSpec("n1", "get_company_news", {"ticker": "MSFT"}, hop=1)]
    first = run_pull_search(
        plan,
        as_of_session="2026-06-15",
        now_utc="2026-06-16T10:00:00Z",
        cache_dir=cache_dir,
        handlers={"get_company_news": _news},
    )
    second = run_pull_search(
        plan,
        as_of_session="2026-06-15",
        now_utc="2026-06-19T23:00:00Z",
        cache_dir=cache_dir,
        handlers={"get_company_news": _news},
    )
    assert calls == 1
    assert first.cache_misses == 1 and first.cache_hits == 0
    assert second.cache_misses == 0 and second.cache_hits == 1
    assert second.receipts[0].cache_hit is True
    assert first.bundle_sha256 == second.bundle_sha256

    # Poisoned non-PIT cache entry recorded AFTER historical as_of_cutoff must be blocked.
    ckey = compute_cache_key("get_company_profile", {"ticker": "MSFT"}, "2026-06-15")
    (cache_dir / f"{ckey}.json").write_text(
        json.dumps(
            {
                "cache_key": ckey,
                "tool": "get_company_profile",
                "as_of_session": "2026-06-15",
                "as_of_cutoff": "2026-06-15T20:00:00Z",
                "recorded_at": "2026-06-18T12:00:00Z",
                "payload": {"sector": "Tech", "observed_at": "2026-06-15T12:00:00Z"},
            }
        ),
        encoding="utf-8",
    )
    blocked = run_pull_search(
        [PullCallSpec("p1", "get_company_profile", {"ticker": "MSFT"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        cache_dir=cache_dir,
    )
    assert blocked.receipts[0].status == "non_pit_endpoint_blocked"

    # Symlink cache dir refused.
    link = tmp_path / "cache_link"
    link.symlink_to(cache_dir)
    with pytest.raises(ValueError, match="symlink"):
        run_pull_search(plan, as_of_session="2026-06-15", cache_dir=link)


def test_historical_non_pit_endpoints_blocked_unless_prec_cutoff_snapshot() -> None:
    live_calls = 0

    def _live_profile(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        nonlocal live_calls
        live_calls += 1
        return {"ticker": "AAPL", "sector": "Tech", "observed_at": "2026-06-15T12:00:00Z"}

    def _live_pm(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        nonlocal live_calls
        live_calls += 1
        return {"items": [{"market_id": "M1", "yes_mid": 0.6, "observed_at": "2026-06-15T12:00:00Z"}]}

    plan = [
        PullCallSpec("prof", "get_company_profile", {"ticker": "AAPL"}, hop=1),
        PullCallSpec("pm", "get_prediction_market", {"ticker": "AAPL"}, hop=1),
    ]
    blocked = run_pull_search(
        plan,
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        handlers={"get_company_profile": _live_profile, "get_prediction_market": _live_pm},
    )
    assert live_calls == 0
    assert [r.status for r in blocked.receipts] == [
        "non_pit_endpoint_blocked",
        "non_pit_endpoint_blocked",
    ]

    # Timestamped snapshot <= cutoff is allowed; post-cutoff snapshot is blocked.
    ck_prof = compute_cache_key("get_company_profile", {"ticker": "AAPL"}, "2026-06-15")
    ck_pm = compute_cache_key("get_prediction_market", {"ticker": "AAPL"}, "2026-06-15")
    snaps = {
        ck_prof: {
            "recorded_at": "2026-06-15T19:00:00Z",
            "payload": {"ticker": "AAPL", "sector": "Tech", "observed_at": "2026-06-15T19:00:00Z"},
        },
        ck_pm: {
            "recorded_at": "2026-06-15T20:05:00Z",  # after 16:00 EDT (20:00Z)
            "payload": {"items": [{"market_id": "M1", "observed_at": "2026-06-15T19:00:00Z"}]},
        },
    }
    mixed = run_pull_search(
        plan,
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        snapshots=snaps,
        handlers={"get_company_profile": _live_profile, "get_prediction_market": _live_pm},
    )
    assert live_calls == 0
    assert [r.status for r in mixed.receipts] == ["ok", "non_pit_endpoint_blocked"]
    assert mixed.outputs["prof"]["sector"] == "Tech"

    # Snapshot-backed registry handler works when timestamp <= cutoff.
    reg = build_default_tool_registry(
        {"get_company_profile": _live_profile},
        snapshot_backed_tools=("get_company_profile",),
    )
    ok_snap = run_pull_search(
        [plan[0]],
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        registry=reg,
    )
    assert ok_snap.receipts[0].status == "ok" and live_calls == 1

    # Live call (as_of_cutoff >= now_utc) executes normally.
    live_run = run_pull_search(
        [plan[0]],
        as_of_session="2026-06-15",
        now_utc="2026-06-15T19:30:00Z",
        handlers={"get_company_profile": _live_profile},
    )
    assert live_run.receipts[0].status == "ok" and live_calls == 2


def test_causal_filter_drops_future_and_undated_fail_closed_and_sec_1600_et() -> None:
    def _news(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {
            "items": [
                {"id": "ok_utc", "available_at": "2026-06-15T19:59:59Z"},
                {"id": "ok_offset", "observed_at": "2026-06-15T22:00:00+02:00"},  # == 20:00:00Z
                {"id": "ok_date", "date": "2026-06-15"},
                {"id": "future_ts", "available_at": "2026-06-15T20:00:01Z"},
                {"id": "future_date", "date": "2026-06-16"},
                {"id": "undated_missing"},
                {"id": "undated_blank", "available_at": "   "},
                {"id": "undated_naive", "available_at": "2026-06-15T12:00:00", "date": "2026-06-15"},
                "raw-scalar-undated",
            ]
        }

    # Raw columnar data.sec.gov/submissions JSON during EDT (16:00 EDT == 20:00Z)
    def _sec_edt(_args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
        return {
            "cik": "0000320193",
            "name": "Apple Inc.",
            "filings": {
                "recent": {
                    "accessionNumber": ["A1", "A2", "A3", "A4"],
                    "form": ["8-K", "8-K", "10-Q", "8-K"],
                    "filingDate": ["2026-06-15", "2026-06-15", "2026-06-15", "2026-06-15"],
                    "acceptanceDateTime": [
                        "2026-06-15T15:59:59-04:00",  # valid (19:59:59Z <= 20:00:00Z)
                        "2026-06-15T16:05:00-04:00",  # post-close leakage -> future!
                        "",  # missing acceptanceDateTime -> undated!
                        "2026-06-15T14:00:00",  # naive -> undated!
                    ],
                }
            },
        }

    bundle = run_pull_search(
        [
            PullCallSpec("n", "get_company_news", {"ticker": "AAPL"}, hop=1),
            PullCallSpec("s", "get_sec_submissions", {"cik": "320193"}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-06-20T00:00:00Z",
        handlers={"get_company_news": _news, "get_sec_submissions": _sec_edt},
    )

    assert [x["id"] for x in bundle.outputs["n"]["items"]] == ["ok_utc", "ok_offset", "ok_date"]
    assert bundle.receipts[0].dropped_future_items == 2
    assert bundle.receipts[0].dropped_undated_items == 4

    assert [x["accessionNumber"] for x in bundle.outputs["s"]["items"]] == ["A1"]
    assert bundle.receipts[1].dropped_future_items == 1
    assert bundle.receipts[1].dropped_undated_items == 2
    assert bundle.dropped_future_items == 3
    assert bundle.dropped_undated_items == 6

    # Winter EST (UTC-5): 2026-01-15 close is 21:00:00Z (not 20:00:00Z).
    assert session_close_cutoff_utc("2026-01-15") == datetime(2026, 1, 15, 21, 0, tzinfo=timezone.utc)
    winter = run_pull_search(
        [PullCallSpec("sw", "get_sec_submissions", {"cik": "320193"}, hop=1)],
        as_of_session="2026-01-15",
        now_utc="2026-01-20T00:00:00Z",
        handlers={
            "get_sec_submissions": lambda _a, _c: {
                "items": [
                    {"accessionNumber": "PRE", "filingDate": "2026-01-15", "acceptanceDateTime": "2026-01-15T20:30:00Z"},
                    {"accessionNumber": "POST", "filingDate": "2026-01-15", "acceptanceDateTime": "2026-01-15T21:01:00Z"},
                ]
            }
        },
    )
    assert [x["accessionNumber"] for x in winter.outputs["sw"]["items"]] == ["PRE"]
    assert winter.receipts[0].dropped_future_items == 1

    # Naive datetimes rejected everywhere.
    with pytest.raises(ValueError, match="timezone-aware"):
        normalize_utc(datetime(2026, 6, 15, 16, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        run_pull_search([], as_of_session="2026-06-15", as_of_cutoff="2026-06-15T16:00:00")
    with pytest.raises(ValueError, match="timezone-aware"):
        run_pull_search([], as_of_session="2026-06-15", now_utc=datetime(2026, 6, 15, 16, 0))
    assert session_close_cutoff_utc("2026-06-15").astimezone(EASTERN_TZ).hour == 16

    # Multi-list envelope must filter ALL present list keys (and clear all on bad envelope timestamp).
    multi = run_pull_search(
        [
            PullCallSpec("ml_ok", "get_company_news", {"q": "multi"}, hop=1),
            PullCallSpec("ml_env", "get_company_news", {"q": "bad_env"}, hop=1),
        ],
        as_of_session="2026-06-15",
        now_utc="2026-07-25T00:00:00Z",
        handlers={
            "get_company_news": lambda args, _c: (
                {
                    "items": [{"id": "ok1", "available_at": "2026-06-15T18:00:00Z"}],
                    "articles": [
                        {"id": "ok2", "available_at": "2026-06-15T17:00:00Z"},
                        {"id": "leak", "available_at": "2026-07-20T18:00:00Z"},
                        {"id": "nodate"},
                    ],
                }
                if args["q"] == "multi"
                else {
                    "recorded_at": "2026-07-20T18:00:00Z",
                    "items": [{"id": "a", "available_at": "2026-06-15T18:00:00Z"}],
                    "articles": [{"id": "b", "available_at": "2026-06-15T18:00:00Z"}],
                }
            )
        },
    )
    assert [x["id"] for x in multi.outputs["ml_ok"]["items"]] == ["ok1"]
    assert [x["id"] for x in multi.outputs["ml_ok"]["articles"]] == ["ok2"]
    assert multi.receipts[0].dropped_future_items == 1
    assert multi.receipts[0].dropped_undated_items == 1
    assert multi.outputs["ml_env"]["items"] == []
    assert multi.outputs["ml_env"]["articles"] == []
    assert multi.receipts[1].dropped_future_items == 2


def test_sec_user_agent_fail_closed_and_mock_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SEC_USER_AGENT_ENV, raising=False)
    with pytest.raises(SourceFetchError) as exc_info:
        fetch_sec_submissions("320193")
    assert exc_info.value.reason_code == "provider_error"
    assert SEC_USER_AGENT_ENV in str(exc_info.value)

    # Also fails closed as source_error inside run_pull_search default handler.
    res = run_pull_search(
        [PullCallSpec("s1", "get_sec_submissions", {"cik": "320193"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
    )
    assert res.receipts[0].status == "source_error"
    assert SEC_USER_AGENT_ENV in (res.receipts[0].error or "")

    # Rejects invalid CIK before HTTP transport.
    monkeypatch.setenv(SEC_USER_AGENT_ENV, "EventEdgeResearch/1.0 test@example.com")
    with pytest.raises(ValueError, match="cik"):
        fetch_sec_submissions("../etc/passwd")

    # Sends compliant User-Agent over mocked httpx.Client (zero real network).
    captured: dict[str, str] = {}

    def _transport(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["ua"] = request.headers.get("User-Agent", "")
        body = {
            "cik": "0000320193",
            "name": "Apple Inc.",
            "filings": {
                "recent": {
                    "accessionNumber": ["0001-26-000001"],
                    "form": ["10-Q"],
                    "filingDate": ["2026-06-10"],
                    "acceptanceDateTime": ["2026-06-10T18:00:00.000Z"],
                }
            },
        }
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(_transport)) as client:
        doc = fetch_sec_submissions("320193", client=client)
    assert captured["url"] == "https://data.sec.gov/submissions/CIK0000320193.json"
    assert captured["ua"] == "EventEdgeResearch/1.0 test@example.com"
    assert doc["items"][0]["form"] == "10-Q"


def test_build_pull_signal_metadata_integrates_with_s1_projection_seam() -> None:
    bundle = run_pull_search(
        [PullCallSpec("j1", "get_prior_journal", {"ticker": "NVDA"}, hop=1)],
        as_of_session="2026-06-15",
        now_utc="2026-06-16T00:00:00Z",
        handlers={
            "get_prior_journal": lambda _a, _c: {
                "items": [{"note": "prior beat", "available_at": "2026-06-14T18:00:00Z"}]
            }
        },
    )
    pull_meta = build_pull_signal_metadata(
        bundle, pull_llm_conviction=0.84, pull_score=0.80, pull_direction="long"
    )
    signal = {
        "ticker": "NVDA",
        "direction": "neutral",
        "score": 0.50,
        "raw_signal_score": 0.50,
        "llm_conviction": 0.60,
        "metadata": dict(pull_meta),
    }
    projected, applied = _project_signal_for_view(signal, use_llm=True, search_mode="pull")
    assert applied is True
    assert projected["llm_conviction"] == pytest.approx(0.84)
    assert projected["direction"] == "long"
    assert projected["metadata"]["pull_evidence_applied"] is True
    assert projected["metadata"]["pull_evidence"]["bundle_sha256"] == bundle.bundle_sha256

    with pytest.raises(ValueError):
        build_pull_signal_metadata(bundle, pull_llm_conviction=1.5)
    with pytest.raises(ValueError):
        build_pull_signal_metadata(bundle, pull_direction="sideways")
