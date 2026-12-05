"""Phase 2 integration & regression tests for experiment CLI and DailyRunner hooks."""

from __future__ import annotations

from datetime import datetime, timezone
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
        runner._stage_daily_results(state)
        final_sigs = state.horizon_signals["3m"][0]
        assert {s["ticker"] for s in final_sigs} == set(tickers[1:])
        assert all(not s["journal_only"] and s["metadata"]["cap_norm_status"] == "scored" for s in final_sigs)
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


def test_cap_normalized_repersists_deferred_health_on_missing_market_cap_and_guards_finalized(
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
        sigs, regime, health = runner._screen_for_horizon(
            {"usaspending": {"data": {"contracts": contracts}}}, SESSION.isoformat(), "3m"
        )
        assert runner._persist_horizon_health(health, SESSION, runner._policy_id_for_horizon("3m"))
        before = runner._metric_store.read_strategy_health(state.epoch_id, session=SESSION)[0]
        assert before.status == "signals" and before.evidence["cap_normalization_deferred"] is True

        state.horizon_signals["3m"] = (sigs, regime, health)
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

        # Once finalized (cap_normalization_deferred=False), immutability is strictly enforced.
        with pytest.raises(ValueError, match="immutable health_id"):
            runner._update_deferred_strategy_health(before)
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
