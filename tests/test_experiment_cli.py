"""Phase 2 integration & regression tests for experiment CLI and DailyRunner hooks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from tests.conftest import REPO_ROOT, assert_worktree_import, deny_live_sockets
from tests.test_triage_and_isolated_layout import SESSION, _raw_bar, _signal_dict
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
from tradingagents.strategies.data_sources.registry import build_default_registry
from tradingagents.strategies.data_sources.request_policy import PROVIDER_LIMITS
from tradingagents.strategies.experiments import pull_search
from tradingagents.strategies.experiments._common import format_utc_iso, xnys_sessions_between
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
    _pm_error_details,
    _rebuild_deferred_govt_health,
    hold_incomplete_model_sample,
)
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.operational_report import build_operational_report
from tradingagents.strategies.orchestration.trading_calendar import session_close
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cleanup_cli_log_handlers() -> None:
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if getattr(handler, "_eventedge_cli_handler", False):
            root_logger.removeHandler(handler)
            handler.close()


def _build_synthetic_gen_db(db_path: Path, *, n_sessions: int = 8) -> tuple[Path, list[str]]:
    """Build a minimal v3 generation.sqlite3 on official XNYS sessions inside ``tmp_path``."""
    cal = list(xnys_sessions_between("2026-01-05", "2026-06-30"))[: n_sessions + 65]
    assert len(cal) == n_sessions + 65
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
                        (f"m-{tkr}-{sess}", tkr, sess, f"{px:.4f}", f"{px:.4f}", f"{px:.4f}", f"{px:.4f}", f"{sess}T20:00:00Z"),
                    )
            for sess in cal[:n_sessions]:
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
                            "ticker": tkr, "strategy": "earnings_call", "direction": "long",
                            "score": llm_conv, "raw_signal_score": raw_score, "llm_conviction": llm_conv,
                            "metadata": {
                                "raw_direction": "long",
                                "llm_analysis": {"direction": "long", "conviction": llm_conv, "rationale": f"{tkr} thesis {sess}"},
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
                        (sig_id, f"ev-{sess}-{tkr}", tkr, f"{sess}T15:00:00Z", f"{sess}T15:05:00Z", sess, f"{sess}T20:00:00Z"),
                    )
                    conn.execute(
                        """INSERT INTO signal_candidate_contexts
                           (signal_id, payload_json, payload_hash, captured_at)
                           VALUES (?, ?, 'ph', ?)""",
                        (sig_id, json.dumps(ctx), f"{sess}T20:00:00Z"),
                    )
    return db_path, cal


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


def _seed_complete_cohorts(
    state_dir: Path, *, gen_id: str, session: str, cohorts: list[CohortConfig]
) -> None:
    db = GenerationDB.for_state_dir(state_dir)
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO metric_epochs
               (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json)
               VALUES ('epoch_001', ?, 3, 'active', ?, NULL, '{}')""",
            (gen_id, session),
        )
        for cfg in cohorts:
            eq, cid = "100000.00", cfg.name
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


def _sample_verified_contracts(count: int, amounts: list[float]) -> tuple[list[str], list[dict[str, Any]]]:
    crosswalk = load_govt_contracts_crosswalk()
    seen: set[str] = set()
    issuers: list[tuple[str, dict[str, Any]]] = []
    for uei, meta in crosswalk["verified_uei_issuers"].items():
        if meta["ticker"] not in seen:
            seen.add(meta["ticker"])
            issuers.append((uei, meta))
        if len(issuers) == count:
            break
    assert len(issuers) == count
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
    return [meta["ticker"] for _, meta in issuers], contracts


def _start_isolated_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    iso_profile = tmp_path / "isolated.json"
    base_profile = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
    base_profile.update(cohort_layout="isolated", isolated_horizon="3m")
    iso_profile.write_text(json.dumps(base_profile, indent=2), encoding="utf-8")
    assert cli.main(["start", "isolated layout", "--config-file", str(iso_profile), "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    return repo


# ---------------------------------------------------------------------------
# Import guard, deleted shims, and CLI help contracts
# ---------------------------------------------------------------------------


def test_worktree_import_and_shim_subtraction(capsys: pytest.CaptureFixture[str]) -> None:
    assert_worktree_import()
    assert PROVIDER_LIMITS["sec_edgar"] == ((8, 1),)
    assert not hasattr(pull_search, "DEFAULT_SEC_RATE_LIMITS")
    for deleted in ("_expected_cohorts_for_generation", "_reject_json_constant", "_load_strict_json_file"):
        assert not hasattr(cli, deleted)

    # Verify parent-parser --help formatting (incl. escaped %% and .sqlite3 ledger description)
    for help_args in (["audit", "--help"], ["ablate", "--help"], ["prediction-lab", "snapshot", "--help"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(help_args)
        assert exc.value.code == 0
        out = capsys.readouterr().out
        if help_args[0] in ("audit", "ablate"):
            assert ".sqlite3" in out and ".jsonl" not in out
        if help_args[0] == "audit":
            assert "--ff-values-in-percent" in out and "--no-ff-values-in-percent" in out


# ---------------------------------------------------------------------------
# CLI: audit, ablate, prediction-lab
# ---------------------------------------------------------------------------


def test_cli_audit_json_out_sqlite_ledger_strict_json_and_ff_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, cal = _build_synthetic_gen_db(tmp_path / "gen.sqlite3", n_sessions=5)
    before = _sha256_file(db_path)

    caps_path = tmp_path / "market_caps.json"
    caps_path.write_text(
        json.dumps({cal[0]: {"AAPL": 3_000_000_000_000.0, "MSFT": 2_800_000_000_000.0}}),
        encoding="utf-8",
    )
    out_dir = tmp_path / "audit_out"
    ledger = tmp_path / "trial_ledger.sqlite3"

    rc = cli.main([
        "audit", "--db", str(db_path), "--horizons", "5,20", "--null-draws", "25",
        "--seed", "7", "--market-caps", str(caps_path), "--ledger", str(ledger),
        "--out", str(out_dir), "--json",
    ])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    payload = json.loads(cap.out)
    assert payload["corpus_summary"]["total_unique_signals"] == 15
    assert set(payload["sections"]) >= {
        "causal_car", "matched_random_null", "track1_breakdown",
        "pm_selection_spread", "rule_only_replay", "budget_sweep",
    }
    assert (out_dir / "audit_report.json").is_file()
    assert (out_dir / "audit_report.md").is_file()
    assert ledger.is_file() and len(read_trial_ledger(ledger).entries) >= 1
    assert _sha256_file(db_path) == before

    # Strict JSON loading via _io.load_json_strict rejects undated maps, NaN, duplicate keys, symlinks.
    bad_undated = tmp_path / "undated.json"
    bad_undated.write_text(json.dumps({"AAPL": 3e12}), encoding="utf-8")
    bad_nan = tmp_path / "nan.json"
    bad_nan.write_text('{"2026-01-05": {"AAPL": NaN}}', encoding="utf-8")
    bad_dup = tmp_path / "dup.json"
    bad_dup.write_text('{"2026-01-05": {"AAPL": 1, "AAPL": 2}}', encoding="utf-8")
    bad_link = tmp_path / "link.json"
    bad_link.symlink_to(caps_path)
    for bad in (bad_undated, bad_nan, bad_dup, bad_link):
        assert cli.main(["audit", "--db", str(db_path), "--market-caps", str(bad)]) == 1
        err = capsys.readouterr().err
        assert "error:" in err and "Traceback" not in err

    # --ff-values-in-percent defaults True and --no-ff-values-in-percent forwards False.
    from tradingagents.strategies.experiments import offline_audit

    seen_ff: list[bool] = []
    monkeypatch.setattr(
        offline_audit,
        "run_offline_audit",
        lambda *_a, **kw: (seen_ff.append(kw["ff_values_in_percent"]) or {"ok": True}),
    )
    monkeypatch.setattr(offline_audit, "format_audit_json", lambda r: json.dumps(r))
    assert cli.main(["audit", "--db", str(db_path), "--json"]) == 0
    assert cli.main(["audit", "--db", str(db_path), "--no-ff-values-in-percent", "--json"]) == 0
    assert cli.main(["audit", "--db", str(db_path), "--ff-values-in-percent", "--json"]) == 0
    capsys.readouterr()
    assert seen_ff == [True, False, True]


def test_cli_ablate_dry_run_json_out_zero_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path, _ = _build_synthetic_gen_db(tmp_path / "gen.sqlite3", n_sessions=4)
    before = _sha256_file(db_path)
    out_dir = tmp_path / "ablate_out"
    cache_dir = tmp_path / "pull_cache"
    ledger = tmp_path / "trial_ledger.sqlite3"

    rc = cli.main([
        "ablate", "--db", str(db_path), "--horizon", "3m", "--arms", "rule,push,pull,placebo",
        "--max-calls", "4", "--cache-dir", str(cache_dir), "--seed", "3",
        "--dry-run", "--ledger", str(ledger), "--out", str(out_dir), "--json",
    ])
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    payload = json.loads(cap.out)
    assert payload["dry_run"] is True
    assert payload["network_attempts"] == 0
    assert payload["arms"] == ["rule", "push", "pull", "placebo_shuffled"]
    assert payload["corpus"]["evaluated_sessions"] == 4
    assert (out_dir / "ablation_report.json").is_file()
    assert (out_dir / "ablation_report.md").is_file()
    # Aligned with both base 05cace9c and r1-pull-ablate contract (dry_run skips ledger writes).
    if "ledger_skipped_reason" in payload:
        assert payload["ledger_skipped_reason"] == "dry_run"
        assert not ledger.exists()
    else:
        assert ledger.is_file() and len(read_trial_ledger(ledger).entries) >= 1
    assert _sha256_file(db_path) == before

    from tradingagents.strategies.experiments import ablation

    forwarded: dict[str, Any] = {}
    monkeypatch.setattr(
        ablation,
        "run_paired_ablation",
        lambda *_a, **kw: (forwarded.update(kw) or {"ok": True}),
    )
    monkeypatch.setattr(ablation, "format_ablation_json", lambda r: json.dumps(r))
    assert cli.main(["ablate", "--db", str(db_path), "--ledger", str(ledger), "--json"]) == 0
    capsys.readouterr()
    assert forwarded["dry_run"] is False and forwarded["ledger_path"] == str(ledger)


def test_cli_prediction_lab_full_lifecycle_and_clean_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lab_db = tmp_path / "prediction_lab.sqlite3"

    def _write_quote(name: str, bid: float, ask: float, mid: float, obs: str) -> Path:
        p = tmp_path / name
        p.write_text(json.dumps([{
            "venue": "kalshi", "market_id": "FED-26SEP-CUT", "title": "Fed cut in September",
            "topic": "fed_rates", "yes_bid": bid, "yes_ask": ask, "yes_mid": mid,
            "observed_at": obs, "close_time": "2026-09-16T18:00:00Z",
        }]), encoding="utf-8")
        return p

    q0 = _write_quote("q0.json", 0.42, 0.46, 0.44, "2026-08-12T12:00:00Z")
    assert cli.main(["prediction-lab", "snapshot", "--lab-db", str(lab_db), "--quotes-file", str(q0), "--json"]) == 0
    sid0 = json.loads(capsys.readouterr().out)["snapshot_ids"][0]

    assert cli.main([
        "prediction-lab", "forecast", "--lab-db", str(lab_db), "--snapshot-id", str(sid0),
        "--model-id", "gemini-4-neon", "--side", "yes", "--p-model", "0.62",
        "--created-at", "2026-08-12T12:05:00Z", "--rationale", "soft payrolls", "--json",
    ]) == 0
    fc = json.loads(capsys.readouterr().out)
    assert fc["edge_vs_book"] == pytest.approx(0.16)
    fid = fc["forecast_id"]

    # CLV < created_at + 1h exits 1 cleanly without traceback.
    q_early = _write_quote("q_early.json", 0.48, 0.52, 0.50, "2026-08-12T12:30:00Z")
    assert cli.main(["prediction-lab", "snapshot", "--lab-db", str(lab_db), "--quotes-file", str(q_early), "--json"]) == 0
    sid_early = json.loads(capsys.readouterr().out)["snapshot_ids"][0]
    assert cli.main(["prediction-lab", "clv", "--lab-db", str(lab_db), "--forecast-id", str(fid), "--ref-snapshot-id", str(sid_early), "--horizon-hours", "1"]) == 1
    err = capsys.readouterr().err
    assert "error:" in err and "Traceback" not in err

    # Valid +2h snapshot -> 1h CLV, resolution, JSON & Markdown scorecards.
    q1 = _write_quote("q1.json", 0.52, 0.56, 0.54, "2026-08-12T14:05:00Z")
    assert cli.main(["prediction-lab", "snapshot", "--lab-db", str(lab_db), "--quotes-file", str(q1), "--json"]) == 0
    sid1 = json.loads(capsys.readouterr().out)["snapshot_ids"][0]
    assert cli.main(["prediction-lab", "clv", "--lab-db", str(lab_db), "--forecast-id", str(fid), "--ref-snapshot-id", str(sid1), "--horizon-hours", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["clv_vs_mid"] == pytest.approx(0.10)

    assert cli.main([
        "prediction-lab", "resolve", "--lab-db", str(lab_db), "--venue", "kalshi",
        "--market-id", "FED-26SEP-CUT", "--outcome", "1",
        "--resolved-at", "2026-09-16T18:30:00Z", "--source", "official", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == 1

    assert cli.main(["prediction-lab", "score", "--lab-db", str(lab_db), "--venue", "all", "--json"]) == 0
    score = json.loads(capsys.readouterr().out)
    assert score["counts"]["resolved_forecasts"] == 1 and score["counts"]["clv_1h"] == 1
    assert score["probability_scoring"]["brier_score"] == pytest.approx((0.62 - 1.0) ** 2)

    assert cli.main(["prediction-lab", "score", "--lab-db", str(lab_db), "--venue", "kalshi"]) == 0
    assert "# Prediction Lab Scorecard" in capsys.readouterr().out

    # Pre-observation forecast and Tier-1 generation.sqlite3 isolation both fail closed.
    assert cli.main([
        "prediction-lab", "forecast", "--lab-db", str(lab_db), "--snapshot-id", str(sid0),
        "--model-id", "gemini-4-neon", "--side", "no", "--p-model", "0.40",
        "--created-at", "2026-08-12T11:59:00Z",
    ]) == 1
    assert "error:" in capsys.readouterr().err
    assert cli.main(["prediction-lab", "snapshot", "--lab-db", str(tmp_path / GENERATION_DB_FILENAME), "--quotes-file", str(q0)]) == 1
    assert "error:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# CLI: run (8-book isolated layout, stdout=0) & tampered config SHA diagnostics
# ---------------------------------------------------------------------------


def test_cli_run_uses_8_book_isolated_layout_and_preserves_zero_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _start_isolated_repo(tmp_path, monkeypatch, capsys)
    try:
        seen_counts: list[int] = []

        class FakeRunner:
            def __init__(self, cohort_configs, config, *, generation_id, generation_commit, state_dir=None):
                seen_counts.append(len(cohort_configs))
                assert config.cohort_layout == "isolated"
                assert all(c.name != "iso_pull_formula" for c in cohort_configs)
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
        assert rc == 0 and cap.out == "", cap.err
        assert seen_counts == [8]

        # Idempotent re-run sees 8/8 isolated cohorts complete and emits 0 stdout.
        rc2 = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"])
        cap2 = capsys.readouterr()
        assert rc2 == 0 and cap2.out == "", cap2.err
        assert seen_counts == [8]

        assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
        status_out = json.loads(capsys.readouterr().out)
        assert status_out["generations"][0]["total_sessions"] == 1
        assert status_out["generations"][0]["consecutive_valid_sessions"] == 1
        assert "diagnostics" not in status_out["generations"][0]

        rep_json = repo / "docs" / "reports" / "2026-10-14-gen_001-operational-report.json"
        rep = json.loads(rep_json.read_text(encoding="utf-8"))
        assert len(rep["cohorts"]) == 8 and rep["outcome"] == "clean"
    finally:
        _cleanup_cli_log_handlers()


def test_cli_report_and_status_emit_frozen_profile_invalid_on_tampered_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _start_isolated_repo(tmp_path, monkeypatch, capsys)
    try:
        gen = GenerationManager(repo).get_generation("gen_001")
        assert gen is not None and gen.config_file
        state_dir = Path(gen.state_dir)
        iso_cfg = GenerationConfig(cohort_layout="isolated", isolated_horizon="3m")
        _seed_complete_cohorts(
            state_dir,
            gen_id="gen_001",
            session="2026-10-14",
            cohorts=build_cohorts_for_config(iso_cfg, state_dir),
        )
        # Tamper with frozen generation-config.json so SHA-256 no longer matches manifest.json
        cfg_path = Path(gen.config_file)
        cfg_path.write_bytes(cfg_path.read_bytes() + b" ")

        assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
        st = json.loads(capsys.readouterr().out)["generations"][0]
        assert {"code": "frozen_profile_invalid"} in st["diagnostics"]

        assert cli.main(["status", "--repo-root", str(repo)]) == 0
        assert "frozen_profile_invalid" in capsys.readouterr().out

        out_dir = tmp_path / "reports"
        # Both explicit --date and inferred latest session emit diagnostic report instead of crashing.
        for extra in (["--date", "2026-10-14"], []):
            assert cli.main(["report", "--repo-root", str(repo), "--output-dir", str(out_dir), *extra]) == 0
            capsys.readouterr()
            rep = json.loads((out_dir / "2026-10-14-gen_001-operational-report.json").read_text(encoding="utf-8"))
            assert {"code": "frozen_profile_invalid"} in rep["diagnostics"]
    finally:
        _cleanup_cli_log_handlers()


# ---------------------------------------------------------------------------
# DailyRunner: cap_normalized deferred flow, health re-persistence, Phase 3
# ---------------------------------------------------------------------------


def test_daily_pipeline_cap_normalized_defers_budget_and_enforces_causal_caps(
    tmp_path: Path,
) -> None:
    tickers, contracts = _sample_verified_contracts(4, [200e6, 40e6, 30e6, 20e6])
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(
            scoring_mode="cap_normalized",
            min_award_amount=10_000_000.0,
            min_award_to_mcap=0.005,
            full_score_ratio=0.05,
        ),
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")

    class CausalProfileSource:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, req_tickers: list[str]) -> dict[str, Any]:
            assert set(tickers) <= set(req_tickers)
            return {
                "profiles": {
                    tickers[0]: {"market_cap": 200e9, "sector": "Industrials", "as_of_date": "2026-08-11"},
                    tickers[1]: {"market_cap": 1e9, "sector": "Industrials", "as_of_date": "2026-08-11"},
                    tickers[2]: {"market_cap": 600e6, "sector": "Industrials", "as_of_date": "2026-08-12"},
                    tickers[3]: {"market_cap": 250e6, "sector": "Industrials"},
                }
            }

        def fetch_short_interest(self, _tickers: list[str]) -> dict[str, Any]:
            return {}

        def fetch(self, _params: dict[str, Any]) -> dict[str, Any]:
            return {"factors": {}}

    strat = GovtContractsStrategy()
    runner, state = _seed_runner(
        tmp_path / "live", [cohort], cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: CausalProfileSource() if n == "enrichment" else None),
        strategies=[strat], processed_at=session_close(SESSION),
    )
    try:
        sigs, regime, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m"
        )
        assert len(sigs) == 4
        assert health[0].status == "signals" and health[0].evidence.get("cap_normalization_deferred") is True
        state.horizon_signals["3m"] = (sigs, regime, health)
        runner._prefetch_and_apply_govt_cap_normalization(state)
        final_sigs, _final_regime, final_health = state.horizon_signals["3m"]
        assert {s["ticker"] for s in final_sigs} == set(tickers[1:])
        assert all(not s["journal_only"] and s["metadata"]["cap_norm_status"] == "scored" for s in final_sigs)
        assert final_health[0].evidence["cap_normalization_deferred"] is False
        assert final_health[0].evidence["admission_manifest"]["budget"] == 3
        assert runner._persist_horizon_health(final_health, SESSION, runner._policy_id_for_horizon("3m"))
        runner._stage_daily_results(state)
        persisted = runner._metric_store.read_strategy_health(state.epoch_id, session=SESSION)
        assert len(persisted) == 1 and persisted[0].status == "signals"
        assert persisted[0].evidence["cap_normalization_deferred"] is False
        assert persisted[0].evidence["admission_manifest"]["budget"] == 3
    finally:
        runner.close()

    # Historical replay: undated & future-dated caps fail closed and mark strategy_health data_failure.
    class LookaheadProfileSource(CausalProfileSource):
        def fetch_profiles(self, _req_tickers: list[str]) -> dict[str, Any]:
            return {
                "profiles": {
                    tickers[1]: {"market_cap": 1e9, "sector": "Industrials"},
                    tickers[2]: {"market_cap": 600e6, "sector": "Industrials", "as_of_date": "2026-08-13"},
                    tickers[3]: {"market_cap": 250e6, "sector": "Industrials", "as_of_date": "2026-08-11"},
                }
            }

    runner_h, state_h = _seed_runner(
        tmp_path / "hist", [cohort], cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: LookaheadProfileSource() if n == "enrichment" else None),
        strategies=[strat], processed_at=datetime(2026, 8, 17, 21, 0, tzinfo=timezone.utc),
    )
    try:
        sigs_h, regime_h, health_h = runner_h._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts[1:]}}}, SESSION.isoformat(), "3m"
        )
        state_h.horizon_signals["3m"] = (sigs_h, regime_h, health_h)
        runner_h._prefetch_and_apply_govt_cap_normalization(state_h)
        assert runner_h._persist_horizon_health(
            state_h.horizon_signals["3m"][2], SESSION, runner_h._policy_id_for_horizon("3m")
        )
        runner_h._stage_daily_results(state_h)
        by_tkr = {s["ticker"]: s for s in state_h.horizon_signals["3m"][0]}
        assert by_tkr[tickers[3]]["journal_only"] is False
        for rejected in (tickers[1], tickers[2]):
            assert by_tkr[rejected]["journal_only"] is True and by_tkr[rejected]["score"] == 0.0
        persisted_h = runner_h._metric_store.read_strategy_health(state_h.epoch_id, session=SESSION)
        assert persisted_h[0].status == "data_failure"
        assert persisted_h[0].evidence["non_actionable_reasons"] == ["missing_market_cap"]
        assert persisted_h[0].evidence["actionable_candidate_count"] == 1
    finally:
        runner_h.close()


def test_cap_normalized_finalizes_deferred_health_before_persist_and_enforces_immutability(
    tmp_path: Path,
) -> None:
    tickers, contracts = _sample_verified_contracts(2, [25e6, 15e6])
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    runner, state = _seed_runner(
        tmp_path, [cohort], cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda _n: None),
        strategies=[GovtContractsStrategy()],
        processed_at=session_close(SESSION),
    )
    try:
        # Raw SQL UPDATE bypass is removed; strategy_health is strictly append-only.
        assert not hasattr(runner, "_update_deferred_strategy_health")
        assert not hasattr(runner, "_apply_deferred_govt_cap_normalization")

        sigs, regime, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m"
        )
        assert health[0].status == "signals" and health[0].evidence["cap_normalization_deferred"] is True

        state.horizon_signals["3m"] = (sigs, regime, health)
        runner._prefetch_and_apply_govt_cap_normalization(state)
        final_health = state.horizon_signals["3m"][2]
        assert runner._persist_horizon_health(final_health, SESSION, runner._policy_id_for_horizon("3m"))
        runner._stage_daily_results(state)

        after = runner._metric_store.read_strategy_health(state.epoch_id, session=SESSION)[0]
        assert after.status == "data_failure"
        assert after.evidence["cap_normalization_deferred"] is False
        assert after.evidence["non_actionable_reasons"] == ["missing_market_cap"]
        assert after.evidence["actionable_candidate_count"] == 0
        assert after.evidence["admission_manifest"]["budget"] == 3

        rep = build_operational_report(
            tmp_path, "gen_hook", SESSION.isoformat(),
            state_dir=tmp_path / "state", expected_cohorts=("c_3m_100k",),
        )
        assert rep["outcome"] == "degraded"
        assert rep["input_coverage_valid"] is False

        # Once persisted, immutability is strictly enforced by MetricStore.
        with pytest.raises(ValueError, match="immutable health_id"):
            runner._metric_store.save_strategy_health(health[0])
    finally:
        runner.close()


def test_cap_normalized_prefetches_and_prunes_before_phase3_without_double_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tickers, contracts = _sample_verified_contracts(4, [200e6, 150e6, 30e6, 20e6])
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    fetch_calls: list[list[str]] = []

    class TrackingProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, req: list[str]) -> dict[str, Any]:
            fetch_calls.append(list(req))
            return {
                "profiles": {
                    tickers[0]: {"market_cap": 500e9, "sector": "Industrials", "as_of_date": "2026-08-12"},  # drop
                    tickers[1]: {"market_cap": 500e9, "sector": "Industrials", "as_of_date": "2026-08-12"},  # drop
                    tickers[2]: {"market_cap": 500e6, "sector": "Industrials", "as_of_date": "2026-08-12"},  # keep
                    tickers[3]: {"market_cap": 400e6, "sector": "Industrials", "as_of_date": "2026-08-12"},  # keep
                }
            }

        def fetch_short_interest(self, _req: list[str]) -> dict[str, Any]:
            return {}

        def fetch(self, _params: dict[str, Any]) -> dict[str, Any]:
            return {"factors": {}}

    runner, state = _seed_runner(
        tmp_path, [cohort], cfg, {}, tickers[2:],
        registry=SimpleNamespace(get=lambda n: TrackingProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()],
        processed_at=session_close(SESSION),
    )
    try:
        monkeypatch.setattr(
            runner.data_acquisition,
            "fetch_all_data",
            lambda *_a, **_kw: {"usaspending": {"data": {"contracts": contracts}}},
        )
        assert runner._run_horizon_screening(state) is None
        # Sub-threshold mega-caps dropped BEFORE Phase 3 & before persisting strategy_health!
        surviving = {s["ticker"] for s in state.horizon_signals["3m"][0]}
        assert surviving == set(tickers[2:])
        assert len(fetch_calls) == 1
        # Stage uses cached prefetched profiles -> zero second fetch_profiles HTTP call!
        runner._stage_daily_results(state)
        assert len(fetch_calls) == 1
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# DailyRunner & registry: opt-in prediction_markets enrichment
# ---------------------------------------------------------------------------


def test_default_matrix_skips_prediction_markets_and_preserves_push_prompt_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aapl = _signal_dict(ticker="AAPL", strategy="earnings_call", direction="long", score=0.45, llm_conviction=0.45)
    msft = _signal_dict(ticker="MSFT", strategy="earnings_call", direction="long", score=0.80, llm_conviction=0.80)
    pm_calls: list[dict[str, Any]] = []

    class CountingPM:
        def is_available(self) -> bool:
            return True

        def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
            pm_calls.append(dict(params))
            return {"by_ticker": {}, "macro": [], "meta": {"rejected_count": 0, "venues": []}}

    cfg = GenerationConfig(cohort_layout="matrix", prediction_market_enrichment=False)
    baseline_prompt = PortfolioCommittee(cfg, enabled=False)._build_prompt(
        [aapl, msft], {"overall_regime": "normal"}, {}, [], enrichment={}, horizon="3m"
    )
    baseline_sha = request_receipt(
        model="gemini-4-neon", role="committee", effort="high", max_tokens=4096,
        temperature=0.0, system="s", prompt=baseline_prompt,
    )["prompt_sha256"]

    seen_enrichments: list[dict[str, Any]] = []

    def _capture(self, *, horizon, signals, regime=None, enrichment=None, model_coverage=None):
        seen_enrichments.append(dict(enrichment or {}))
        if horizon == "3m":
            prompt = self._build_prompt(signals, regime or {}, {}, [], enrichment=enrichment, horizon=horizon)
            sha = request_receipt(
                model="gemini-4-neon", role="committee", effort="high", max_tokens=4096,
                temperature=0.0, system="s", prompt=prompt,
            )["prompt_sha256"]
            assert sha == baseline_sha
        return []

    monkeypatch.setattr(PortfolioCommittee, "synthesize_horizon", _capture)
    h_sigs = {h: ([dict(aapl), dict(msft)], {"overall_regime": "normal"}, []) for h in ("30d", "3m", "6m", "1y")}
    runner, state = _seed_runner(
        tmp_path, build_cohorts_for_config(cfg, tmp_path / "m"), cfg, h_sigs, ["AAPL", "MSFT"],
        registry=SimpleNamespace(get=lambda n: CountingPM() if n == "prediction_markets" else None),
    )
    try:
        runner._stage_daily_results(state)
    finally:
        runner.close()
    assert pm_calls == []
    assert all("prediction_markets" not in e and "pull_evidence" not in e for e in seen_enrichments)


def test_prediction_markets_enrichment_passes_observed_at_and_handles_outages(
    tmp_path: Path,
) -> None:
    # Nested autoresearch mapping unwrap in build_default_registry
    nested_reg = build_default_registry({"autoresearch": {"prediction_market_enrichment": True}})
    assert nested_reg.get("prediction_markets").enabled is True  # type: ignore[union-attr]
    assert build_default_registry({"autoresearch": None}).get("prediction_markets").enabled is False  # type: ignore[union-attr]
    with pytest.raises(ValueError, match="bool"):
        build_default_registry({"autoresearch": {"prediction_market_enrichment": "yes"}})

    sig = _signal_dict(ticker="AAPL", strategy="earnings_call", direction="long", score=0.80, llm_conviction=0.80)
    processed = datetime(2026, 8, 12, 20, 15, 30, 123456, tzinfo=timezone.utc)
    expected_obs = format_utc_iso(processed)

    # 1) Live-transport stub with explicit observed_at
    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if "kalshi" in str(request.url):
            return httpx.Response(200, json={"markets": [{
                "ticker": "KXFED-26SEP", "title": "Fed cut",
                "yes_bid": 44, "yes_ask": 48, "status": "open", "close_time": "2026-09-16T18:00:00Z",
            }]})
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(_mock_transport)) as pm_client:
        pm_source = PredictionMarketsSource(enabled=True, client=pm_client)
        cfg_on = GenerationConfig(prediction_market_enrichment=True)
        runner_on, _ = _seed_runner(
            tmp_path / "ok", [build_cohorts_for_config(cfg_on, tmp_path / "ok")[0]], cfg_on, {}, ["AAPL"],
            registry=SimpleNamespace(get=lambda n: pm_source if n == "prediction_markets" else None),
        )
        try:
            enr = runner_on._fetch_enrichment([sig], observed_at=processed)
            assert {"by_ticker", "macro", "meta"} <= set(enr["prediction_markets"])
            assert "kalshi" in enr["prediction_markets"]["meta"]["venues"]
        finally:
            runner_on.close()

    # 2) Partial venue outage via top-level "errors" and via meta["errors"], plus observed_at forwarding in _stage_daily_results
    seen_params: list[dict[str, Any]] = []

    class StubPM:
        def __init__(self, payload: dict[str, Any] | Exception) -> None:
            self._payload = payload

        def is_available(self) -> bool:
            return True

        def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
            seen_params.append(dict(params))
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload

    class HealthyEnrichment:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _t: list[str]) -> dict[str, Any]:
            return {"profiles": {"AAPL": {"market_cap": 3e12, "sector": "Technology"}}}

        def fetch_short_interest(self, _t: list[str]) -> dict[str, Any]:
            return {}

        def fetch(self, _p: dict[str, Any]) -> dict[str, Any]:
            return {"factors": {}}

    cases = [
        (
            "partial_top",
            {
                "by_ticker": {"AAPL": [{"venue": "kalshi", "market_id": "M1"}]},
                "macro": [],
                "meta": {"rejected_count": 0, "venues": ["kalshi", "polymarket"]},
                "errors": {"polymarket": "timeout: read timed out"},
            },
            True, "degraded", "timeout",
        ),
        (
            "partial_meta",
            {
                "by_ticker": {"AAPL": [{"venue": "kalshi", "market_id": "M1"}]},
                "macro": [],
                "meta": {"rejected_count": 0, "venues": ["kalshi", "polymarket"], "errors": {"polymarket": "http_error"}},
            },
            True, "degraded", "http_error",
        ),
        (
            "total_error_key",
            {
                "by_ticker": {}, "macro": [],
                "meta": {"rejected_count": 0, "venues": ["kalshi", "polymarket"], "errors": {"kalshi": "http_error", "polymarket": "http_error"}},
                "errors": {"kalshi": "http_error", "polymarket": "http_error"},
                "error": "all venues failed",
            },
            False, "unavailable", "http_error",
        ),
        (
            "raised_exc",
            SourceFetchError("kalshi 503", reason_code="http_error"),
            False, "unavailable", "http_error",
        ),
    ]
    for label, payload, expect_attached, expect_status, expect_reason in cases:
        cfg_c = GenerationConfig(prediction_market_enrichment=True)
        pm_stub = StubPM(payload)
        runner_c, state_c = _seed_runner(
            tmp_path / label, [build_cohorts_for_config(cfg_c, tmp_path / label)[0]], cfg_c,
            {"30d": ([dict(sig)], {"overall_regime": "normal"}, [])}, ["AAPL"],
            registry=SimpleNamespace(
                get=lambda n, s=pm_stub: s if n == "prediction_markets" else (HealthyEnrichment() if n == "enrichment" else None)
            ),
            processed_at=processed,
        )
        try:
            enr_c = runner_c._fetch_enrichment([sig], observed_at=processed)
            assert ("prediction_markets" in enr_c) is expect_attached
            assert enr_c["profiles"]["AAPL"]["sector"] == "Technology"
            assert enr_c["errors"]["prediction_markets"]["status"] == expect_status
            assert _enrichment_failures(enr_c) == [
                {"operation": "prediction_markets", "symbol": None, "reason_code": expect_reason}
            ]
            seen_params.clear()
            out_c = runner_c._stage_daily_results(state_c)
            assert seen_params[-1]["observed_at"] == expected_obs
            first = next(iter(out_c.values()))
            assert first["execution_valid"] is True and first["error"] is False
            assert {"operation": "prediction_markets", "symbol": None, "reason_code": expect_reason} in first["committee_decision_status"]["enrichment_failures"]
        finally:
            runner_c.close()


# ---------------------------------------------------------------------------
# Round 2 regressions (#68 Bugs #1, #2, #3, #4, #5)
# ---------------------------------------------------------------------------


def test_rebuild_deferred_govt_health_preserves_model_deadline_exhausted_and_coverage(
    tmp_path: Path,
) -> None:
    tickers, contracts = _sample_verified_contracts(1, [20e6])
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(
            scoring_mode="cap_normalized",
            min_award_amount=1_000_000.0,
            min_award_to_mcap=0.005,
            full_score_ratio=0.05,
        ),
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")

    for label, mcap, expect_kept in (
        ("filtered_empty", 500e9, 0),   # ratio 4e-5 < 0.005 -> pop=[]
        ("surviving_kept", 500e6, 1),   # ratio 0.04 >= 0.005 -> pop=[cand]
    ):
        class StaticProfiles:
            def is_available(self) -> bool:
                return True

            def fetch_profiles(self, _req: list[str], cap: float = mcap) -> dict[str, Any]:
                return {"profiles": {tickers[0]: {"market_cap": cap, "as_of_date": SESSION.isoformat()}}}

        runner, state = _seed_runner(
            tmp_path / label, [cohort], cfg, {}, tickers,
            registry=SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None),
            strategies=[GovtContractsStrategy()],
            processed_at=session_close(SESSION),
        )
        try:
            sigs, regime, health = runner._screen_for_horizon(
                {"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m"
            )
            held_sigs, held_health = hold_incomplete_model_sample(sigs, health, incomplete=True)
            assert held_health[0].status == "data_failure"
            assert held_health[0].evidence["provider_errors"]["analysis"] == "model_deadline_exhausted"

            state.horizon_signals["3m"] = (held_sigs, regime, held_health)
            runner._prefetch_and_apply_govt_cap_normalization(state)
            final_sigs, _, final_health = state.horizon_signals["3m"]
            assert len(final_sigs) == expect_kept
            if expect_kept:
                assert final_sigs[0]["journal_only"] is True
                assert final_sigs[0]["metadata"]["non_actionable_reason"] == "model_sample_incomplete"
            rec = final_health[0]
            assert rec.status == "data_failure"
            assert rec.evidence["provider_errors"]["analysis"] == "model_deadline_exhausted"
            assert rec.evidence["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"}
            assert rec.evidence["actionable_candidate_count"] == 0
            assert rec.evidence["cap_normalization_deferred"] is False
            assert rec.evidence["admission_manifest"]["budget"] == 3
        finally:
            runner.close()

    # Direct helper check with empty population also preserves analysis + model_coverage.
    from tradingagents.strategies.modules.admission import admit_candidates
    from tradingagents.strategies.metrics.health import classify_strategy_run

    base = classify_strategy_run(
        epoch_id="ep", session=SESSION, policy_id="pol", strategy="govt_contracts",
        data_sources=("usaspending",), candidates=[], provider_errors={}, exception=None,
        admission_manifest=admit_candidates("govt_contracts", [], budget=None).admission_manifest,
    )
    _, held = hold_incomplete_model_sample([], [base], incomplete=True)
    rebuilt = _rebuild_deferred_govt_health(held[0], admit_candidates("govt_contracts", [], budget=3), {})
    assert rebuilt.status == "data_failure"
    assert rebuilt.evidence["provider_errors"] == {"analysis": "model_deadline_exhausted"}
    assert rebuilt.evidence["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"}
    assert rebuilt.evidence["cap_normalization_deferred"] is False


def test_cap_normalized_finalizes_empty_unverified_and_blocked_only_paths(
    tmp_path: Path,
) -> None:
    tickers, verified_contracts = _sample_verified_contracts(1, [25e6])
    blocked_ticker = tickers[0]
    unverified_contract = {
        "award_id": "UNV-1",
        "award_key": "KEY-UNV-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "PRIVATE CONTRACTOR LLC",
        "recipient_uei": "",
        "recipient_identity_status": "missing_native_recipient",
        "amount": 30e6,
    }
    cases = [
        ("empty", [], "legitimate_no_event", None),
        ("unverified_only", [unverified_contract], "data_failure", ["unverified_recipient_issuer"]),
        ("blocked_only", verified_contracts, "legitimate_no_event", None),
    ]
    for label, contracts, expected_status, expected_reasons in cases:
        profile_calls: list[list[str]] = []

        class CountingProfiles:
            def is_available(self) -> bool:
                return True

            def fetch_profiles(self, req: list[str]) -> dict[str, Any]:
                profile_calls.append(list(req))
                return {"profiles": {}}

        cfg = GenerationConfig(
            enabled_strategies=("govt_contracts",),
            blocked_tickers=(blocked_ticker,),
            usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
        )
        cohort = CohortConfig("c_3m_100k", str(tmp_path / label / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
        runner, state = _seed_runner(
            tmp_path / label, [cohort], cfg, {}, [],
            registry=SimpleNamespace(get=lambda n: CountingProfiles() if n == "enrichment" else None),
            strategies=[GovtContractsStrategy()],
            processed_at=session_close(SESSION),
        )
        try:
            sigs, regime, health = runner._screen_for_horizon(
                {"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m"
            )
            assert sigs == []
            assert health[0].evidence["cap_normalization_deferred"] is True
            state.horizon_signals["3m"] = (sigs, regime, health)
            runner._prefetch_and_apply_govt_cap_normalization(state)
            assert profile_calls == []
            final_health = state.horizon_signals["3m"][2]
            assert runner._persist_horizon_health(final_health, SESSION, runner._policy_id_for_horizon("3m"))
            persisted = runner._metric_store.read_strategy_health(state.epoch_id, session=SESSION)[0]
            assert persisted.status == expected_status
            assert persisted.evidence["cap_normalization_deferred"] is False
            assert persisted.evidence["admission_manifest"]["budget"] == 3
            assert persisted.evidence.get("non_actionable_reasons") == expected_reasons
            if label == "unverified_only":
                assert persisted.signal_count == 1
                assert persisted.evidence["discovered_count"] == 1
                assert persisted.evidence["admitted_count"] == 1
                assert persisted.evidence["actionable_candidate_count"] == 0
                assert state.horizon_signals["3m"][0] == []
        finally:
            runner.close()


def test_pm_error_details_parses_real_source_fetch_error_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tradingagents.strategies.data_sources.request_policy.PROVIDER_LIMITS", {})
    monkeypatch.setattr("time.sleep", lambda _s: None)
    processed = datetime(2026, 8, 12, 20, 15, 30, tzinfo=timezone.utc)
    obs_iso = "2026-08-12T20:15:30Z"
    sig = _signal_dict(ticker="AAPL", strategy="earnings_call", direction="long", score=0.6, llm_conviction=0.6)

    def _transport_for(kind: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if kind == "http_error":
                return httpx.Response(503, text="service unavailable", request=request)
            if kind == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if kind == "transport_error":
                raise httpx.ConnectError("connection refused", request=request)
            if kind == "invalid_response":
                return httpx.Response(200, content=b"not-json", request=request)
            if "kalshi" in str(request.url):
                return httpx.Response(503, text="service unavailable", request=request)
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.MockTransport(handler)

    for kind, expected_reason in (
        ("http_error", "http_error"),
        ("timeout", "timeout"),
        ("transport_error", "transport_error"),
        ("invalid_response", "invalid_response"),
        ("mixed", "provider_error"),
    ):
        with httpx.Client(transport=_transport_for(kind)) as client:
            pm = PredictionMarketsSource(enabled=True, client=client)
            payload = pm.fetch({"method": "enrichment", "tickers": ["AAPL"], "observed_at": obs_iso})
            reason, errs = _pm_error_details(payload)
            assert reason == expected_reason
            assert set(errs) == {"kalshi", "polymarket"}

            cfg = GenerationConfig(prediction_market_enrichment=True)
            runner, _state = _seed_runner(
                tmp_path / kind,
                [build_cohorts_for_config(cfg, tmp_path / kind)[0]],
                cfg,
                {},
                ["AAPL"],
                registry=SimpleNamespace(get=lambda n, src=pm: src if n == "prediction_markets" else None),
                processed_at=processed,
            )
            try:
                enr = runner._fetch_enrichment([sig], observed_at=processed)
                assert enr["errors"]["prediction_markets"]["reason_code"] == expected_reason
                assert _enrichment_failures(enr) == [
                    {"operation": "prediction_markets", "symbol": None, "reason_code": expected_reason}
                ]
            finally:
                runner.close()


def test_cli_start_and_run_reject_pull_search_mode_without_burning_gen_or_opening_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session_str = "2026-10-14"
    for label, layout, seed_complete in (
        ("incomplete_isolated", "isolated", False),
        ("complete_matrix", "matrix", True),
    ):
        case_dir = tmp_path / label
        repo = case_dir / "repo"
        _init_git_repo(repo)
        monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
        profile_path = case_dir / "pull.json"
        profile = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
        profile.update(cohort_layout=layout, isolated_horizon="3m", search_mode="pull")
        profile_path.write_text(json.dumps(profile, indent=2), encoding="utf-8")
        try:
            start_rc = cli.main(
                ["start", "pull test", "--config-file", str(profile_path), "--repo-root", str(repo)]
            )
            start_cap = capsys.readouterr()
            assert start_rc == 1
            assert start_cap.out == ""
            assert "search_mode='pull'" in start_cap.err
            assert GenerationManager(repo).list_generations() == []
        finally:
            _cleanup_cli_log_handlers()

        # Pre-existing pull generation (seeded bypassing CLI start) is still rejected by `run` before opening SQLite.
        gen = GenerationManager(repo).start_generation("pull legacy", config_file=str(profile_path))
        state_dir = Path(gen.state_dir)
        pull_cfg = GenerationConfig(cohort_layout=layout, isolated_horizon="3m", search_mode="pull")
        cohorts = build_cohorts_for_config(pull_cfg, state_dir)
        assert {c.search_mode for c in cohorts} == {"pull"}
        if seed_complete:
            _seed_complete_cohorts(state_dir, gen_id=gen.gen_id, session=session_str, cohorts=cohorts)
        else:
            GenerationDB(state_dir / GENERATION_DB_FILENAME).close()

        opened = 0
        orig_ro = GenerationDB.open_readonly
        orig_init = GenerationDB.__init__

        def spy_ro(*args: Any, **kwargs: Any) -> Any:
            nonlocal opened
            opened += 1
            return orig_ro(*args, **kwargs)

        def spy_init(self_db: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal opened
            opened += 1
            return orig_init(self_db, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(GenerationDB, "open_readonly", classmethod(lambda cls, *a, **kw: spy_ro(*a, **kw)))
            mp.setattr(GenerationDB, "__init__", spy_init)
            try:
                rc = cli.main(["run", "--repo-root", str(repo), "--date", session_str, "--no-llm"])
                captured = capsys.readouterr()
                assert rc == 1
                assert captured.out == ""
                assert "search_mode='pull'" in captured.err
                assert opened == 0
            finally:
                _cleanup_cli_log_handlers()


def test_daily_pipeline_forwards_min_award_amount_in_absolute_legacy_mode(
    tmp_path: Path,
) -> None:
    tickers, contracts = _sample_verified_contracts(2, [15e6, 30e6])
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(
            scoring_mode="absolute_legacy",
            min_award_amount=25_000_000.0,
        ),
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    runner, _state = _seed_runner(
        tmp_path, [cohort], cfg, {}, tickers,
        strategies=[GovtContractsStrategy()],
        processed_at=session_close(SESSION),
    )
    try:
        sigs, _regime, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m"
        )
        assert [s["ticker"] for s in sigs] == [tickers[1]]
        assert health[0].status == "signals"
        assert "cap_normalization_deferred" not in health[0].evidence
    finally:
        runner.close()


# ---------------------------------------------------------------------------
# Round 3 regressions (#84 P2 #3 & P2 #4)
# ---------------------------------------------------------------------------


def test_cap_normalized_preserves_strategy_defect_on_concurrent_deadline_and_uses_real_budget(
    tmp_path: Path,
) -> None:
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")

    class BoomGovt(GovtContractsStrategy):
        def screen(self, data: dict, date: str, params: dict):
            raise RuntimeError("crosswalk boom")

    runner, state = _seed_runner(
        tmp_path / "boom", [cohort], cfg, {}, [],
        registry=SimpleNamespace(get=lambda _n: None),
        strategies=[BoomGovt()],
        processed_at=session_close(SESSION),
    )
    try:
        sigs, regime, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": []}}}, SESSION.isoformat(), "3m"
        )
        assert health[0].status == "strategy_defect"
        assert health[0].evidence["error_type"] == "RuntimeError"
        assert health[0].evidence["error"] == "crosswalk boom"
        assert "cap_normalization_deferred" not in health[0].evidence

        held_sigs, held_health = hold_incomplete_model_sample(sigs, health, incomplete=True)
        state.horizon_signals["3m"] = (held_sigs, regime, held_health)
        runner._prefetch_and_apply_govt_cap_normalization(state)
        after = state.horizon_signals["3m"][2][0]
        assert after.evidence["error_type"] == "RuntimeError"
        assert after.evidence["error"] == "crosswalk boom"
        assert "cap_normalization_deferred" not in after.evidence
        assert "admission_manifest" not in after.evidence
    finally:
        runner.close()

    # When market_caps is already supplied, screen() applies real budget=3 and skips Phase 2 rebuild.
    tickers, contracts = _sample_verified_contracts(4, [40e6, 35e6, 30e6, 25e6])
    supplied_caps = {t: {"market_cap": 500e6, "as_of_date": SESSION.isoformat()} for t in tickers}
    profile_calls: list[list[str]] = []

    class SpyProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, req: list[str]) -> dict[str, Any]:
            profile_calls.append(list(req))
            return {"profiles": {}}

    runner_s, state_s = _seed_runner(
        tmp_path / "supplied", [cohort], cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: SpyProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()],
        processed_at=session_close(SESSION),
    )
    try:
        sigs_s, regime_s, health_s = runner_s._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts}}, "market_caps": supplied_caps},
            SESSION.isoformat(),
            "3m",
        )
        assert len(sigs_s) == 3
        assert health_s[0].evidence["admission_manifest"]["budget"] == 3
        assert "cap_normalization_deferred" not in health_s[0].evidence
        state_s.horizon_signals["3m"] = (sigs_s, regime_s, health_s)
        runner_s._prefetch_and_apply_govt_cap_normalization(state_s)
        assert profile_calls == []
        assert "cap_normalization_deferred" not in state_s.horizon_signals["3m"][2][0].evidence
    finally:
        runner_s.close()


def test_deferred_govt_health_preserves_retained_late_and_matches_legacy_unverified_counts(
    tmp_path: Path,
) -> None:
    from dataclasses import replace
    from tradingagents.strategies.metrics.health import classify_strategy_run
    from tradingagents.strategies.modules.admission import admit_candidates

    base = classify_strategy_run(
        epoch_id="ep", session=SESSION, policy_id="pol", strategy="govt_contracts",
        data_sources=("usaspending",), candidates=[], provider_errors={}, exception=None,
        admission_manifest=admit_candidates("govt_contracts", [], budget=None).admission_manifest,
    )
    with_late = replace(base, evidence={**base.evidence, "retained_late_candidates": 2, "cap_normalization_deferred": True})
    rebuilt = _rebuild_deferred_govt_health(with_late, admit_candidates("govt_contracts", [], budget=3), {})
    assert rebuilt.evidence.get("retained_late_candidates") == 2

    tickers, verified = _sample_verified_contracts(1, [30e6])
    unverified = {
        "award_id": "UNV-MIX-1",
        "award_key": "KEY-UNV-MIX-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "PRIVATE CONTRACTOR LLC",
        "recipient_uei": "",
        "recipient_identity_status": "missing_native_recipient",
        "amount": 30e6,
    }

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": {tickers[0]: {"market_cap": 500e6, "as_of_date": SESSION.isoformat()}}}

    for label, contracts, expected_tuple in (
        ("unverified_only", [unverified], (1, 1, 1, 0, "data_failure", ["unverified_recipient_issuer"], 0)),
        ("mixed", [verified[0], unverified], (2, 2, 2, 1, "data_failure", ["unverified_recipient_issuer"], 1)),
    ):
        cohort = CohortConfig("c_3m_100k", str(tmp_path / label / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
        leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
        cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))

        r_leg, _ = _seed_runner(tmp_path / label / "leg", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
        r_cap, s_cap = _seed_runner(
            tmp_path / label / "cap", [cohort], cap_cfg, {}, tickers,
            registry=SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None),
            strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
        )
        try:
            leg_sigs, _, leg_h = r_leg._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m")
            cap_sigs, cap_reg, cap_h = r_cap._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m")
            cap_h_late = [replace(cap_h[0], evidence={**cap_h[0].evidence, "retained_late_candidates": 2})]
            s_cap.horizon_signals["3m"] = (cap_sigs, cap_reg, cap_h_late)
            r_cap._prefetch_and_apply_govt_cap_normalization(s_cap)
            final_sigs, _, final_h = s_cap.horizon_signals["3m"]

            def _summary(rec: Any, sigs: list[dict[str, Any]]) -> tuple[Any, ...]:
                return (
                    rec.signal_count,
                    rec.evidence["discovered_count"],
                    rec.evidence["admitted_count"],
                    rec.evidence["actionable_candidate_count"],
                    rec.status,
                    rec.evidence.get("non_actionable_reasons"),
                    len(sigs),
                )

            assert _summary(leg_h[0], leg_sigs) == expected_tuple, label
            assert _summary(final_h[0], final_sigs) == expected_tuple, label
            assert final_h[0].evidence["retained_late_candidates"] == 2
            assert r_cap._validate_candidate_identities(s_cap) is None
        finally:
            r_leg.close()
            r_cap.close()


# ---------------------------------------------------------------------------
# Round 4 regressions (#98 P1 #1, P1 #2, Material #2)
# ---------------------------------------------------------------------------


def test_deferred_cap_norm_excludes_unverified_above_budget_without_data_failure(
    tmp_path: Path,
) -> None:
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(3, [40e6, 35e6, 30e6])
    unverified = {
        "award_id": "UNV-EXCL-1",
        "award_key": "KEY-UNV-EXCL-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "PRIVATE CONTRACTOR LLC",
        "recipient_uei": "ZZZZZZZZZZZZ",
        "recipient_identity_status": "search_recipient",
        "amount": 50e6,
    }
    contracts = [*verified, unverified]
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": dict(caps)}

    def _snapshot(rec: Any, sigs: list[dict[str, Any]]) -> tuple[Any, ...]:
        return (
            rec.status,
            rec.signal_count,
            rec.evidence["discovered_count"],
            rec.evidence["admitted_count"],
            rec.evidence["excluded_count"],
            rec.evidence.get("provider_errors"),
            rec.evidence.get("non_actionable_reasons"),
            len(sigs),
        )

    expected = ("signals", 3, 4, 3, 1, None, None, 3)
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
    cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))

    r_leg, _ = _seed_runner(tmp_path / "leg", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_inl, _ = _seed_runner(tmp_path / "inl", [cohort], cap_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_def, s_def = _seed_runner(
        tmp_path / "def", [cohort], cap_cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
    )
    try:
        leg_sigs, _, leg_h = r_leg._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m")
        inl_sigs, _, inl_h = r_inl._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}}, "market_caps": caps}, SESSION.isoformat(), "3m")
        def_sigs, def_reg, def_h = r_def._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m")
        assert def_h[0].evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"]
        s_def.horizon_signals["3m"] = (def_sigs, def_reg, def_h)
        r_def._prefetch_and_apply_govt_cap_normalization(s_def)
        fin_sigs, _, fin_h = s_def.horizon_signals["3m"]

        assert _snapshot(leg_h[0], leg_sigs) == expected
        assert _snapshot(inl_h[0], inl_sigs) == expected
        assert _snapshot(fin_h[0], fin_sigs) == expected
        assert fin_h[0].evidence["cap_normalization_deferred"] is False
    finally:
        r_leg.close()
        r_inl.close()
        r_def.close()

    # unverified_only (admitted into pop) and model_deadline_exhausted still report data_failure.
    r_unv, s_unv = _seed_runner(
        tmp_path / "unv", [cohort], cap_cfg, {}, [],
        registry=SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
    )
    r_dl, s_dl = _seed_runner(
        tmp_path / "dl", [cohort], cap_cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
    )
    try:
        u_sigs, u_reg, u_h = r_unv._screen_for_horizon({"usaspending": {"data": {"contracts": [unverified]}}}, SESSION.isoformat(), "3m")
        s_unv.horizon_signals["3m"] = (u_sigs, u_reg, u_h)
        r_unv._prefetch_and_apply_govt_cap_normalization(s_unv)
        u_fin = s_unv.horizon_signals["3m"][2][0]
        assert u_fin.status == "data_failure"
        assert u_fin.evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}
        assert u_fin.evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"]

        d_sigs, d_reg, d_h = r_dl._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m")
        d_sigs, d_h = hold_incomplete_model_sample(d_sigs, d_h, incomplete=True)
        s_dl.horizon_signals["3m"] = (d_sigs, d_reg, d_h)
        r_dl._prefetch_and_apply_govt_cap_normalization(s_dl)
        d_fin = s_dl.horizon_signals["3m"][2][0]
        assert d_fin.status == "data_failure"
        assert d_fin.evidence["provider_errors"] == {"analysis": "model_deadline_exhausted"}
        assert d_fin.evidence["actionable_candidate_count"] == 0
    finally:
        r_unv.close()
        r_dl.close()


def test_deferred_cap_norm_preserves_retained_late_signals_without_remcap_or_budget_displacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert_worktree_import()
    tickers, all_contracts = _sample_verified_contracts(4, [40e6, 20e6, 20e6, 20e6])
    ret_ticker = tickers[0]
    fresh_tickers = tickers[1:]
    fresh_contracts = all_contracts[1:]
    prev_day = (SESSION - timedelta(days=1)).isoformat()
    retained_sig = {
        "ticker": ret_ticker,
        "strategy": "govt_contracts",
        "direction": "long",
        "score": 0.80,
        "raw_signal_score": 0.80,
        "journal_only": False,
        "metadata": {
            "source": "usaspending",
            "award_id": "AWD-PREV-1",
            "award_key": "KEY-PREV-1",
            "base_obligation_date": prev_day,
            "observed_at": f"{prev_day}T21:30:00Z",
            "contract_amount": 40e6,
            "scoring_mode": "cap_normalized",
            "cap_norm_status": "scored",
            "market_cap": 1e9,
            "award_to_mcap": 0.04,
            "cap_tier": "small",
            "as_of_date": prev_day,
            "issuer_attribution": {"verified": True, "ticker": ret_ticker},
            "retained_from_signal_id": "sig-prev-1",
        },
    }

    for label, ret_today_mcap in (
        ("case_a_below_threshold", 10e9),   # ratio 0.004 < 0.005 would drop retained if re-normalized
        ("case_b_higher_score", 0.5e9),     # ratio 0.08 -> 1.0 would mutate & displace 3rd fresh
    ):
        profiles_map = {
            ret_ticker: {"market_cap": ret_today_mcap, "as_of_date": SESSION.isoformat()},
            **{t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in fresh_tickers},
        }
        for mode in ("run_horizon_screening", "direct_prefetch"):
            fetched: list[list[str]] = []

            class SpyProfiles:
                def is_available(self) -> bool:
                    return True

                def fetch_profiles(self, req: list[str], pmap: dict[str, Any] = profiles_map) -> dict[str, Any]:
                    fetched.append(list(req))
                    return {"profiles": {t: pmap[t] for t in req if t in pmap}}

            case_dir = tmp_path / label / mode
            cohort = CohortConfig("c_3m_100k", str(case_dir / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
            cfg = GenerationConfig(
                enabled_strategies=("govt_contracts",),
                usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
            )
            runner, state = _seed_runner(
                case_dir, [cohort], cfg, {}, tickers,
                registry=SimpleNamespace(get=lambda n, sp=SpyProfiles(): sp if n == "enrichment" else None),
                strategies=[GovtContractsStrategy()],
                processed_at=session_close(SESSION),
            )
            try:
                ret_copy = json.loads(json.dumps(retained_sig))
                if mode == "run_horizon_screening":
                    monkeypatch.setattr(
                        runner.data_acquisition,
                        "fetch_all_data",
                        lambda *_a, **_kw: {"usaspending": {"data": {"contracts": fresh_contracts}}},
                    )
                    monkeypatch.setattr(runner, "_pending_late_signals", lambda *_a: [ret_copy])
                    for book in runner.cohorts:
                        book.executor.validated_execution_reference_bars = lambda *_a: {}
                    assert runner._run_horizon_screening(state) is None
                else:
                    sigs, reg, health = runner._screen_for_horizon(
                        {"usaspending": {"data": {"contracts": fresh_contracts}}}, SESSION.isoformat(), "3m"
                    )
                    # Inject retained directly to exercise explicit partition inside prefetch helper.
                    from dataclasses import replace as _dc_replace
                    h_with_late = [_dc_replace(health[0], evidence={**health[0].evidence, "retained_late_candidates": 1})]
                    state.horizon_signals["3m"] = ([ret_copy, *sigs], reg, h_with_late)
                    runner._prefetch_and_apply_govt_cap_normalization(state)

                assert fetched == [sorted(fresh_tickers)], (label, mode, fetched)
                final_sigs, _, final_health = state.horizon_signals["3m"]
                by_ticker = {s["ticker"]: s for s in final_sigs}
                assert set(by_ticker) == {ret_ticker, *fresh_tickers}, (label, mode)
                assert by_ticker[ret_ticker] == retained_sig, (label, mode)
                for ft in fresh_tickers:
                    assert by_ticker[ft]["score"] == pytest.approx(0.40), (label, mode, ft)
                    assert by_ticker[ft]["journal_only"] is False
                rec = final_health[0]
                assert rec.status == "signals"
                assert rec.evidence["discovered_count"] == 3
                assert rec.evidence["admitted_count"] == 3
                assert rec.evidence["excluded_count"] == 0
                assert rec.evidence["retained_late_candidates"] == 1
                assert rec.evidence["cap_normalization_deferred"] is False
                assert runner._validate_candidate_identities(state) is None
            finally:
                runner.close()

    # Cross-horizon model_deadline_exhausted still holds both finalized deferred govt and retained late signals.
    dl_dir = tmp_path / "cross_horizon_deadline"
    cohorts = [
        CohortConfig("c_3m_100k", str(dl_dir / "c3m"), "3m", "100k", use_llm=False, committee_mode="formula"),
        CohortConfig("c_30d_100k", str(dl_dir / "c30d"), "30d", "100k", use_llm=False, committee_mode="formula"),
    ]
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
    )

    class OkProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, req: list[str]) -> dict[str, Any]:
            return {"profiles": {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in req}}

    runner, state = _seed_runner(
        dl_dir, cohorts, cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: OkProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()],
        processed_at=session_close(SESSION),
    )
    try:
        orig_screen = runner._screen_for_horizon

        def _screen_with_30d_timeout(data: dict[str, Any], dt: str, horizon: str):
            sigs, reg, h = orig_screen(data, dt, horizon)
            if horizon == "30d":
                sigs, h = hold_incomplete_model_sample(sigs, h, incomplete=True)
            return sigs, reg, h

        monkeypatch.setattr(
            runner.data_acquisition,
            "fetch_all_data",
            lambda *_a, **_kw: {"usaspending": {"data": {"contracts": fresh_contracts[:1]}}},
        )
        monkeypatch.setattr(runner, "_screen_for_horizon", _screen_with_30d_timeout)
        monkeypatch.setattr(
            runner,
            "_pending_late_signals",
            lambda book, *_a: [json.loads(json.dumps(retained_sig))] if book.config.horizon == "3m" else [],
        )
        for book in runner.cohorts:
            book.executor.validated_execution_reference_bars = lambda *_a: {}
        assert runner._run_horizon_screening(state) is None
        assert state.model_coverage == {"complete": False, "reason": "model_deadline_exhausted"}
        sigs_3m, _, health_3m = state.horizon_signals["3m"]
        assert {s["ticker"] for s in sigs_3m} == {ret_ticker, fresh_tickers[0]}
        assert all(s["journal_only"] is True for s in sigs_3m)
        assert all(s["metadata"]["analysis_failure_reason"] == "model_deadline_exhausted" for s in sigs_3m)
        assert health_3m[0].status == "data_failure"
        assert health_3m[0].evidence["provider_errors"]["analysis"] == "model_deadline_exhausted"
        assert health_3m[0].evidence["actionable_candidate_count"] == 0
        assert health_3m[0].evidence["cap_normalization_deferred"] is False
        assert health_3m[0].evidence["retained_late_candidates"] == 1
    finally:
        runner.close()


def test_pm_error_details_invalid_dict_shape_and_multi_entry_same_venue(tmp_path: Path) -> None:
    assert_worktree_import()
    for bad in ("not-a-dict", None, {}, {"unexpected": 1}, {"by_ticker": {}, "macro": []}, {"unexpected": 1, "errors": []}):
        assert _pm_error_details(bad) == ("invalid_response", {}), bad

    assert _pm_error_details({"error": "service down"}) == ("provider_error", {})

    mixed_bracket = {
        "errors": [
            {"venue": "polymarket", "error": "a [timeout]"},
            {"venue": "polymarket", "error": "b [http_error]"},
        ]
    }
    assert _pm_error_details(mixed_bracket) == (
        "provider_error",
        {"polymarket": "a [timeout]; b [http_error]"},
    )

    mixed_prefix = {
        "errors": [
            {"venue": "polymarket", "error": "timeout: first"},
            {"venue": "polymarket", "error": "http_error: second"},
        ]
    }
    assert _pm_error_details(mixed_prefix) == (
        "provider_error",
        {"polymarket": "timeout: first; http_error: second"},
    )

    same_reason = {
        "errors": [
            {"venue": "polymarket", "error": "a [timeout]"},
            {"venue": "polymarket", "error": "b [timeout]"},
        ]
    }
    assert _pm_error_details(same_reason) == (
        "timeout",
        {"polymarket": "a [timeout]; b [timeout]"},
    )

    sig = _signal_dict(ticker="AAPL", strategy="earnings_call", direction="long", score=0.6, llm_conviction=0.6)
    processed = datetime(2026, 8, 12, 20, 15, 30, tzinfo=timezone.utc)
    for label, payload, exp_status, exp_reason, exp_venues in (
        ("malformed_dict", {"unexpected": 1}, "unavailable", "invalid_response", None),
        ("non_dict", "bad-payload", "unavailable", "invalid_response", None),
        (
            "same_venue_mixed_list",
            {
                "by_ticker": {},
                "macro": [],
                "meta": {"venues": ["polymarket"]},
                "errors": mixed_bracket["errors"],
            },
            "unavailable",
            "provider_error",
            {"polymarket": "a [timeout]; b [http_error]"},
        ),
    ):
        stub = SimpleNamespace(is_available=lambda: True, fetch=lambda _p, pl=payload: pl)
        cfg = GenerationConfig(prediction_market_enrichment=True)
        runner, _ = _seed_runner(
            tmp_path / label,
            [build_cohorts_for_config(cfg, tmp_path / label)[0]],
            cfg,
            {},
            ["AAPL"],
            registry=SimpleNamespace(get=lambda n, s=stub: s if n == "prediction_markets" else None),
            processed_at=processed,
        )
        try:
            enr = runner._fetch_enrichment([sig], observed_at=processed)
            pm_err = enr["errors"]["prediction_markets"]
            assert pm_err["status"] == exp_status, label
            assert pm_err["reason_code"] == exp_reason, label
            assert pm_err.get("venues") == exp_venues, label
            assert _enrichment_failures(enr) == [
                {"operation": "prediction_markets", "symbol": None, "reason_code": exp_reason}
            ], label
        finally:
            runner.close()


def test_govt_contracts_verified_no_listed_target_is_not_data_failure(
    tmp_path: Path,
) -> None:
    """Reviewed private contractors (verified_no_listed_target) must not trigger data_failure."""
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    private_award = {
        "award_id": "PRIV-REV-1",
        "award_key": "KEY-PRIV-REV-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "REVIEWED PRIVATE ENTITY",
        "recipient_uei": "SQLVDBFQ4SD8",
        "recipient_identity_status": "native_award_verified",
        "amount": 95e6,
    }
    unverified_award = {
        **private_award,
        "award_id": "UNV-1",
        "award_key": "KEY-UNV-1",
        "recipient_name": "UNKNOWN LLC",
        "recipient_uei": "ZZZZZZZZZZZZ",
    }
    complete_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {"complete": True, "lookup_failures": 0, "unresolved": 0},
    }
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": dict(caps)}

    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
    cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))

    # 1. absolute_legacy: listed + reviewed private -> healthy 'signals' (actionable=1)
    r_mix, _ = _seed_runner(tmp_path / "mix", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    # 2. absolute_legacy: reviewed private only -> healthy 'signals' (actionable=0)
    r_priv, _ = _seed_runner(tmp_path / "priv", [cohort], leg_cfg, {}, [], strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    # 3. cap_normalized deferred: listed + reviewed private -> healthy 'signals' after finalization
    r_cap, s_cap = _seed_runner(
        tmp_path / "cap", [cohort], cap_cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
    )
    # 4. unverified_recipient_issuer with complete_cov (unresolved==0 contradiction) -> fails closed
    r_unv, _ = _seed_runner(tmp_path / "unv", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    # 5. issuer_attribution lookup_failures > 0 -> fails closed
    r_inc, _ = _seed_runner(tmp_path / "inc", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    try:
        _, _, h_mix = r_mix._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, private_award]}, "coverage": complete_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_mix[0].status == "signals"
        assert "provider_errors" not in h_mix[0].evidence
        assert h_mix[0].evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
        assert h_mix[0].evidence["actionable_candidate_count"] == 1

        _, _, h_priv = r_priv._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [private_award]}, "coverage": complete_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_priv[0].status == "signals"
        assert "provider_errors" not in h_priv[0].evidence
        assert h_priv[0].evidence["actionable_candidate_count"] == 0

        cap_sigs, cap_reg, cap_h = r_cap._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, private_award]}, "coverage": complete_cov}},
            SESSION.isoformat(), "3m",
        )
        assert cap_h[0].status == "signals"
        s_cap.horizon_signals["3m"] = (cap_sigs, cap_reg, cap_h)
        r_cap._prefetch_and_apply_govt_cap_normalization(s_cap)
        fin_h = s_cap.horizon_signals["3m"][2][0]
        assert fin_h.status == "signals"
        assert "provider_errors" not in fin_h.evidence
        assert fin_h.evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
        assert fin_h.evidence["actionable_candidate_count"] == 1

        _, _, h_unv = r_unv._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, unverified_award]}, "coverage": complete_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_unv[0].status == "data_failure"
        assert h_unv[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}

        bad_cov = {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 1}}
        _, _, h_inc = r_inc._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, private_award]}, "coverage": bad_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_inc[0].status == "data_failure"
        assert h_inc[0].evidence["provider_errors"]["analysis"] == "required_evidence_unavailable"
    finally:
        for r in (r_mix, r_priv, r_cap, r_unv, r_inc):
            r.close()


@pytest.mark.parametrize(
    "label,mutate",
    [
        ("non_empty_ticker", lambda c: setattr(c, "ticker", "FAKE")),
        ("not_journal_only", lambda c: setattr(c, "journal_only", False)),
        ("wrong_source", lambda c: c.metadata.__setitem__("source", "other")),
        ("analysis_failure_reason", lambda c: c.metadata.__setitem__("analysis_failure_reason", "timeout")),
        ("unresolved_attr", lambda c: c.metadata["issuer_attribution"].__setitem__("resolved", False)),
        ("verified_true", lambda c: c.metadata["issuer_attribution"].__setitem__("verified", True)),
        ("wrong_attr_status", lambda c: c.metadata["issuer_attribution"].__setitem__("status", "unresolved")),
        ("empty_crosswalk_version", lambda c: c.metadata["issuer_attribution"].__setitem__("crosswalk_version", "")),
        ("recipient_identity_lookup_failed", lambda c: c.metadata.__setitem__("recipient_identity_status", "lookup_failed")),
        ("recipient_identity_lookup_skipped", lambda c: c.metadata.__setitem__("recipient_identity_status", "lookup_skipped")),
    ],
)
def test_tampered_verified_no_listed_target_fails_closed(tmp_path: Path, label: str, mutate: Any) -> None:
    """Any malformed/tampered verified_no_listed_target metadata must stay data_failure."""
    assert_worktree_import()
    from tradingagents.strategies.modules.base import Candidate

    class StubGovt:
        name = "govt_contracts"
        data_sources = ("usaspending",)

        def get_default_params(self, horizon: str = "3m") -> dict[str, Any]:
            return {}

        def screen(self, _data: Any, trading_date: str, _params: Any) -> list[Candidate]:
            cand = Candidate(
                ticker="",
                date=trading_date,
                direction="long",
                score=0.2,
                journal_only=True,
                metadata={
                    "source": "usaspending",
                    "non_actionable_reason": "verified_no_listed_target",
                    "issuer_attribution": {
                        "status": "verified_no_listed_target",
                        "resolved": True,
                        "verified": False,
                        "reason": "verified_no_listed_target",
                        "crosswalk_version": "reviewed_2026-10-22",
                    },
                },
            )
            mutate(cand)
            return [cand]

    cohort = CohortConfig("c_3m_100k", str(tmp_path / label), "3m", "100k", use_llm=False, committee_mode="formula")
    cfg = GenerationConfig(enabled_strategies=("govt_contracts",))
    runner, _ = _seed_runner(tmp_path / label, [cohort], cfg, {}, [], strategies=[StubGovt()], processed_at=session_close(SESSION))
    valid_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {"complete": True, "lookup_failures": 0, "unresolved": 0},
    }
    try:
        _, _, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": []}, "coverage": valid_cov}},
            SESSION.isoformat(), "3m",
        )
        assert health[0].status == "data_failure", label
        assert health[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label
    finally:
        runner.close()


def test_govt_contracts_partial_crosswalk_unresolved_does_not_degrade_verified_no_listed_target(
    tmp_path: Path,
) -> None:
    """Partial crosswalk coverage (unresolved>=1, lookup_failures=0) keeps reviewed awards healthy."""
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    priv_1 = {
        "award_id": "PRIV-REV-1",
        "award_key": "KEY-PRIV-REV-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "REVIEWED PRIVATE ENTITY 1",
        "recipient_uei": "SQLVDBFQ4SD8",
        "recipient_identity_status": "native_award_verified",
        "amount": 95e6,
    }
    priv_2 = {
        **priv_1,
        "award_id": "PRIV-REV-2",
        "award_key": "KEY-PRIV-REV-2",
        "recipient_name": "REVIEWED PRIVATE ENTITY 2",
        "recipient_uei": "DMFWBVTL9324",
        "amount": 85e6,
    }
    small_unv = {
        **priv_1,
        "award_id": "UNV-SMALL-1",
        "award_key": "KEY-UNV-SMALL-1",
        "recipient_name": "UNREVIEWED SMALL LLC",
        "recipient_uei": "ZZZZZZZZZZZZ",
        "amount": 20e6,
    }
    large_unv = {
        **small_unv,
        "award_id": "UNV-LARGE-1",
        "award_key": "KEY-UNV-LARGE-1",
        "recipient_name": "UNREVIEWED LARGE LLC",
        "amount": 120e6,
    }
    partial_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {
            "complete": False,
            "lookup_failures": 0,
            "resolved": 8,
            "unresolved": 1,
            "verified": 1,
            "verified_no_listed_target": 7,
            "crosswalk_version": "reviewed_2026-10-22",
        },
    }
    capped_partial_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {
            **partial_cov["issuer_attribution"],
            "unresolved": 3,
            "detail_lookups_performed": 2,
            "detail_lookups_skipped": 2,
            "max_detail_lookups": 2,
        },
    }
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": dict(caps)}

    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
    cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))
    enr_registry = SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None)

    r_leg, _ = _seed_runner(tmp_path / "leg", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_cap, s_cap = _seed_runner(tmp_path / "cap", [cohort], cap_cfg, {}, tickers, registry=enr_registry, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_cap_excl, s_cap_excl = _seed_runner(tmp_path / "cap_excl", [cohort], cap_cfg, {}, tickers, registry=enr_registry, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_leg_admit, _ = _seed_runner(tmp_path / "leg_admit", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_cap_admit, s_cap_admit = _seed_runner(tmp_path / "cap_admit", [cohort], cap_cfg, {}, tickers, registry=enr_registry, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_skip_leg, _ = _seed_runner(tmp_path / "skip_leg", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_skip_cap, s_skip_cap = _seed_runner(tmp_path / "skip_cap", [cohort], cap_cfg, {}, tickers, registry=enr_registry, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_cand_fail, _ = _seed_runner(tmp_path / "cand_fail", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_cand_skip, _ = _seed_runner(tmp_path / "cand_skip", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    try:
        # 1. absolute_legacy: 1 verified + 2 reviewed private admitted (1 smaller unresolved excluded by budget)
        _, _, h_leg = r_leg._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2, small_unv]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_leg[0].status == "signals"
        assert "provider_errors" not in h_leg[0].evidence
        assert h_leg[0].evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
        assert h_leg[0].evidence["actionable_candidate_count"] == 1

        # 2. cap_normalized deferred: 1 verified + 2 reviewed private -> healthy before & after finalization
        cap_sigs, cap_reg, cap_h = r_cap._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert cap_h[0].status == "signals"
        assert "provider_errors" not in cap_h[0].evidence
        s_cap.horizon_signals["3m"] = (cap_sigs, cap_reg, cap_h)
        r_cap._prefetch_and_apply_govt_cap_normalization(s_cap)
        fin_h = s_cap.horizon_signals["3m"][2][0]
        assert fin_h.status == "signals"
        assert "provider_errors" not in fin_h.evidence
        assert fin_h.evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
        assert fin_h.evidence["actionable_candidate_count"] == 1

        # 3. cap_normalized deferred: smaller unresolved is clean scope-skip pre-finalization, then excluded by budget=3
        ex_sigs, ex_reg, ex_h = r_cap_excl._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2, small_unv]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert ex_h[0].status == "signals"
        assert "provider_errors" not in ex_h[0].evidence
        assert ex_h[0].evidence["non_actionable_reasons"] == [
            "unverified_recipient_issuer",
            "verified_no_listed_target",
        ]
        assert ex_h[0].evidence["unreviewed_award_count"] == 1
        assert ex_h[0].evidence["unreviewed_award_ids"] == ["UNV-SMALL-1"]
        s_cap_excl.horizon_signals["3m"] = (ex_sigs, ex_reg, ex_h)
        r_cap_excl._prefetch_and_apply_govt_cap_normalization(s_cap_excl)
        fin_ex_h = s_cap_excl.horizon_signals["3m"][2][0]
        assert fin_ex_h.status == "signals"
        assert "provider_errors" not in fin_ex_h.evidence
        assert fin_ex_h.evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
        assert "unreviewed_award_count" not in fin_ex_h.evidence
        assert "unreviewed_award_ids" not in fin_ex_h.evidence
        assert fin_ex_h.evidence["actionable_candidate_count"] == 1

        # 4. Cleanly-fetched admitted unresolved candidate is a non-degrading scope skip in both modes
        _, _, h_leg_admit = r_leg_admit._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, large_unv]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_leg_admit[0].status == "signals"
        assert "provider_errors" not in h_leg_admit[0].evidence
        assert h_leg_admit[0].evidence["non_actionable_reasons"] == [
            "unverified_recipient_issuer",
            "verified_no_listed_target",
        ]
        assert h_leg_admit[0].evidence["actionable_candidate_count"] == 1
        assert h_leg_admit[0].evidence["unreviewed_award_count"] == 1
        assert h_leg_admit[0].evidence["unreviewed_award_ids"] == ["UNV-LARGE-1"]

        ad_sigs, ad_reg, ad_h = r_cap_admit._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, large_unv]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert ad_h[0].status == "signals"
        assert "provider_errors" not in ad_h[0].evidence
        s_cap_admit.horizon_signals["3m"] = (ad_sigs, ad_reg, ad_h)
        r_cap_admit._prefetch_and_apply_govt_cap_normalization(s_cap_admit)
        fin_ad_h = s_cap_admit.horizon_signals["3m"][2][0]
        assert fin_ad_h.status == "signals"
        assert "provider_errors" not in fin_ad_h.evidence
        assert fin_ad_h.evidence["non_actionable_reasons"] == [
            "unverified_recipient_issuer",
            "verified_no_listed_target",
        ]
        assert fin_ad_h.evidence["actionable_candidate_count"] == 1
        assert fin_ad_h.evidence["unreviewed_award_count"] == 1
        assert fin_ad_h.evidence["unreviewed_award_ids"] == ["UNV-LARGE-1"]

        # 5. Valid positive detail_lookups_skipped keeps reviewed awards healthy in both modes
        _, _, h_skip_leg = r_skip_leg._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2, small_unv]}, "coverage": capped_partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_skip_leg[0].status == "signals"
        assert "provider_errors" not in h_skip_leg[0].evidence
        assert h_skip_leg[0].evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
        assert h_skip_leg[0].evidence["actionable_candidate_count"] == 1

        sk_sigs, sk_reg, sk_h = r_skip_cap._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2]}, "coverage": capped_partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert sk_h[0].status == "signals"
        s_skip_cap.horizon_signals["3m"] = (sk_sigs, sk_reg, sk_h)
        r_skip_cap._prefetch_and_apply_govt_cap_normalization(s_skip_cap)
        fin_sk_h = s_skip_cap.horizon_signals["3m"][2][0]
        assert fin_sk_h.status == "signals"
        assert "provider_errors" not in fin_sk_h.evidence
        assert fin_sk_h.evidence["non_actionable_reasons"] == ["verified_no_listed_target"]
        assert fin_sk_h.evidence["actionable_candidate_count"] == 1

        # 6. Fail-closed: candidate with recipient_identity_status lookup_failed / lookup_skipped
        priv_failed = {**priv_1, "recipient_identity_status": "lookup_failed"}
        priv_skipped = {**priv_1, "recipient_identity_status": "lookup_skipped"}
        _, _, h_cf = r_cand_fail._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_failed]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_cf[0].status == "data_failure"
        assert h_cf[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}

        _, _, h_cs = r_cand_skip._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_skipped]}, "coverage": capped_partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_cs[0].status == "data_failure"
        assert h_cs[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}
    finally:
        for r in (
            r_leg, r_cap, r_cap_excl, r_leg_admit, r_cap_admit,
            r_skip_leg, r_skip_cap, r_cand_fail, r_cand_skip,
        ):
            r.close()


@pytest.mark.parametrize(
    "label,bad_cov",
    [
        ("missing_coverage_key", ...),
        ("null_coverage", None),
        ("non_mapping_coverage", "corrupted"),
        ("empty_coverage", {}),
        (
            "missing_window_complete",
            {"mode": "exhaustive_window", "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}},
        ),
        (
            "window_incomplete_with_complete_attr",
            {"mode": "exhaustive_window", "complete": False, "issuer_attribution": {"complete": True, "lookup_failures": 0, "unresolved": 0}},
        ),
        (
            "window_incomplete_with_partial_attr",
            {"mode": "exhaustive_window", "complete": False, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}},
        ),
        (
            "missing_issuer_attribution",
            {"mode": "exhaustive_window", "complete": True},
        ),
        (
            "non_mapping_issuer_attribution",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": "corrupted"},
        ),
        (
            "missing_attr_complete",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"lookup_failures": 0, "unresolved": 0}},
        ),
        (
            "missing_lookup_failures_when_complete",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": True, "unresolved": 0}},
        ),
        (
            "missing_unresolved_when_complete",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": True, "lookup_failures": 0}},
        ),
        (
            "lookup_failures_nonzero",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 1, "unresolved": 1}},
        ),
        (
            "lookup_failures_negative",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": -1, "unresolved": 1}},
        ),
        (
            "lookup_failures_float_zero",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0.0, "unresolved": 1}},
        ),
        (
            "lookup_failures_nan",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": float("nan"), "unresolved": 1}},
        ),
        (
            "lookup_failures_missing_when_incomplete",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "unresolved": 1}},
        ),
        (
            "lookup_failures_bool",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": False, "unresolved": 1}},
        ),
        (
            "incomplete_attr_zero_unresolved",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 0}},
        ),
        (
            "incomplete_attr_negative_unresolved",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": -1}},
        ),
        (
            "incomplete_attr_missing_unresolved",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0}},
        ),
        (
            "incomplete_attr_bool_unresolved",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": True}},
        ),
        (
            "complete_attr_nonzero_unresolved",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": True, "lookup_failures": 0, "unresolved": 1}},
        ),
        (
            "detail_lookups_skipped_negative",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": -1}},
        ),
        (
            "detail_lookups_skipped_bool_true",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": True}},
        ),
        (
            "detail_lookups_skipped_bool_false",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": False}},
        ),
        (
            "detail_lookups_skipped_float",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": 0.0}},
        ),
        (
            "detail_lookups_skipped_none",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": None}},
        ),
        (
            "detail_lookups_skipped_str",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": "2"}},
        ),
        (
            "complete_attr_nonzero_detail_lookups_skipped",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": True, "lookup_failures": 0, "unresolved": 0, "detail_lookups_skipped": 1}},
        ),
        (
            "detail_lookups_skipped_exceeds_unresolved",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": 2}},
        ),
    ],
)
def test_govt_contracts_verified_no_listed_target_coverage_fail_closed(
    tmp_path: Path, label: str, bad_cov: Any
) -> None:
    """Incomplete window, lookup failures, or missing/malformed attribution coverage must fail closed."""
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    private_award = {
        "award_id": "PRIV-REV-1",
        "award_key": "KEY-PRIV-REV-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "REVIEWED PRIVATE ENTITY",
        "recipient_uei": "SQLVDBFQ4SD8",
        "recipient_identity_status": "native_award_verified",
        "amount": 95e6,
    }
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": dict(caps)}

    cohort = CohortConfig("c_3m_100k", str(tmp_path / label), "3m", "100k", use_llm=False, committee_mode="formula")
    leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
    runner, _ = _seed_runner(tmp_path / label / "leg", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    usa_payload: dict[str, Any] = {"data": {"contracts": [*verified, private_award]}}
    if bad_cov is not ...:
        usa_payload["coverage"] = bad_cov
    try:
        _, _, health = runner._screen_for_horizon({"usaspending": usa_payload}, SESSION.isoformat(), "3m")
        assert health[0].status == "data_failure", label
        assert health[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label
    finally:
        runner.close()

    # Also prove deferred cap_normalized finalization stays fail-closed on missing/invalid coverage.
    if label in {
        "missing_coverage_key",
        "lookup_failures_nonzero",
        "window_incomplete_with_partial_attr",
        "incomplete_attr_zero_unresolved",
        "detail_lookups_skipped_negative",
        "detail_lookups_skipped_exceeds_unresolved",
    }:
        cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))
        enr_registry = SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None)
        r_cap, s_cap = _seed_runner(
            tmp_path / label / "cap", [cohort], cap_cfg, {}, tickers,
            registry=enr_registry, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
        )
        try:
            sigs, reg, cap_h = r_cap._screen_for_horizon({"usaspending": usa_payload}, SESSION.isoformat(), "3m")
            s_cap.horizon_signals["3m"] = (sigs, reg, cap_h)
            r_cap._prefetch_and_apply_govt_cap_normalization(s_cap)
            fin_h = s_cap.horizon_signals["3m"][2][0]
            assert fin_h.status == "data_failure", label
            assert fin_h.evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label
        finally:
            r_cap.close()


@pytest.mark.parametrize(
    "identity_status",
    ["native_award_verified", "search_recipient", "missing_native_recipient"],
)
def test_govt_contracts_clean_unverified_scope_skip_both_modes_and_quiet_anomaly(
    tmp_path: Path, identity_status: str
) -> None:
    """Cleanly-fetched admitted unverified awards skip without degrading and emit a quiet anomaly."""
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    unv_award = {
        "award_id": "UNV-CLEAN-1",
        "award_key": "KEY-UNV-CLEAN-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "UNREVIEWED CONTRACTOR LLC",
        "recipient_uei": "" if identity_status == "missing_native_recipient" else "ZZZZZZZZZZZZ",
        "recipient_identity_status": identity_status,
        "amount": 120e6,
    }
    cov_plain = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {
            "complete": False,
            "lookup_failures": 0,
            "resolved": 1,
            "unresolved": 1,
            "verified": 1,
            "verified_no_listed_target": 0,
            "crosswalk_version": "reviewed_2026-10-22",
        },
    }
    cov_with_valid_skip = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {
            **cov_plain["issuer_attribution"],
            "unresolved": 3,
            "detail_lookups_performed": 2,
            "detail_lookups_skipped": 2,
            "max_detail_lookups": 2,
        },
    }
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": dict(caps)}

    enr_registry = SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None)
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
    cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))

    for case_name, contracts, cov, expected_actionable in (
        ("mixed_plain", [*verified, unv_award], cov_plain, 1),
        ("unverified_only", [unv_award], cov_plain, 0),
        ("mixed_with_valid_skip", [*verified, unv_award], cov_with_valid_skip, 1),
    ):
        case_dir = tmp_path / identity_status / case_name
        r_leg, _ = _seed_runner(
            case_dir / "leg", [cohort], leg_cfg, {}, tickers,
            strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
        )
        r_cap, s_cap = _seed_runner(
            case_dir / "cap", [cohort], cap_cfg, {}, tickers,
            registry=enr_registry, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
        )
        try:
            leg_sigs, _, leg_h = r_leg._screen_for_horizon(
                {"usaspending": {"data": {"contracts": contracts}, "coverage": cov}},
                SESSION.isoformat(), "3m",
            )
            assert leg_h[0].status == "signals", (identity_status, case_name)
            assert "provider_errors" not in leg_h[0].evidence
            assert leg_h[0].evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"]
            assert leg_h[0].evidence["actionable_candidate_count"] == expected_actionable
            assert leg_h[0].evidence["unreviewed_award_count"] == 1
            assert leg_h[0].evidence["unreviewed_award_ids"] == ["UNV-CLEAN-1"]
            assert len(leg_sigs) == expected_actionable

            cap_sigs, cap_reg, cap_h = r_cap._screen_for_horizon(
                {"usaspending": {"data": {"contracts": contracts}, "coverage": cov}},
                SESSION.isoformat(), "3m",
            )
            assert cap_h[0].status == "signals"
            assert "provider_errors" not in cap_h[0].evidence
            s_cap.horizon_signals["3m"] = (cap_sigs, cap_reg, cap_h)
            r_cap._prefetch_and_apply_govt_cap_normalization(s_cap)
            fin_sigs, _, fin_h = s_cap.horizon_signals["3m"]
            assert fin_h[0].status == "signals"
            assert "provider_errors" not in fin_h[0].evidence
            assert fin_h[0].evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"]
            assert fin_h[0].evidence["actionable_candidate_count"] == expected_actionable
            assert fin_h[0].evidence["unreviewed_award_count"] == 1
            assert fin_h[0].evidence["unreviewed_award_ids"] == ["UNV-CLEAN-1"]
            assert fin_h[0].evidence["cap_normalization_deferred"] is False
            assert len(fin_sigs) == expected_actionable
        finally:
            r_leg.close()
            r_cap.close()


@pytest.mark.parametrize(
    "label,contracts_kind,cov",
    [
        (
            "lookup_failures_nonzero",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 1, "unresolved": 1}},
        ),
        (
            "candidate_lookup_failed",
            "lookup_failed",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}},
        ),
        (
            "candidate_lookup_skipped",
            "lookup_skipped",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 2, "detail_lookups_skipped": 1}},
        ),
        (
            "uei_issuer_conflict",
            "uei_conflict",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}},
        ),
        (
            "listed_vs_private_conflict",
            "listed_private_conflict",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}},
        ),
        (
            "unresolved_zero_contradiction",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": True, "lookup_failures": 0, "unresolved": 0}},
        ),
        (
            "detail_lookups_skipped_exceeds_unresolved",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": 2}},
        ),
        (
            "detail_lookups_skipped_equals_unresolved_with_clean_unv",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1, "detail_lookups_skipped": 1}},
        ),
        (
            "two_unverified_exceeds_unresolved_one",
            "two_clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}},
        ),
        ("missing_coverage", "clean_unv", ...),
        (
            "window_incomplete",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": False, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}},
        ),
        (
            "lookup_failures_bool",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": False, "unresolved": 1}},
        ),
        (
            "detail_lookups_skipped_negative",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 2, "detail_lookups_skipped": -1}},
        ),
        (
            "detail_lookups_skipped_bool",
            "clean_unv",
            {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 2, "detail_lookups_skipped": True}},
        ),
    ],
)
def test_govt_contracts_unverified_issuer_fail_closed_matrix(
    tmp_path: Path, label: str, contracts_kind: str, cov: Any
) -> None:
    """Every non-clean unverified / conflict / contradictory-coverage case must fail closed in both modes."""
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    base_unv = {
        "award_id": "UNV-FC-1",
        "award_key": "KEY-UNV-FC-1",
        "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(),
        "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": "UNREVIEWED LLC",
        "recipient_uei": "ZZZZZZZZZZZZ",
        "recipient_identity_status": "native_award_verified",
        "amount": 120e6,
    }
    if contracts_kind == "clean_unv":
        extra = [base_unv]
    elif contracts_kind == "two_clean_unv":
        extra = [base_unv, {**base_unv, "award_id": "UNV-FC-2", "award_key": "KEY-UNV-FC-2", "amount": 110e6}]
    elif contracts_kind == "lookup_failed":
        extra = [{**base_unv, "recipient_identity_status": "lookup_failed"}]
    elif contracts_kind == "lookup_skipped":
        extra = [{**base_unv, "recipient_identity_status": "lookup_skipped"}]
    elif contracts_kind == "uei_conflict":
        extra = [{**base_unv, "recipient_uei": "WZWRLY4G3PL8", "parent_recipient_uei": "ZFN2JJXBLZT3"}]
    elif contracts_kind == "listed_private_conflict":
        extra = [{**base_unv, "recipient_uei": "WZWRLY4G3PL8", "parent_recipient_uei": "SQLVDBFQ4SD8"}]
    else:
        raise AssertionError(contracts_kind)

    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": dict(caps)}

    enr_registry = SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None)
    cohort = CohortConfig("c_3m_100k", str(tmp_path / label), "3m", "100k", use_llm=False, committee_mode="formula")
    leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
    cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))
    usa_payload: dict[str, Any] = {"data": {"contracts": [*verified, *extra]}}
    if cov is not ...:
        usa_payload["coverage"] = cov

    r_leg, _ = _seed_runner(
        tmp_path / label / "leg", [cohort], leg_cfg, {}, tickers,
        strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
    )
    r_cap, s_cap = _seed_runner(
        tmp_path / label / "cap", [cohort], cap_cfg, {}, tickers,
        registry=enr_registry, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
    )
    try:
        _, _, h_leg = r_leg._screen_for_horizon({"usaspending": usa_payload}, SESSION.isoformat(), "3m")
        assert h_leg[0].status == "data_failure", label
        assert h_leg[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label
        assert "unreviewed_award_ids" not in h_leg[0].evidence
        assert "unreviewed_award_count" not in h_leg[0].evidence

        sigs, reg, cap_h = r_cap._screen_for_horizon({"usaspending": usa_payload}, SESSION.isoformat(), "3m")
        s_cap.horizon_signals["3m"] = (sigs, reg, cap_h)
        r_cap._prefetch_and_apply_govt_cap_normalization(s_cap)
        fin_h = s_cap.horizon_signals["3m"][2][0]
        assert fin_h.status == "data_failure", label
        assert fin_h.evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label
        assert "unreviewed_award_ids" not in fin_h.evidence
        assert "unreviewed_award_count" not in fin_h.evidence
    finally:
        r_leg.close()
        r_cap.close()


@pytest.mark.parametrize(
    "label,mutate",
    [
        ("clean_control", None),
        ("non_empty_ticker", lambda c: setattr(c, "ticker", "FAKE")),
        ("not_journal_only", lambda c: setattr(c, "journal_only", False)),
        ("journal_only_non_bool", lambda c: setattr(c, "journal_only", 1)),
        ("wrong_source", lambda c: c.metadata.__setitem__("source", "other")),
        ("analysis_failure_reason", lambda c: c.metadata.__setitem__("analysis_failure_reason", "timeout")),
        ("attr_resolved_true", lambda c: c.metadata["issuer_attribution"].__setitem__("resolved", True)),
        ("attr_verified_true", lambda c: c.metadata["issuer_attribution"].__setitem__("verified", True)),
        ("attr_wrong_status", lambda c: c.metadata["issuer_attribution"].__setitem__("status", "verified_no_listed_target")),
        ("attr_conflict_reason", lambda c: c.metadata["issuer_attribution"].__setitem__("reason", "conflicting_recipient_issuer")),
        ("recipient_identity_lookup_failed", lambda c: c.metadata.__setitem__("recipient_identity_status", "lookup_failed")),
        ("recipient_identity_lookup_skipped", lambda c: c.metadata.__setitem__("recipient_identity_status", "lookup_skipped")),
        ("recipient_identity_conflict", lambda c: c.metadata.__setitem__("recipient_identity_status", "conflict")),
        ("recipient_identity_ambiguous", lambda c: c.metadata.__setitem__("recipient_identity_status", "ambiguous")),
        ("recipient_identity_empty", lambda c: c.metadata.__setitem__("recipient_identity_status", "")),
        ("recipient_identity_missing", lambda c: c.metadata.pop("recipient_identity_status", None)),
    ],
)
def test_tampered_unverified_recipient_issuer_fails_closed(tmp_path: Path, label: str, mutate: Any) -> None:
    """Any malformed/tampered unverified_recipient_issuer candidate metadata must stay data_failure."""
    assert_worktree_import()
    from tradingagents.strategies.modules.base import Candidate

    class StubGovt:
        name = "govt_contracts"
        data_sources = ("usaspending",)

        def get_default_params(self, horizon: str = "3m") -> dict[str, Any]:
            return {}

        def screen(self, _data: Any, trading_date: str, _params: Any) -> list[Candidate]:
            cand = Candidate(
                ticker="",
                date=trading_date,
                direction="long",
                score=0.2,
                journal_only=True,
                metadata={
                    "source": "usaspending",
                    "award_id": "UNV-STUB-1",
                    "recipient_identity_status": "native_award_verified",
                    "non_actionable_reason": "unverified_recipient_issuer",
                    "issuer_attribution": {
                        "status": "unresolved",
                        "resolved": False,
                        "verified": False,
                        "reason": "unverified_recipient_issuer",
                    },
                },
            )
            if mutate is not None:
                mutate(cand)
            return [cand]

    cohort = CohortConfig("c_3m_100k", str(tmp_path / label), "3m", "100k", use_llm=False, committee_mode="formula")
    cfg = GenerationConfig(enabled_strategies=("govt_contracts",))
    runner, _ = _seed_runner(tmp_path / label, [cohort], cfg, {}, [], strategies=[StubGovt()], processed_at=session_close(SESSION))
    valid_partial_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1},
    }
    try:
        _, _, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": []}, "coverage": valid_partial_cov}},
            SESSION.isoformat(), "3m",
        )
        if mutate is None:
            assert health[0].status == "signals", label
            assert "provider_errors" not in health[0].evidence
            assert health[0].evidence["unreviewed_award_ids"] == ["UNV-STUB-1"]
        else:
            assert health[0].status == "data_failure", label
            assert health[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label
            assert "unreviewed_award_ids" not in health[0].evidence
    finally:
        runner.close()
