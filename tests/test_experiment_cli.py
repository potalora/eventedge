"""Phase 2 integration & regression tests for experiment CLI and DailyRunner hooks."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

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
from tradingagents.strategies.data_sources.request_policy import PROVIDER_LIMITS
from tradingagents.strategies.modules.govt_contracts import (
    GovtContractsStrategy,
    load_govt_contracts_crosswalk,
)
from tradingagents.strategies.orchestration import staging_core as _sc
from tradingagents.strategies.orchestration.daily_pipeline import (
    DailyRunner,
    hold_incomplete_model_sample,
)
from tradingagents.strategies.orchestration.metric_epoch_context import build_epoch_context
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.operational_report import build_operational_report
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.trading_calendar import session_close

GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _cleanup_cli_log_handlers() -> None:
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if getattr(handler, "_eventedge_cli_handler", False):
            root_logger.removeHandler(handler)
            handler.close()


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
) -> tuple[DailyRunner, SimpleNamespace]:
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
    state = SimpleNamespace(
        owner=runner,
        trading_date=SESSION.isoformat(),
        session=SESSION,
        processed_at=cutoff if processed_at is None else processed_at,
        epoch_id=epoch_id,
        results={},
        valid=list(runner.cohorts),
        shared_data={},
        horizon_signals=horizon_signals,
        horizon_non_actionable={},
        governed_reference_bars={t: _raw_bar(t) for t in tickers},
        candidate_reference_bars={},
        shared_volatility_evidence={t: 0.20 for t in tickers},
        prefetched_profiles={},
        model_deadline=time.monotonic() + 60.0,
        model_coverage={"complete": True},
        cohort_scopes={b.config.name: () for b in runner.cohorts},
    )
    return runner, state


def _prefetch_govt(
    runner: DailyRunner,
    state: SimpleNamespace,
    prior_eks: Any = (),
) -> dict[str, Any]:
    profiles, errs = runner._prefetch_govt_market_caps(
        state.trading_date,
        state.session,
        state.processed_at,
        state.shared_data,
        prior_eks,
        state.model_deadline,
    )
    state.prefetched_profiles = profiles
    return errs


def _stage_state(runner: DailyRunner, state: SimpleNamespace) -> dict[str, Any]:
    cutoff = session_close(state.session)
    from tradingagents.strategies.orchestration.daily_pipeline import _book_policy_config

    act_signals: dict[str, tuple[list[dict[str, Any]], dict[str, Any], list[Any]]] = {}
    non_act: dict[str, list[dict[str, Any]]] = {}
    for h, (sigs, reg, hlth) in state.horizon_signals.items():
        filters = [
            (
                b.config.allowed_strategies,
                bool(_book_policy_config(b).short_eligible),
                _sc.should_strip_llm_signal(
                    use_llm=b.config.use_llm, committee_mode=b.config.committee_mode
                ),
                b.size_profile,
            )
            for b in runner.cohorts
            if b.config.horizon == h
        ]
        act, na = _sc.partition_signals_by_cutoff(sigs, cutoff, filters)
        act_signals[h] = (act, reg, hlth)
        non_act[h] = na
    state.horizon_signals = act_signals
    state.horizon_non_actionable = non_act
    enrichment, committee_by_book = runner._run_phase4a_enrichment_and_committee(
        state.session,
        state.epoch_id,
        act_signals,
        state.model_deadline,
        state.model_coverage,
        state.prefetched_profiles,
        {},
    )
    prior_any, prior_timely = runner.cohorts[0].ledger.read_prior_evaluated_events(
        state.epoch_id, state.session
    )
    return runner._commit_staging_tx2(
        session=state.session,
        epoch_id=state.epoch_id,
        governed_bars=state.governed_reference_bars,
        candidate_bars=state.candidate_reference_bars,
        bar_quarantines=[],
        shared_data=state.shared_data,
        horizon_signals=act_signals,
        horizon_non_actionable=non_act,
        vol_evidence=state.shared_volatility_evidence,
        enrichment=enrichment,
        committee_by_book=committee_by_book,
        model_coverage=state.model_coverage,
        prior_any=prior_any,
        prior_timely=prior_timely,
        pending_issues=(),
        pending_cohorts={},
        pending_skips={},
    )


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


def _start_matrix_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "matrix layout", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    return repo


# ---------------------------------------------------------------------------
# Import guard and deleted shims
# ---------------------------------------------------------------------------


def test_worktree_import_and_shim_subtraction() -> None:
    assert_worktree_import()
    assert PROVIDER_LIMITS["sec_edgar"] == ((8, 1),)
    for deleted in ("_expected_cohorts_for_generation", "_reject_json_constant", "_load_strict_json_file"):
        assert not hasattr(cli, deleted)


# ---------------------------------------------------------------------------
# CLI: run (16-book matrix layout, stdout=0) & tampered config SHA diagnostics
# ---------------------------------------------------------------------------


def test_cli_run_uses_16_book_matrix_layout_and_preserves_zero_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _start_matrix_repo(tmp_path, monkeypatch, capsys)
    try:
        seen_counts: list[int] = []

        class FakeRunner:
            def __init__(self, cohort_configs, config, *, generation_id, generation_commit, state_dir=None):
                seen_counts.append(len(cohort_configs))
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
        assert seen_counts == [16]

        # Idempotent re-run sees 16/16 matrix cohorts complete and emits 0 stdout.
        rc2 = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"])
        cap2 = capsys.readouterr()
        assert rc2 == 0 and cap2.out == "", cap2.err
        assert seen_counts == [16]

        assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
        status_out = json.loads(capsys.readouterr().out)
        assert status_out["generations"][0]["total_sessions"] == 1
        assert status_out["generations"][0]["consecutive_valid_sessions"] == 1
        assert "diagnostics" not in status_out["generations"][0]

        rep_json = repo / "docs" / "reports" / "2026-10-14-gen_001-operational-report.json"
        rep = json.loads(rep_json.read_text(encoding="utf-8"))
        assert len(rep["cohorts"]) == 16 and rep["outcome"] == "clean"
    finally:
        _cleanup_cli_log_handlers()


def test_cli_report_and_status_emit_frozen_profile_invalid_on_tampered_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _start_matrix_repo(tmp_path, monkeypatch, capsys)
    try:
        gen = GenerationManager(repo).get_generation("gen_001")
        assert gen is not None and gen.config_file
        state_dir = Path(gen.state_dir)
        cfg = GenerationConfig()
        _seed_complete_cohorts(
            state_dir,
            gen_id="gen_001",
            session="2026-10-14",
            cohorts=build_cohorts_for_config(cfg, state_dir),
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
# DailyRunner: single-pass cap_normalized prefetch, causal caps, health immutability
# ---------------------------------------------------------------------------


def test_daily_pipeline_cap_normalized_prefetches_causal_caps_single_pass(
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
    fetch_calls: list[list[str]] = []

    class CausalProfileSource:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, req_tickers: list[str]) -> dict[str, Any]:
            fetch_calls.append(list(req_tickers))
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
        state.shared_data = {"usaspending": {"data": {"contracts": contracts}}}
        govt_errs = _prefetch_govt(runner, state)
        assert govt_errs == {}
        assert len(fetch_calls) == 1
        final_sigs, final_regime, final_health = runner._screen_for_horizon(
            state.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=govt_errs
        )
        # Sub-threshold mega-cap tickers[0] dropped immediately in single pass.
        assert {s["ticker"] for s in final_sigs} == set(tickers[1:])
        assert all(not s["journal_only"] and s["metadata"]["cap_norm_status"] == "scored" for s in final_sigs)
        assert "cap_normalization_deferred" not in final_health[0].evidence
        assert final_health[0].evidence["admission_manifest"]["budget"] == 3
        state.horizon_signals["3m"] = (final_sigs, final_regime, final_health)
        # Stage reuses cached prefetched profiles -> zero second fetch_profiles call!
        _stage_state(runner, state)
        assert len(fetch_calls) == 1
        persisted = runner.generation_db.read_strategy_health(state.epoch_id, session=SESSION)
        assert len(persisted) == 1 and persisted[0].status == "signals"
        assert "cap_normalization_deferred" not in persisted[0].evidence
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
        state_h.shared_data = {"usaspending": {"data": {"contracts": contracts[1:]}}}
        govt_errs_h = _prefetch_govt(runner_h, state_h)
        h_iso: list[Any] = []
        sigs_h, regime_h, health_h = runner_h._screen_for_horizon(
            state_h.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=govt_errs_h,
            isolated_faults_out=h_iso,
        )
        state_h.horizon_signals["3m"] = (sigs_h, regime_h, health_h)
        _stage_state(runner_h, state_h)
        # Under R8, undated & future-dated market_cap candidates isolate cleanly without failing sibling signals.
        assert [s["ticker"] for s in state_h.horizon_signals["3m"][0]] == [tickers[3]]
        assert state_h.horizon_signals["3m"][0][0]["journal_only"] is False
        assert {f.ticker for f in h_iso} == {tickers[1], tickers[2]}
        persisted_h = runner_h.generation_db.read_strategy_health(state_h.epoch_id, session=SESSION)
        assert persisted_h[0].status == "signals"
        assert persisted_h[0].evidence["actionable_candidate_count"] == 1
    finally:
        runner_h.close()


def test_cap_normalized_missing_market_cap_and_profile_error_health_immutability(
    tmp_path: Path,
) -> None:
    tickers, contracts = _sample_verified_contracts(2, [25e6, 15e6])
    cfg = GenerationConfig(
        enabled_strategies=("govt_contracts",),
        usaspending=USASpendingConfig(scoring_mode="cap_normalized"),
    )
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    runner, state = _seed_runner(
        tmp_path / "no_enr", [cohort], cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda _n: None),
        strategies=[GovtContractsStrategy()],
        processed_at=session_close(SESSION),
    )
    try:
        # Retired 2-pass deferral helpers are completely removed; strategy_health is strictly append-only.
        assert not hasattr(runner, "_prefetch_and_apply_govt_cap_normalization")
        assert not hasattr(runner, "_update_deferred_strategy_health")
        assert not hasattr(runner, "_apply_deferred_govt_cap_normalization")

        state.shared_data = {"usaspending": {"data": {"contracts": contracts}}}
        govt_errs = _prefetch_govt(runner, state)
        assert govt_errs == {}
        h_iso_no_enr: list[Any] = []
        sigs, regime, health = runner._screen_for_horizon(
            state.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=govt_errs,
            isolated_faults_out=h_iso_no_enr,
        )
        state.horizon_signals["3m"] = (sigs, regime, health)
        _stage_state(runner, state)

        after = runner.generation_db.read_strategy_health(state.epoch_id, session=SESSION)[0]
        assert after.status == "legitimate_no_event"
        assert "cap_normalization_deferred" not in after.evidence
        assert {f.ticker for f in h_iso_no_enr} == set(tickers)
        assert all(f.reason_code == "missing_data" and f.dependency_kind == "market_cap" for f in h_iso_no_enr)
        assert after.evidence["actionable_candidate_count"] == 0
        assert after.evidence["admission_manifest"]["budget"] == 3

        rep = build_operational_report(
            tmp_path / "no_enr", "gen_hook", SESSION.isoformat(),
            state_dir=tmp_path / "no_enr" / "state", expected_cohorts=("c_3m_100k",),
        )
        assert rep["outcome"] == "degraded"
        assert rep["input_coverage_valid"] is False

        # Once persisted, immutability is strictly enforced by GenerationDB.
        from dataclasses import replace as _dc_replace
        with pytest.raises(ValueError, match="immutable health_id"):
            runner.generation_db.save_strategy_health(_dc_replace(health[0], status="signals"))
    finally:
        runner.close()

    # Profile fetch failure propagates yfinance_profile="unavailable" into single-pass health.
    class FailingProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            raise SourceFetchError("yahoo profile 503", reason_code="http_error")

    runner_err, state_err = _seed_runner(
        tmp_path / "err_enr", [cohort], cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: FailingProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()],
        processed_at=session_close(SESSION),
    )
    try:
        state_err.shared_data = {"usaspending": {"data": {"contracts": contracts}}}
        profile_errs = _prefetch_govt(runner_err, state_err)
        assert set(profile_errs) == set(tickers)
        _, _, h_err = runner_err._screen_for_horizon(
            state_err.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=profile_errs
        )
        assert h_err[0].status == "data_failure"
        assert h_err[0].evidence["provider_errors"] == {
            "yfinance_profile": "unavailable",
        }
        assert h_err[0].evidence["non_actionable_reasons"] == ["missing_market_cap"]
    finally:
        runner_err.close()


# ---------------------------------------------------------------------------
# Round 2 regressions (#68 Bugs #1, #2, #3, #4, #5)
# ---------------------------------------------------------------------------


def test_cap_normalized_single_pass_preserves_model_deadline_exhausted_and_coverage(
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
            state.shared_data = {"usaspending": {"data": {"contracts": contracts}}}
            errs = _prefetch_govt(runner, state)
            sigs, _regime, health = runner._screen_for_horizon(
                state.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs
            )
            held_sigs, held_health = hold_incomplete_model_sample(sigs, health, incomplete=True)
            assert len(held_sigs) == expect_kept
            if expect_kept:
                assert held_sigs[0]["journal_only"] is True
                assert held_sigs[0]["metadata"]["non_actionable_reason"] == "model_sample_incomplete"
            rec = held_health[0]
            assert rec.status == "data_failure"
            assert rec.evidence["provider_errors"]["analysis"] == "model_deadline_exhausted"
            assert rec.evidence["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"}
            assert rec.evidence["actionable_candidate_count"] == 0
            assert "cap_normalization_deferred" not in rec.evidence
            assert rec.evidence["admission_manifest"]["budget"] == 3
        finally:
            runner.close()


def test_cap_normalized_single_pass_empty_unverified_blocked_and_prior_zero_profile_fetches(
    tmp_path: Path,
) -> None:
    from tradingagents.strategies.event_identity import canonical_event_key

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
    prior_ek = canonical_event_key(
        "govt_contracts",
        blocked_ticker,
        {"source": "usaspending", "award_key": verified_contracts[0]["award_key"], "award_id": verified_contracts[0]["award_id"]},
        SESSION,
    )
    valid_partial_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1},
    }
    cases = [
        ("empty", [], (blocked_ticker,), (), "legitimate_no_event", None),
        ("unverified_only", [unverified_contract], (blocked_ticker,), (), "legitimate_no_event", ["unverified_recipient_issuer"]),
        ("blocked_only", verified_contracts, (blocked_ticker,), (), "legitimate_no_event", None),
        ("prior_evaluated_only", verified_contracts, (), (prior_ek,), "legitimate_no_event", None),
    ]
    for label, contracts, blocked_cfg, prior_eks, expected_status, expected_reasons in cases:
        profile_calls: list[list[str]] = []

        class CountingProfiles:
            def is_available(self) -> bool:
                return True

            def fetch_profiles(self, req: list[str]) -> dict[str, Any]:
                profile_calls.append(list(req))
                return {"profiles": {}}

        cfg = GenerationConfig(
            enabled_strategies=("govt_contracts",),
            blocked_tickers=blocked_cfg,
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
            policy_id = runner._policy_id_for_horizon("3m")
            prior_map = {policy_id: {(ek, "govt_contracts") for ek in prior_eks}} if prior_eks else None
            state.shared_data = {"usaspending": {"data": {"contracts": contracts}, "coverage": valid_partial_cov}}
            errs = _prefetch_govt(runner, state, prior_eks)
            assert profile_calls == [], label
            assert state.shared_data["market_caps"] == {}, label
            sigs, regime, health = runner._screen_for_horizon(
                state.shared_data,
                SESSION.isoformat(),
                "3m",
                prior_timely_by_policy=prior_map,
                govt_profile_errors=errs,
            )
            assert sigs == [], label
            state.horizon_signals["3m"] = (sigs, regime, health)
            _stage_state(runner, state)
            persisted = runner.generation_db.read_strategy_health(state.epoch_id, session=SESSION)[0]
            assert persisted.status == expected_status, label
            assert "cap_normalization_deferred" not in persisted.evidence
            assert persisted.evidence["admission_manifest"]["budget"] == 3
            assert persisted.evidence.get("non_actionable_reasons") == expected_reasons
            if label == "unverified_only":
                assert persisted.signal_count == 0
                assert persisted.evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
                assert persisted.evidence["actionable_candidate_count"] == 0
        finally:
            runner.close()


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


def test_cap_normalized_preserves_strategy_defect_on_malformed_input_and_uses_real_budget(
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
        state.shared_data = {"usaspending": {"data": {"contracts": ["not-a-mapping"]}}}
        # Malformed contract payload returns {} without crashing or mutating market_caps,
        # letting _screen_for_horizon isolate the defect cleanly.
        assert _prefetch_govt(runner, state) == {}
        assert state.shared_data["market_caps"] == {}
        sigs, _regime, health = runner._screen_for_horizon(
            state.shared_data, SESSION.isoformat(), "3m"
        )
        assert sigs == []
        assert health[0].status == "strategy_defect"
        assert health[0].evidence["error_type"] == "RuntimeError"
        assert health[0].evidence["error"] == "crosswalk boom"
        assert "cap_normalization_deferred" not in health[0].evidence
        assert "admission_manifest" not in health[0].evidence
    finally:
        runner.close()

    # When market_caps is already supplied, prefetch skips profile fetches and screen() applies budget=3.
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
        state_s.shared_data = {
            "usaspending": {"data": {"contracts": contracts}},
            "market_caps": supplied_caps,
        }
        assert _prefetch_govt(runner_s, state_s) == {}
        assert profile_calls == []
        sigs_s, _regime_s, health_s = runner_s._screen_for_horizon(
            state_s.shared_data, SESSION.isoformat(), "3m"
        )
        assert len(sigs_s) == 3
        assert health_s[0].evidence["admission_manifest"]["budget"] == 3
        assert "cap_normalization_deferred" not in health_s[0].evidence
    finally:
        runner_s.close()


def test_single_pass_cap_norm_matches_legacy_unverified_counts_and_retained_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    prev_day = (SESSION - timedelta(days=1)).isoformat()
    retained_sig = {
        "ticker": "LMT",
        "strategy": "govt_contracts",
        "direction": "long",
        "score": 0.80,
        "raw_signal_score": 0.80,
        "journal_only": False,
        "metadata": {
            "source": "usaspending",
            "award_id": "AWD-RET-1",
            "award_key": "KEY-RET-1",
            "base_obligation_date": prev_day,
            "observed_at": f"{prev_day}T21:30:00Z",
            "retained_from_signal_id": "sig-ret-1",
        },
    }

    class StaticProfiles:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, _req: list[str]) -> dict[str, Any]:
            return {"profiles": {tickers[0]: {"market_cap": 500e6, "as_of_date": SESSION.isoformat()}}}

    partial_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1},
    }
    for label, contracts, expected_tuple in (
        ("unverified_only", [unverified], (0, 0, 0, 0, "legitimate_no_event", ["unverified_recipient_issuer"], 0)),
        ("mixed", [verified[0], unverified], (1, 1, 1, 1, "signals", ["unverified_recipient_issuer"], 1)),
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
            leg_sigs, _, leg_h = r_leg._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}, "coverage": partial_cov}}, SESSION.isoformat(), "3m")
            s_cap.shared_data = {"usaspending": {"data": {"contracts": contracts}, "coverage": partial_cov}}
            errs = _prefetch_govt(r_cap, s_cap)
            cap_sigs, cap_reg, cap_h = r_cap._screen_for_horizon(
                s_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs
            )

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
            assert _summary(cap_h[0], cap_sigs) == expected_tuple, label
            ret_sig_obj = SimpleNamespace(
                signal_id="sig-ret-1",
                strategy="govt_contracts",
                ticker="LMT",
                direction="long",
                observed_at=datetime.fromisoformat(f"{prev_day}T21:30:00+00:00"),
            )
            ret_copy = json.loads(json.dumps(retained_sig))
            monkeypatch.setattr(
                r_cap.cohorts[0].ledger,
                "read_pending_cutoff_late_signals",
                lambda *_a: [(ret_sig_obj, {"signal": ret_copy}, {})],
            )
            comb_sigs, comb_h = r_cap._include_retained_late_signals(SESSION, s_cap.epoch_id, "3m", cap_sigs, cap_h)
            assert comb_h[0].evidence["retained_late_candidates"] == 1
            _sc.validate_phase2_signals(comb_sigs, SESSION)
        finally:
            r_leg.close()
            r_cap.close()


# ---------------------------------------------------------------------------
# Single-pass cap-normalization admission & retained-late regressions
# ---------------------------------------------------------------------------


def test_single_pass_cap_norm_excludes_unverified_above_budget_without_data_failure(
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

    expected = ("signals", 3, 3, 3, 1, None, ["unverified_recipient_issuer"], 3)
    partial_cov = {
        "mode": "exhaustive_window",
        "complete": True,
        "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1},
    }
    cohort = CohortConfig("c_3m_100k", str(tmp_path / "c"), "3m", "100k", use_llm=False, committee_mode="formula")
    leg_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="absolute_legacy"))
    cap_cfg = GenerationConfig(enabled_strategies=("govt_contracts",), usaspending=USASpendingConfig(scoring_mode="cap_normalized"))

    r_leg, _ = _seed_runner(tmp_path / "leg", [cohort], leg_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_inl, _ = _seed_runner(tmp_path / "inl", [cohort], cap_cfg, {}, tickers, strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    r_pre, s_pre = _seed_runner(
        tmp_path / "pre", [cohort], cap_cfg, {}, tickers,
        registry=SimpleNamespace(get=lambda n: StaticProfiles() if n == "enrichment" else None),
        strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION),
    )
    try:
        leg_sigs, _, leg_h = r_leg._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}, "coverage": partial_cov}}, SESSION.isoformat(), "3m")
        inl_sigs, _, inl_h = r_inl._screen_for_horizon({"usaspending": {"data": {"contracts": contracts}, "coverage": partial_cov}, "market_caps": caps}, SESSION.isoformat(), "3m")
        s_pre.shared_data = {"usaspending": {"data": {"contracts": contracts}, "coverage": partial_cov}}
        errs = _prefetch_govt(r_pre, s_pre)
        fin_sigs, _, fin_h = r_pre._screen_for_horizon(
            s_pre.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs
        )

        assert _snapshot(leg_h[0], leg_sigs) == expected
        assert _snapshot(inl_h[0], inl_sigs) == expected
        assert _snapshot(fin_h[0], fin_sigs) == expected
        assert "cap_normalization_deferred" not in fin_h[0].evidence
    finally:
        r_leg.close()
        r_inl.close()
        r_pre.close()

    # unverified_only moves to scope_exclusions ('legitimate_no_event'); model_deadline_exhausted still reports data_failure.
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
        s_unv.shared_data = {"usaspending": {"data": {"contracts": [unverified]}, "coverage": partial_cov}}
        u_errs = _prefetch_govt(r_unv, s_unv)
        _, _, u_h = r_unv._screen_for_horizon(
            s_unv.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=u_errs
        )
        assert u_h[0].status == "legitimate_no_event"
        assert u_h[0].evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"]
        assert u_h[0].evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1

        s_dl.shared_data = {"usaspending": {"data": {"contracts": contracts}}}
        d_errs = _prefetch_govt(r_dl, s_dl)
        d_sigs, _, d_h = r_dl._screen_for_horizon(
            s_dl.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=d_errs
        )
        _, d_fin_h = hold_incomplete_model_sample(d_sigs, d_h, incomplete=True)
        assert d_fin_h[0].status == "data_failure"
        assert d_fin_h[0].evidence["provider_errors"] == {"analysis": "model_deadline_exhausted"}
        assert d_fin_h[0].evidence["actionable_candidate_count"] == 0
    finally:
        r_unv.close()
        r_dl.close()


def test_single_pass_cap_norm_preserves_retained_late_signals_without_remcap_or_budget_displacement(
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
        fetched: list[list[str]] = []

        class SpyProfiles:
            def is_available(self) -> bool:
                return True

            def fetch_profiles(self, req: list[str], pmap: dict[str, Any] = profiles_map) -> dict[str, Any]:
                fetched.append(list(req))
                return {"profiles": {t: pmap[t] for t in req if t in pmap}}

        case_dir = tmp_path / label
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
            state.shared_data = {"usaspending": {"data": {"contracts": fresh_contracts}}}
            errs = _prefetch_govt(runner, state)
            sigs, reg, health = runner._screen_for_horizon(
                state.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs
            )
            ret_sig_obj = SimpleNamespace(
                signal_id="sig-ret-1",
                strategy="govt_contracts",
                ticker=ret_ticker,
                direction="long",
                observed_at=datetime.fromisoformat(f"{prev_day}T21:30:00+00:00"),
            )
            monkeypatch.setattr(
                runner.cohorts[0].ledger,
                "read_pending_cutoff_late_signals",
                lambda *_a: [(ret_sig_obj, {"signal": ret_copy}, {})],
            )
            final_sigs, final_health = runner._include_retained_late_signals(
                SESSION, state.epoch_id, "3m", sigs, health
            )
            state.horizon_signals["3m"] = (final_sigs, reg, final_health)

            assert fetched == [sorted(fresh_tickers)], (label, fetched)
            by_ticker = {s["ticker"]: s for s in final_sigs}
            assert set(by_ticker) == {ret_ticker, *fresh_tickers}, label
            assert by_ticker[ret_ticker] == {
                **retained_sig,
                "metadata": {**retained_sig["metadata"], "retained_from_signal_id": "sig-ret-1"},
            }, label
            for ft in fresh_tickers:
                assert by_ticker[ft]["score"] == pytest.approx(0.40), (label, ft)
                assert by_ticker[ft]["journal_only"] is False
            rec = final_health[0]
            assert rec.status == "signals"
            assert rec.evidence["discovered_count"] == 3
            assert rec.evidence["admitted_count"] == 3
            assert rec.evidence["excluded_count"] == 0
            assert rec.evidence["retained_late_candidates"] == 1
            assert "cap_normalization_deferred" not in rec.evidence
            _sc.validate_phase2_signals(final_sigs, SESSION)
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
        assert h_mix[0].evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 1
        assert h_mix[0].evidence["actionable_candidate_count"] == 1

        _, _, h_priv = r_priv._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [private_award]}, "coverage": complete_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_priv[0].status == "legitimate_no_event"
        assert "provider_errors" not in h_priv[0].evidence
        assert h_priv[0].evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 1
        assert h_priv[0].evidence["actionable_candidate_count"] == 0

        s_cap.shared_data = {"usaspending": {"data": {"contracts": [*verified, private_award]}, "coverage": complete_cov}}
        errs_cap = _prefetch_govt(r_cap, s_cap)
        _, _, fin_h_list = r_cap._screen_for_horizon(
            s_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs_cap
        )
        fin_h = fin_h_list[0]
        assert fin_h.status == "signals"
        assert "provider_errors" not in fin_h.evidence
        assert fin_h.evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 1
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
        # 1. absolute_legacy: 1 verified (2 reviewed private scope-excluded + 1 unresolved scope-excluded)
        _, _, h_leg = r_leg._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2, small_unv]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_leg[0].status == "signals"
        assert "provider_errors" not in h_leg[0].evidence
        assert h_leg[0].evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 2
        assert h_leg[0].evidence["actionable_candidate_count"] == 1

        # 2. cap_normalized single-pass: 1 verified + 2 reviewed private -> healthy
        s_cap.shared_data = {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2]}, "coverage": partial_cov}}
        errs_cap = _prefetch_govt(r_cap, s_cap)
        _, _, fin_h_list = r_cap._screen_for_horizon(
            s_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs_cap
        )
        fin_h = fin_h_list[0]
        assert fin_h.status == "signals"
        assert "provider_errors" not in fin_h.evidence
        assert fin_h.evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 2
        assert fin_h.evidence["actionable_candidate_count"] == 1

        # 3. cap_normalized single-pass: all scope-excluded awards tracked cleanly
        s_cap_excl.shared_data = {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2, small_unv]}, "coverage": partial_cov}}
        errs_ex = _prefetch_govt(r_cap_excl, s_cap_excl)
        _, _, fin_ex_h_list = r_cap_excl._screen_for_horizon(
            s_cap_excl.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs_ex
        )
        fin_ex_h = fin_ex_h_list[0]
        assert fin_ex_h.status == "signals"
        assert "provider_errors" not in fin_ex_h.evidence
        assert fin_ex_h.evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 2
        assert fin_ex_h.evidence["actionable_candidate_count"] == 1

        # 4. Cleanly-fetched unresolved award is tracked in scope_exclusions & unreviewed_award_ids in both modes
        _, _, h_leg_admit = r_leg_admit._screen_for_horizon(
            {"usaspending": {"data": {"contracts": [*verified, priv_1, large_unv]}, "coverage": partial_cov}},
            SESSION.isoformat(), "3m",
        )
        assert h_leg_admit[0].status == "signals"
        assert "provider_errors" not in h_leg_admit[0].evidence
        assert h_leg_admit[0].evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
        assert h_leg_admit[0].evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 1
        assert h_leg_admit[0].evidence["actionable_candidate_count"] == 1
        assert h_leg_admit[0].evidence["unreviewed_award_count"] == 1
        assert h_leg_admit[0].evidence["unreviewed_award_ids"] == ["UNV-LARGE-1"]

        s_cap_admit.shared_data = {"usaspending": {"data": {"contracts": [*verified, priv_1, large_unv]}, "coverage": partial_cov}}
        errs_ad = _prefetch_govt(r_cap_admit, s_cap_admit)
        _, _, fin_ad_h_list = r_cap_admit._screen_for_horizon(
            s_cap_admit.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs_ad
        )
        fin_ad_h = fin_ad_h_list[0]
        assert fin_ad_h.status == "signals"
        assert "provider_errors" not in fin_ad_h.evidence
        assert fin_ad_h.evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
        assert fin_ad_h.evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 1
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
        assert h_skip_leg[0].evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 2
        assert h_skip_leg[0].evidence["actionable_candidate_count"] == 1

        s_skip_cap.shared_data = {"usaspending": {"data": {"contracts": [*verified, priv_1, priv_2]}, "coverage": capped_partial_cov}}
        errs_sk = _prefetch_govt(r_skip_cap, s_skip_cap)
        _, _, fin_sk_h_list = r_skip_cap._screen_for_horizon(
            s_skip_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs_sk
        )
        fin_sk_h = fin_sk_h_list[0]
        assert fin_sk_h.status == "signals"
        assert "provider_errors" not in fin_sk_h.evidence
        assert fin_sk_h.evidence["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == 2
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
            s_cap.shared_data = {"usaspending": usa_payload}
            errs = _prefetch_govt(r_cap, s_cap)
            _, _, fin_h_list = r_cap._screen_for_horizon(
                s_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs
            )
            fin_h = fin_h_list[0]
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
            expected_status = "legitimate_no_event" if case_name == "unverified_only" else "signals"
            assert leg_h[0].status == expected_status, (identity_status, case_name)
            assert "provider_errors" not in leg_h[0].evidence
            assert leg_h[0].evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"]
            assert leg_h[0].evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
            assert leg_h[0].evidence["actionable_candidate_count"] == expected_actionable
            assert leg_h[0].evidence["unreviewed_award_count"] == 1
            assert leg_h[0].evidence["unreviewed_award_ids"] == ["UNV-CLEAN-1"]
            assert len(leg_sigs) == expected_actionable

            s_cap.shared_data = {"usaspending": {"data": {"contracts": contracts}, "coverage": cov}}
            errs = _prefetch_govt(r_cap, s_cap)
            fin_sigs, _, fin_h = r_cap._screen_for_horizon(
                s_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs
            )
            assert fin_h[0].status == expected_status
            assert "provider_errors" not in fin_h[0].evidence
            assert fin_h[0].evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"]
            assert fin_h[0].evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
            assert fin_h[0].evidence["actionable_candidate_count"] == expected_actionable
            assert fin_h[0].evidence["unreviewed_award_count"] == 1
            assert fin_h[0].evidence["unreviewed_award_ids"] == ["UNV-CLEAN-1"]
            assert "cap_normalization_deferred" not in fin_h[0].evidence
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

        s_cap.shared_data = {"usaspending": usa_payload}
        errs = _prefetch_govt(r_cap, s_cap)
        _, _, fin_h_list = r_cap._screen_for_horizon(
            s_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs
        )
        fin_h = fin_h_list[0]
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
