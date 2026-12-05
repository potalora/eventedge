"""Phase 2 integration tests for experiment CLI subcommands and DailyRunner hooks."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
import socket
import subprocess
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from tradingagents import cli
from tradingagents.strategies.config import (
    ACTIVE_STRATEGIES,
    CohortConfig,
    GenerationConfig,
    USASpendingConfig,
    build_cohorts_for_config,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.prediction_markets import PredictionMarketsSource
from tradingagents.strategies.data_sources.request_policy import PROVIDER_LIMITS
from tradingagents.strategies.execution import MarketBar
from tradingagents.strategies.experiments import pull_search
from tradingagents.strategies.experiments.trial_ledger import read_trial_ledger
from tradingagents.strategies.llm_utils import request_receipt
from tradingagents.strategies.modules.govt_contracts import (
    GovtContractsStrategy,
    load_govt_contracts_crosswalk,
)
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunState,
    DailyRunner,
    _enrichment_failures,
)
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.trading_calendar import session_close
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB
from tradingagents.strategies.trading.portfolio_committee import (
    PortfolioCommittee,
    TradeRecommendation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"
SESSION = date(2026, 8, 12)


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("live network socket attempted in offline test")

    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_synthetic_gen_db(db_path: Path, *, n_sessions: int = 8) -> tuple[Path, list[str]]:
    """Build a minimal v3 generation.sqlite3 purely inside ``tmp_path``."""
    base = date(2026, 1, 5)
    cal: list[str] = []
    cur = base
    while len(cal) < n_sessions + 65:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    tickers = ("SPY", "AAPL", "MSFT", "NVDA")
    with GenerationDB(db_path) as db:
        with db.connect() as conn:
            conn.execute(
                """INSERT INTO metric_epochs
                   (epoch_id, generation_id, schema_version, status, start_session, payload_json)
                   VALUES ('ep1', 'gen-cli-test', 3, 'active', ?, '{}')""",
                (cal[0],),
            )
            for t_idx, tkr in enumerate(tickers):
                px = 100.0 + 15.0 * t_idx
                for d_idx, sess in enumerate(cal):
                    if d_idx > 0:
                        drift = 0.004 if tkr == "AAPL" else (-0.002 if tkr == "MSFT" else 0.001)
                        px *= 1.0 + drift + 0.001 * ((d_idx + t_idx) % 3 - 1)
                    conn.execute(
                        """INSERT INTO marks
                           (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted)
                           VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, 1)""",
                        (
                            f"m-{tkr}-{sess}",
                            tkr,
                            sess,
                            f"{px:.4f}",
                            f"{px:.4f}",
                            f"{px:.4f}",
                            f"{px:.4f}",
                            f"{sess}T20:00:00Z",
                        ),
                    )
            for s_idx in range(n_sessions):
                sess = cal[s_idx]
                conn.execute(
                    """INSERT INTO regime_snapshots
                       (session, epoch_id, regime_label, vix_close, payload_json, payload_sha256, captured_at)
                       VALUES (?, 'ep1', 'normal', '15.5', ?, 'sha', ?)""",
                    (sess, json.dumps({"overall_regime": "normal", "vix_level": 15.5}), f"{sess}T20:00:00Z"),
                )
                for tkr in ("AAPL", "MSFT", "NVDA"):
                    sig_id = f"sig-{sess}-{tkr}"
                    raw_score = 0.52 if tkr == "AAPL" else (0.70 if tkr == "MSFT" else 0.55)
                    llm_conv = 0.84 if tkr == "AAPL" else (0.35 if tkr == "MSFT" else 0.58)
                    ctx = {
                        "signal": {
                            "ticker": tkr,
                            "strategy": "earnings_call",
                            "direction": "long",
                            "score": llm_conv,
                            "raw_signal_score": raw_score,
                            "llm_conviction": llm_conv,
                            "metadata": {
                                "raw_direction": "long",
                                "llm_analysis": {
                                    "direction": "long",
                                    "conviction": llm_conv,
                                    "rationale": f"{tkr} thesis {sess}",
                                },
                                "headline": f"{tkr} beat {sess}",
                                "eps_surprise_pct": 10.0 if tkr == "AAPL" else -4.0,
                            },
                        }
                    }
                    conn.execute(
                        """INSERT INTO signals
                           (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction,
                            event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash)
                           VALUES (?, 'ep1', 'foundation-3m', ?, 'earnings_call', ?, 'long', ?, ?, ?, '100.0', ?, 'eh')""",
                        (
                            sig_id,
                            f"ev-{sess}-{tkr}",
                            tkr,
                            f"{sess}T15:00:00Z",
                            f"{sess}T15:05:00Z",
                            sess,
                            f"{sess}T20:00:00Z",
                        ),
                    )
                    conn.execute(
                        """INSERT INTO signal_candidate_contexts
                           (signal_id, payload_json, payload_hash, captured_at)
                           VALUES (?, ?, 'ph', ?)""",
                        (sig_id, json.dumps(ctx), f"{sess}T20:00:00Z"),
                    )
    return db_path, cal


def _raw_bar(ticker: str, session: date = SESSION, price: str = "100.00") -> MarketBar:
    px = Decimal(price)
    return MarketBar(
        ticker=ticker,
        session=session,
        open=px,
        high=px,
        low=px,
        close=px,
        source="alpaca_sip",
        fetched_at=session_close(session),
        adjusted=False,
    )


def _seed_runner(
    tmp_path: Path,
    cohorts: list[CohortConfig],
    config: GenerationConfig,
    horizon_signals: dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[Any]]],
    tickers: list[str],
    *,
    registry: Any | None = None,
    strategies: list[Any] | None = None,
    processed_at: datetime | None = None,
    pull_handlers: dict[str, Any] | None = None,
    pull_plan_builder: Any | None = None,
    pull_cache_dir: Path | None = None,
) -> tuple[DailyRunner, DailyRunState]:
    data_acq = DataAcquisitionService(config, registry=registry) if registry is not None else None
    runner = DailyRunner(
        cohorts,
        config,
        generation_id="gen_hook",
        generation_commit="b" * 40,
        state_dir=tmp_path / "state",
        price_source=MagicMock(),
        data_acquisition=data_acq,
        analyzer=MagicMock() if any(c.use_llm for c in cohorts) else None,
        strategies=[] if strategies is None else strategies,
        pull_handlers=pull_handlers,
        pull_plan_builder=pull_plan_builder,
        pull_cache_dir=pull_cache_dir,
    )
    epoch_id = "epoch_hook"
    runner._epoch_id = epoch_id
    with runner.generation_db.transaction() as conn:
        conn.execute(
            """INSERT INTO metric_epochs(
                   epoch_id, generation_id, schema_version, status,
                   start_session, end_session, payload_json
               ) VALUES (?, ?, 3, 'open', ?, NULL, '{}')""",
            (epoch_id, "gen_hook", SESSION.isoformat()),
        )
    cutoff = session_close(SESSION)
    for book in runner.cohorts:
        book.marked_account = book.ledger.mark(SESSION, {}, epoch_id, cutoff)
        book.ledger.record_session_complete(SESSION, cutoff)
    state = DailyRunState(
        owner=runner,
        trading_date=SESSION.isoformat(),
        session=SESSION,
        processed_at=cutoff if processed_at is None else processed_at,
        epoch_id=epoch_id,
        results={},
        valid=list(runner.cohorts),
        shared_data={},
        horizon_signals=horizon_signals,
        governed_reference_bars={t: _raw_bar(t) for t in tickers},
        candidate_reference_bars={},
        shared_volatility_evidence={t: 0.20 for t in tickers},
        model_deadline=time.monotonic() + 60.0,
        model_coverage={"complete": True},
        cohort_scopes={b.config.name: () for b in runner.cohorts},
    )
    return runner, state


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("stub\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _seed_complete_cohorts(state_dir: Path, *, gen_id: str, session: str, cohorts: list[CohortConfig]) -> None:
    db = GenerationDB.for_state_dir(state_dir)
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO metric_epochs
               (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json)
               VALUES ('epoch_001', ?, 3, 'active', ?, NULL, '{}')""",
            (gen_id, session),
        )
        for cfg in cohorts:
            eq = "100000.00"
            cid = cfg.name
            conn.execute(
                """INSERT OR IGNORE INTO cash_events
                   (cash_event_id, cohort_id, session, event_type, amount, effective_at, detail)
                   VALUES (?, ?, ?, 'opening', ?, '1970-01-01T00:00:00', 'opening')""",
                (f"open:{cid}", cid, session, eq),
            )
            conn.execute(
                """INSERT OR REPLACE INTO session_runs
                   (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at)
                   VALUES (?, ?, ?, 1, '', ?, ?)""",
                (f"sr:{cid}:{session}", cid, session, f"{session}T22:00:00+00:00", f"{session}T22:00:00+00:00"),
            )
            conn.execute(
                """INSERT OR REPLACE INTO staging_runs
                   (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest)
                   VALUES (?, ?, ?, 'epoch_001', ?, ?, '')""",
                (f"st:{cid}:{session}", cid, session, f"foundation-{cfg.horizon}", f"{session}T22:00:00+00:00"),
            )
            conn.execute(
                """INSERT OR REPLACE INTO account_snapshots
                   (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash,
                    long_market_value, short_liability, gross_exposure, net_exposure,
                    margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity,
                    slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost,
                    dividend_cash, net_equity, high_water_mark, valid, invalid_reason)
                   VALUES (?, ?, 'epoch_001', ?, ?, ?, '0.00', '0.00', '0.00', '0.00',
                           '0.00', ?, '0.00', '0.00', ?, '0.00', '0.00', '0.00',
                           '0.00', '0.00', '0.00', ?, ?, 1, '')""",
                (f"snap:{cid}:{session}", cid, session, f"{session}T22:00:00+00:00", eq, eq, eq, eq, eq),
            )
        for horizon in sorted({c.horizon for c in cohorts}):
            policy_id = f"foundation-{horizon}"
            for strategy in ACTIVE_STRATEGIES:
                payload = {"policy_id": policy_id, "strategy": strategy, "status": "legitimate_no_event", "evidence": {}}
                conn.execute(
                    """INSERT OR REPLACE INTO strategy_health
                       (health_id, epoch_id, session, strategy, status, payload_json)
                       VALUES (?, 'epoch_001', ?, ?, 'legitimate_no_event', ?)""",
                    (f"sh:{horizon}:{strategy}:{session}", session, strategy, json.dumps(payload)),
                )
    db.close()


def test_worktree_import_and_shim_subtraction() -> None:
    import tradingagents

    assert REPO_ROOT in Path(tradingagents.__file__).resolve().parents
    assert PROVIDER_LIMITS["sec_edgar"] == ((8, 1),)
    assert not hasattr(pull_search, "DEFAULT_SEC_RATE_LIMITS")


def test_cli_audit_json_out_ledger_market_caps_and_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, cal = _build_synthetic_gen_db(tmp_path / "gen.sqlite3", n_sessions=5)
    before = _sha256_file(db_path)

    caps_path = tmp_path / "market_caps.json"
    caps_path.write_text(
        json.dumps({cal[0]: {"AAPL": 3_000_000_000_000.0, "MSFT": 2_800_000_000_000.0}}),
        encoding="utf-8",
    )
    out_dir = tmp_path / "audit_out"
    ledger = tmp_path / "trial_ledger.jsonl"

    rc = cli.main(
        [
            "audit",
            "--db",
            str(db_path),
            "--horizons",
            "5,20",
            "--null-draws",
            "25",
            "--seed",
            "7",
            "--market-caps",
            str(caps_path),
            "--ledger",
            str(ledger),
            "--out",
            str(out_dir),
            "--json",
        ]
    )
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    payload = json.loads(cap.out)
    assert payload["corpus_summary"]["total_unique_signals"] == 15
    assert set(payload["sections"]) >= {
        "causal_car",
        "matched_random_null",
        "track1_breakdown",
        "pm_selection_spread",
        "rule_only_replay",
        "budget_sweep",
    }
    assert (out_dir / "audit_report.json").is_file()
    assert (out_dir / "audit_report.md").is_file()
    assert ledger.is_file()
    assert len(read_trial_ledger(ledger).entries) >= 1
    assert _sha256_file(db_path) == before

    # Undated {ticker: market_cap} map fails closed cleanly.
    bad_caps = tmp_path / "undated_caps.json"
    bad_caps.write_text(json.dumps({"AAPL": 3_000_000_000_000.0}), encoding="utf-8")
    rc_bad = cli.main(["audit", "--db", str(db_path), "--market-caps", str(bad_caps)])
    cap_bad = capsys.readouterr()
    assert rc_bad == 1
    assert "error:" in cap_bad.err
    assert "Traceback" not in cap_bad.err


def test_cli_ablate_dry_run_json_out_ledger_zero_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, _ = _build_synthetic_gen_db(tmp_path / "gen.sqlite3", n_sessions=4)
    before = _sha256_file(db_path)
    out_dir = tmp_path / "ablate_out"
    cache_dir = tmp_path / "pull_cache"
    ledger = tmp_path / "trial_ledger.jsonl"

    rc = cli.main(
        [
            "ablate",
            "--db",
            str(db_path),
            "--horizon",
            "3m",
            "--arms",
            "rule,push,pull,placebo",
            "--max-calls",
            "4",
            "--cache-dir",
            str(cache_dir),
            "--seed",
            "3",
            "--dry-run",
            "--ledger",
            str(ledger),
            "--out",
            str(out_dir),
            "--json",
        ]
    )
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    payload = json.loads(cap.out)
    assert payload["dry_run"] is True
    assert payload["network_attempts"] == 0
    assert payload["arms"] == ["rule", "push", "pull", "placebo_shuffled"]
    assert payload["corpus"]["evaluated_sessions"] == 4
    assert (out_dir / "ablation_report.json").is_file()
    assert (out_dir / "ablation_report.md").is_file()
    assert ledger.is_file()
    assert len(read_trial_ledger(ledger).entries) >= 1
    assert _sha256_file(db_path) == before


def test_cli_prediction_lab_full_lifecycle_and_clean_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab_db = tmp_path / "prediction_lab.sqlite3"
    quotes_t0 = tmp_path / "quotes_t0.json"
    quotes_t0.write_text(
        json.dumps(
            [
                {
                    "venue": "kalshi",
                    "market_id": "FED-26SEP-CUT",
                    "title": "Fed cut in September",
                    "topic": "fed_rates",
                    "yes_bid": 0.42,
                    "yes_ask": 0.46,
                    "yes_mid": 0.44,
                    "observed_at": "2026-08-12T12:00:00Z",
                    "close_time": "2026-09-16T18:00:00Z",
                }
            ]
        ),
        encoding="utf-8",
    )
    assert cli.main(["prediction-lab", "snapshot", "--lab-db", str(lab_db), "--quotes-file", str(quotes_t0), "--json"]) == 0
    snap0 = json.loads(capsys.readouterr().out)
    assert snap0["inserted_count"] == 1
    sid0 = snap0["snapshot_ids"][0]

    assert (
        cli.main(
            [
                "prediction-lab",
                "forecast",
                "--lab-db",
                str(lab_db),
                "--snapshot-id",
                str(sid0),
                "--model-id",
                "gemini-4-neon",
                "--side",
                "yes",
                "--p-model",
                "0.62",
                "--created-at",
                "2026-08-12T12:05:00Z",
                "--rationale",
                "soft payrolls",
                "--json",
            ]
        )
        == 0
    )
    fc = json.loads(capsys.readouterr().out)
    assert fc["edge_vs_book"] == pytest.approx(0.16)
    fid = fc["forecast_id"]

    # ForwardOnlyViolationError: CLV reference snapshot < created_at + 1h exits 1 cleanly.
    quotes_early = tmp_path / "quotes_early.json"
    quotes_early.write_text(
        json.dumps(
            [
                {
                    "venue": "kalshi",
                    "market_id": "FED-26SEP-CUT",
                    "title": "Fed cut in September",
                    "topic": "fed_rates",
                    "yes_bid": 0.48,
                    "yes_ask": 0.52,
                    "yes_mid": 0.50,
                    "observed_at": "2026-08-12T12:30:00Z",
                    "close_time": "2026-09-16T18:00:00Z",
                }
            ]
        ),
        encoding="utf-8",
    )
    assert cli.main(["prediction-lab", "snapshot", "--lab-db", str(lab_db), "--quotes-file", str(quotes_early), "--json"]) == 0
    sid_early = json.loads(capsys.readouterr().out)["snapshot_ids"][0]

    rc_early = cli.main(
        [
            "prediction-lab",
            "clv",
            "--lab-db",
            str(lab_db),
            "--forecast-id",
            str(fid),
            "--ref-snapshot-id",
            str(sid_early),
            "--horizon-hours",
            "1",
        ]
    )
    err_early = capsys.readouterr().err
    assert rc_early == 1
    assert "error:" in err_early and "Traceback" not in err_early

    # Valid +2h snapshot -> 1h CLV succeeds.
    quotes_t1 = tmp_path / "quotes_t1.json"
    quotes_t1.write_text(
        json.dumps(
            [
                {
                    "venue": "kalshi",
                    "market_id": "FED-26SEP-CUT",
                    "title": "Fed cut in September",
                    "topic": "fed_rates",
                    "yes_bid": 0.52,
                    "yes_ask": 0.56,
                    "yes_mid": 0.54,
                    "observed_at": "2026-08-12T14:05:00Z",
                    "close_time": "2026-09-16T18:00:00Z",
                }
            ]
        ),
        encoding="utf-8",
    )
    assert cli.main(["prediction-lab", "snapshot", "--lab-db", str(lab_db), "--quotes-file", str(quotes_t1), "--json"]) == 0
    sid1 = json.loads(capsys.readouterr().out)["snapshot_ids"][0]

    assert (
        cli.main(
            [
                "prediction-lab",
                "clv",
                "--lab-db",
                str(lab_db),
                "--forecast-id",
                str(fid),
                "--ref-snapshot-id",
                str(sid1),
                "--horizon-hours",
                "1",
                "--json",
            ]
        )
        == 0
    )
    clv_row = json.loads(capsys.readouterr().out)
    assert clv_row["clv_vs_mid"] == pytest.approx(0.10)

    assert (
        cli.main(
            [
                "prediction-lab",
                "resolve",
                "--lab-db",
                str(lab_db),
                "--venue",
                "kalshi",
                "--market-id",
                "FED-26SEP-CUT",
                "--outcome",
                "1",
                "--resolved-at",
                "2026-09-16T18:30:00Z",
                "--source",
                "official",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["outcome"] == 1

    assert cli.main(["prediction-lab", "score", "--lab-db", str(lab_db), "--venue", "all", "--json"]) == 0
    score = json.loads(capsys.readouterr().out)
    assert score["counts"]["resolved_forecasts"] == 1
    assert score["counts"]["clv_1h"] == 1
    assert score["probability_scoring"]["brier_score"] == pytest.approx((0.62 - 1.0) ** 2)

    # Markdown (non-JSON) score output renders cleanly.
    assert cli.main(["prediction-lab", "score", "--lab-db", str(lab_db), "--venue", "kalshi"]) == 0
    assert "# Prediction Lab Scorecard" in capsys.readouterr().out

    # ForwardOnlyViolationError on forecast preceding observed_at exits 1 cleanly.
    rc_pre = cli.main(
        [
            "prediction-lab",
            "forecast",
            "--lab-db",
            str(lab_db),
            "--snapshot-id",
            str(sid0),
            "--model-id",
            "gemini-4-neon",
            "--side",
            "no",
            "--p-model",
            "0.40",
            "--created-at",
            "2026-08-12T11:59:00Z",
        ]
    )
    err_pre = capsys.readouterr().err
    assert rc_pre == 1
    assert "error:" in err_pre and "Traceback" not in err_pre

    # Hard isolation guard: generation.sqlite3 rejected with concise stderr & exit 1.
    rc_iso = cli.main(
        [
            "prediction-lab",
            "snapshot",
            "--lab-db",
            str(tmp_path / GENERATION_DB_FILENAME),
            "--quotes-file",
            str(quotes_t0),
        ]
    )
    err_iso = capsys.readouterr().err
    assert rc_iso == 1
    assert "error:" in err_iso and "Traceback" not in err_iso


def test_cli_run_uses_build_cohorts_for_config_and_preserves_zero_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")

    iso_profile = tmp_path / "isolated.json"
    base_profile = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
    base_profile["cohort_layout"] = "isolated"
    base_profile["isolated_horizon"] = "3m"
    iso_profile.write_text(json.dumps(base_profile, indent=2), encoding="utf-8")

    assert cli.main(["start", "isolated layout", "--config-file", str(iso_profile), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    try:
        gen = GenerationManager(repo).get_generation("gen_001")
        assert gen is not None
        seen_counts: list[int] = []

        class FakeRunner:
            def __init__(self, cohort_configs, config, *, generation_id, generation_commit, state_dir=None):
                seen_counts.append(len(cohort_configs))
                assert config.cohort_layout == "isolated"
                self._cohorts = list(cohort_configs)
                self._state_dir = Path(state_dir)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def run_daily(self, trading_date: str):
                _seed_complete_cohorts(self._state_dir, gen_id="gen_001", session=trading_date, cohorts=self._cohorts)
                return {}

        monkeypatch.setattr(cli, "DailyRunner", FakeRunner)

        rc = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"])
        cap = capsys.readouterr()
        assert rc == 0, cap.err
        assert cap.out == ""
        assert seen_counts == [9]

        # Idempotent re-run sees 9/9 isolated cohorts complete and emits 0 stdout.
        rc2 = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"])
        cap2 = capsys.readouterr()
        assert rc2 == 0, cap2.err
        assert cap2.out == ""
        assert seen_counts == [9]

        # status --json and report honor the 9-book isolated layout.
        assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
        status_out = json.loads(capsys.readouterr().out)
        assert status_out["generations"][0]["total_sessions"] == 1
        assert status_out["generations"][0]["consecutive_valid_sessions"] == 1

        rep_json = repo / "docs" / "reports" / "2026-10-14-gen_001-operational-report.json"
        rep = json.loads(rep_json.read_text(encoding="utf-8"))
        assert len(rep["cohorts"]) == 9
        assert rep["outcome"] == "clean"
    finally:
        root_logger = logging.getLogger()
        for handler in list(root_logger.handlers):
            if getattr(handler, "_eventedge_cli_handler", False):
                root_logger.removeHandler(handler)
                handler.close()


def test_daily_pipeline_cap_normalized_defers_budget_and_enforces_causal_caps(
    tmp_path: Path,
) -> None:
    crosswalk = load_govt_contracts_crosswalk()
    seen_tkrs: set[str] = set()
    issuers: list[tuple[str, dict[str, Any]]] = []
    for uei, meta in crosswalk["verified_uei_issuers"].items():
        if meta["ticker"] not in seen_tkrs:
            seen_tkrs.add(meta["ticker"])
            issuers.append((uei, meta))
        if len(issuers) == 4:
            break
    assert len(issuers) == 4
    tickers = [meta["ticker"] for _, meta in issuers]
    # Amounts descending: ticker[0] is largest raw dollar award ($200M) on a mega-cap ($200B -> ratio 0.001 < 0.005).
    # Tickers[1..3] are smaller awards ($40M, $30M, $20M) on small/micro-caps -> all qualify above ratio 0.005!
    amounts = [200_000_000.0, 40_000_000.0, 30_000_000.0, 20_000_000.0]
    contracts = [
        {
            "award_id": f"AWD-{idx}",
            "award_key": f"KEY-{idx}",
            "award_scope": "new_awards_only",
            "amount_basis": "cumulative_award_obligations",
            "base_obligation_date": SESSION.isoformat(),
            "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
            "recipient_name": meta["issuer_name"],
            "recipient_uei": uei,
            "recipient_identity_status": "verified_native_uei",
            "amount": amounts[idx],
        }
        for idx, (uei, meta) in enumerate(issuers)
    ]

    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(
            scoring_mode="cap_normalized",
            min_award_amount=10_000_000.0,
            min_award_to_mcap=0.005,
            full_score_ratio=0.05,
        ),
    )
    cohort = CohortConfig(
        name="c_3m_100k",
        state_dir=str(tmp_path / "c"),
        horizon="3m",
        size_profile="100k",
        use_llm=False,
        committee_mode="formula",
    )

    class CausalProfileSource:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, req_tickers: list[str]) -> dict[str, Any]:
            assert set(tickers) <= set(req_tickers), "screen() prematurely trimmed before enrichment"
            return {
                "profiles": {
                    tickers[0]: {"market_cap": 200_000_000_000.0, "sector": "Industrials", "as_of_date": "2026-08-11"},
                    tickers[1]: {"market_cap": 1_000_000_000.0, "sector": "Industrials", "as_of_date": "2026-08-11"},
                    tickers[2]: {"market_cap": 600_000_000.0, "sector": "Industrials", "as_of_date": "2026-08-12"},
                    tickers[3]: {"market_cap": 250_000_000.0, "sector": "Industrials"},  # undated -> live session day OK
                }
            }

        def fetch_short_interest(self, _tickers: list[str]) -> dict[str, Any]:
            return {}

        def fetch(self, _params: dict[str, Any]) -> dict[str, Any]:
            return {"factors": {}}

    strat = GovtContractsStrategy()
    registry = SimpleNamespace(get=lambda name: CausalProfileSource() if name == "enrichment" else None)
    runner, state = _seed_runner(
        tmp_path / "live",
        [cohort],
        cfg,
        {},
        tickers,
        registry=registry,
        strategies=[strat],
        processed_at=session_close(SESSION),
    )
    try:
        sigs, regime, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m"
        )
        assert len(sigs) == 4  # analysis_budget=None deferred trimming!
        assert health[0].status == "signals"
        assert health[0].evidence.get("cap_normalization_deferred") is True
        state.horizon_signals["3m"] = (sigs, regime, health)
        runner._stage_daily_results(state)
        final_sigs = state.horizon_signals["3m"][0]
        assert {s["ticker"] for s in final_sigs} == set(tickers[1:])
        assert all(s["journal_only"] is False for s in final_sigs)
        assert all(s["metadata"]["cap_norm_status"] == "scored" for s in final_sigs)
    finally:
        runner.close()

    # Historical replay (processed_at is 5 days AFTER session): undated live cap & future-dated cap MUST fail closed!
    class LookaheadProfileSource(CausalProfileSource):
        def fetch_profiles(self, _req_tickers: list[str]) -> dict[str, Any]:
            return {
                "profiles": {
                    tickers[1]: {"market_cap": 1_000_000_000.0, "sector": "Industrials"},  # undated -> lookahead rejected
                    tickers[2]: {"market_cap": 600_000_000.0, "sector": "Industrials", "as_of_date": "2026-08-13"},  # future!
                    tickers[3]: {"market_cap": 250_000_000.0, "sector": "Industrials", "as_of_date": "2026-08-11"},  # causal!
                }
            }

    reg_hist = SimpleNamespace(get=lambda name: LookaheadProfileSource() if name == "enrichment" else None)
    later = datetime(2026, 8, 17, 21, 0, tzinfo=timezone.utc)
    runner_h, state_h = _seed_runner(
        tmp_path / "hist",
        [cohort],
        cfg,
        {},
        tickers,
        registry=reg_hist,
        strategies=[strat],
        processed_at=later,
    )
    try:
        sigs_h, regime_h, health_h = runner_h._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts[1:]}}}, SESSION.isoformat(), "3m"
        )
        state_h.horizon_signals["3m"] = (sigs_h, regime_h, health_h)
        runner_h._stage_daily_results(state_h)
        by_tkr = {s["ticker"]: s for s in state_h.horizon_signals["3m"][0]}
        assert by_tkr[tickers[3]]["journal_only"] is False
        assert by_tkr[tickers[3]]["metadata"]["cap_norm_status"] == "scored"
        for rejected in (tickers[1], tickers[2]):
            assert by_tkr[rejected]["journal_only"] is True
            assert by_tkr[rejected]["score"] == 0.0
            assert by_tkr[rejected]["metadata"]["cap_norm_status"] == "missing_market_cap"
    finally:
        runner_h.close()


def test_daily_pipeline_pull_hook_and_prediction_markets_enrichment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    obs = "2026-08-12T15:00:00+00:00"
    aapl_sig = {
        "ticker": "AAPL",
        "strategy": "earnings_call",
        "direction": "long",
        "score": 0.45,
        "raw_signal_score": 0.45,
        "llm_conviction": 0.45,
        "metadata": {
            "observed_at": obs,
            "event_at": obs,
            "year": 2026,
            "quarter": 2,
            "report_date": "2026-08-12",
            "raw_direction": "long",
            "llm_analysis": {"direction": "long", "conviction": 0.45, "rationale": "flat guide"},
        },
        "event_key": "earnings_call:AAPL:ev1",
        "source_event_keys": ("earnings_call:AAPL:ev1",),
        "strategy_tags": ("earnings_call",),
        "risk_tags": (),
        "journal_only": False,
    }
    msft_sig = {
        "ticker": "MSFT",
        "strategy": "earnings_call",
        "direction": "long",
        "score": 0.80,
        "raw_signal_score": 0.80,
        "llm_conviction": 0.80,
        "metadata": {
            "observed_at": obs,
            "event_at": obs,
            "year": 2026,
            "quarter": 2,
            "report_date": "2026-08-12",
            "raw_direction": "long",
            "llm_analysis": {"direction": "long", "conviction": 0.80, "rationale": "cloud acceleration"},
        },
        "event_key": "earnings_call:MSFT:ev1",
        "source_event_keys": ("earnings_call:MSFT:ev1",),
        "strategy_tags": ("earnings_call",),
        "risk_tags": (),
        "journal_only": False,
    }

    pull_calls: list[str] = []

    def _pull_handler(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        tkr = str(args["ticker"]).upper()
        pull_calls.append(tkr)
        if tkr == "AAPL":
            return {
                "ticker": tkr,
                "pull_llm_conviction": 0.92,
                "pull_direction": "long",
                "items": [{"note": "causal 8-K", "available_at": "2026-08-12T15:30:00Z"}],
            }
        # Future-dated envelope: items cleared by filter_causal_payload -> top-level override MUST be ignored!
        return {
            "ticker": tkr,
            "pull_llm_conviction": 0.01,
            "items": [{"note": "future leak", "available_at": "2026-08-13T15:00:00Z"}],
        }

    pm_calls: list[dict[str, Any]] = []

    class CountingPMSource:
        def is_available(self) -> bool:
            return True

        def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
            pm_calls.append(dict(params))
            return {
                "by_ticker": {
                    "AAPL": [
                        {
                            "venue": "kalshi",
                            "market_id": "M1",
                            "title": "Tariff",
                            "topic": "trade",
                            "yes_mid": 0.40,
                            "yes_bid": 0.38,
                            "yes_ask": 0.42,
                            "spread": 0.04,
                            "observed_at": "2026-08-12T15:00:00Z",
                        }
                    ]
                },
                "macro": [],
                "meta": {"rejected_count": 0, "venues": ["kalshi"]},
            }

    # 1) Default matrix + prediction_market_enrichment=False -> 0 pull calls, 0 PM calls, identical Push B prompt hash.
    matrix_cfg = GenerationConfig(cohort_layout="matrix", prediction_market_enrichment=False)
    matrix_cohorts = build_cohorts_for_config(matrix_cfg, tmp_path / "m")
    reg_off = SimpleNamespace(get=lambda name: CountingPMSource() if name == "prediction_markets" else None)
    seen_enrichments: list[dict[str, Any]] = []
    baseline_committee = PortfolioCommittee(matrix_cfg, enabled=False)
    baseline_prompt = baseline_committee._build_prompt(
        [aapl_sig, msft_sig], {"overall_regime": "normal"}, {}, [], enrichment={}, horizon="3m"
    )
    baseline_sha = request_receipt(
        model="gemini-4-neon", role="committee", effort="high", max_tokens=4096, temperature=0.0, system="s", prompt=baseline_prompt
    )["prompt_sha256"]

    def _capture_synth(self, *, horizon, signals, regime=None, enrichment=None, model_coverage=None):
        seen_enrichments.append(dict(enrichment or {}))
        prompt = self._build_prompt(signals, regime or {}, {}, [], enrichment=enrichment, horizon=horizon)
        if horizon == "3m":
            sha = request_receipt(
                model="gemini-4-neon", role="committee", effort="high", max_tokens=4096, temperature=0.0, system="s", prompt=prompt
            )["prompt_sha256"]
            assert sha == baseline_sha
        return []

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", _capture_synth)
    h_sigs = {h: ([dict(aapl_sig), dict(msft_sig)], {"overall_regime": "normal"}, []) for h in ("30d", "3m", "6m", "1y")}
    runner_m, state_m = _seed_runner(
        tmp_path / "matrix_run",
        matrix_cohorts,
        matrix_cfg,
        h_sigs,
        ["AAPL", "MSFT"],
        registry=reg_off,
        pull_handlers={"get_prior_journal": _pull_handler},
    )
    try:
        runner_m._stage_daily_results(state_m)
    finally:
        runner_m.close()

    assert pull_calls == []
    assert pm_calls == []
    assert all("prediction_markets" not in e and "pull_evidence" not in e for e in seen_enrichments)

    # 2) Isolated layout: pull executes for iso_pull_formula ONLY; push prompt stays untouched!
    monkeypatch.undo()
    iso_cfg = GenerationConfig(cohort_layout="isolated", isolated_horizon="3m", pull_max_calls=4)
    iso_cohorts = build_cohorts_for_config(iso_cfg, tmp_path / "iso")
    orig_synth = PortfolioCommittee.synthesize_horizon
    pm_prompts: list[str] = []

    def _iso_synth(self, *, horizon, signals, regime=None, enrichment=None, model_coverage=None):
        if self._enabled:
            pm_prompts.append(self._build_prompt(signals, regime or {}, {}, [], enrichment=enrichment, horizon=horizon))
            return [
                TradeRecommendation(
                    ticker="MSFT",
                    direction="long",
                    position_size_pct=0.0,
                    confidence=0.80,
                    rationale="push only",
                    contributing_strategies=("earnings_call",),
                )
            ]
        return orig_synth(self, horizon=horizon, signals=signals, regime=regime, enrichment=enrichment, model_coverage=model_coverage)

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", _iso_synth)
    runner_i, state_i = _seed_runner(
        tmp_path / "iso_run",
        iso_cohorts,
        iso_cfg,
        {"3m": ([dict(aapl_sig), dict(msft_sig)], {"overall_regime": "normal"}, [])},
        ["AAPL", "MSFT"],
        registry=SimpleNamespace(get=lambda _name: None),
        pull_handlers={"get_prior_journal": _pull_handler},
    )
    try:
        res_i = runner_i._stage_daily_results(state_i)
    finally:
        runner_i.close()

    assert pull_calls == ["AAPL", "MSFT"]
    pull_status = res_i["iso_pull_formula"]["committee_decision_status"]
    assert pull_status["pull_evidence_applied"] is True
    assert pull_status["pull_evidence_count"] == 1  # AAPL only; MSFT future envelope ignored!
    assert pull_status["pull_executed_calls"] == 2
    assert "pull_bundle_sha256" in pull_status
    pull_confs = {r["ticker"]: r["confidence"] for r in res_i["iso_pull_formula"]["recommendations"]}
    push_confs = {r["ticker"]: r["confidence"] for r in res_i["iso_push_formula"]["recommendations"]}
    assert pull_confs.get("AAPL", 0.0) > push_confs.get("AAPL", 0.0)
    assert pm_prompts and "Pull-search evidence:" not in pm_prompts[0]
    assert "pull_evidence" not in aapl_sig["metadata"]

    # 3) prediction_market_enrichment=True with live-transport stub attaches shared schema; exceptions stay isolated.
    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if "kalshi" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "markets": [
                        {
                            "ticker": "KXFED-26SEP",
                            "title": "Fed cut",
                            "yes_bid": 44,
                            "yes_ask": 48,
                            "status": "open",
                            "close_time": "2026-09-16T18:00:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(200, json=[])

    pm_client = httpx.Client(transport=httpx.MockTransport(_mock_transport))
    try:
        pm_source = PredictionMarketsSource(enabled=True, client=pm_client)
        cfg_on = GenerationConfig(prediction_market_enrichment=True)
        runner_on, _ = _seed_runner(
            tmp_path / "pm_on",
            [build_cohorts_for_config(cfg_on, tmp_path / "pm_on")[0]],
            cfg_on,
            {},
            ["AAPL"],
            registry=SimpleNamespace(get=lambda name: pm_source if name == "prediction_markets" else None),
        )
        try:
            enr = runner_on._fetch_enrichment([aapl_sig])
            assert set(enr["prediction_markets"]) == {"by_ticker", "macro", "meta"}
            assert "kalshi" in enr["prediction_markets"]["meta"]["venues"]
        finally:
            runner_on.close()
    finally:
        pm_client.close()

    class BrokenPMSource:
        def is_available(self) -> bool:
            return True

        def fetch(self, _params: dict[str, Any]) -> dict[str, Any]:
            raise SourceFetchError("kalshi 503", reason_code="http_error")

    class HealthyEnrichment:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _tickers: list[str]) -> dict[str, Any]:
            return {"profiles": {"AAPL": {"market_cap": 3e12, "sector": "Technology"}}}

        def fetch_short_interest(self, _tickers: list[str]) -> dict[str, Any]:
            return {}

        def fetch(self, _params: dict[str, Any]) -> dict[str, Any]:
            return {"factors": {}}

    cfg_err = GenerationConfig(prediction_market_enrichment=True)
    runner_err, state_err = _seed_runner(
        tmp_path / "pm_err",
        [build_cohorts_for_config(cfg_err, tmp_path / "pm_err")[0]],
        cfg_err,
        {"30d": ([dict(msft_sig)], {"overall_regime": "normal"}, [])},
        ["MSFT"],
        registry=SimpleNamespace(
            get=lambda name: BrokenPMSource() if name == "prediction_markets" else (HealthyEnrichment() if name == "enrichment" else None)
        ),
    )
    try:
        enr_err = runner_err._fetch_enrichment([aapl_sig])
        assert "prediction_markets" not in enr_err
        assert enr_err["profiles"]["AAPL"]["sector"] == "Technology"
        assert _enrichment_failures(enr_err) == [
            {"operation": "prediction_markets", "symbol": None, "reason_code": "http_error"}
        ]
        # Tier-1 equity staging still completes cleanly when prediction_markets throws!
        out_err = runner_err._stage_daily_results(state_err)
        first_cohort = next(iter(out_err.values()))
        assert first_cohort["execution_valid"] is True
        assert first_cohort["error"] is False
    finally:
        runner_err.close()

    # 4) Broken pull_plan_builder is isolated at Tier-2 boundary (falls back cleanly to push scores).
    def _boom_plan(*_args: Any) -> list[Any]:
        raise RuntimeError("pull tool exploded")

    runner_p, state_p = _seed_runner(
        tmp_path / "pull_err",
        build_cohorts_for_config(iso_cfg, tmp_path / "pull_err"),
        iso_cfg,
        {"3m": ([dict(aapl_sig), dict(msft_sig)], {"overall_regime": "normal"}, [])},
        ["AAPL", "MSFT"],
        registry=SimpleNamespace(get=lambda _name: None),
        pull_handlers={"get_prior_journal": _pull_handler},
        pull_plan_builder=_boom_plan,
    )
    try:
        res_p = runner_p._stage_daily_results(state_p)
        assert res_p["iso_pull_formula"]["execution_valid"] is True
        assert res_p["iso_pull_formula"]["committee_decision_status"]["pull_evidence_applied"] is False
    finally:
        runner_p.close()
