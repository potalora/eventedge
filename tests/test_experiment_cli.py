"""Phase 2 integration & regression tests for experiment CLI and DailyRunner hooks."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json, logging, subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import pytest

from tests.conftest import REPO_ROOT, assert_worktree_import, deny_live_sockets
from tests.test_triage_and_isolated_layout import SESSION, _seed_runner_for_staging, _stage_seeded_state
from tradingagents import cli
from tradingagents.strategies.config import ACTIVE_STRATEGIES, CohortConfig, GenerationConfig, USASpendingConfig, build_cohorts_for_config
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import PROVIDER_LIMITS
from tradingagents.strategies.event_identity import canonical_event_key
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy, load_govt_contracts_crosswalk
from tradingagents.strategies.orchestration import staging_core as _sc
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner, hold_incomplete_model_sample
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.orchestration.operational_report import build_operational_report
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.trading_calendar import session_close

GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture(autouse=True)
def _block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _cleanup_cli_log_handlers() -> None:
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_eventedge_cli_handler", False):
            root.removeHandler(h)
            h.close()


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
    return _seed_runner_for_staging(
        tmp_path, cohorts, config, horizon_signals, tickers,
        generation_id="gen_hook", generation_commit="b" * 40, epoch_id="epoch_hook",
        registry=registry, strategies=strategies, processed_at=processed_at,
    )


def _prefetch_govt(runner: DailyRunner, state: SimpleNamespace, prior_eks: Any = ()) -> dict[str, Any]:
    profiles, errs = runner._prefetch_govt_market_caps(
        state.trading_date, state.session, state.processed_at, state.shared_data, prior_eks, state.model_deadline,
    )
    state.prefetched_profiles = profiles
    return errs


_stage_state = _stage_seeded_state


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "test@example.com"], ["git", "config", "user.name", "Test"]):
        subprocess.run(cmd, cwd=repo, check=True)
    (repo / "README.md").write_text("stub\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)


def _seed_complete_cohorts(state_dir: Path, *, gen_id: str, session: str, cohorts: list[CohortConfig]) -> None:
    db = GenerationDB.for_state_dir(state_dir)
    ts = f"{session}T22:00:00+00:00"
    with db.transaction(immediate=True) as conn:
        conn.execute("INSERT OR IGNORE INTO metric_epochs(epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) VALUES ('epoch_001', ?, 3, 'active', ?, NULL, '{}')", (gen_id, session))
        for cfg in cohorts:
            eq, cid = "100000.00", cfg.name
            conn.execute("INSERT OR IGNORE INTO cash_events(cash_event_id, cohort_id, session, event_type, amount, effective_at, detail) VALUES (?, ?, ?, 'opening', ?, '1970-01-01T00:00:00', 'opening')", (f"open:{cid}", cid, session, eq))
            conn.execute("INSERT OR REPLACE INTO session_runs(session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at) VALUES (?, ?, ?, 1, '', ?, ?)", (f"sr:{cid}:{session}", cid, session, ts, ts))
            conn.execute("INSERT OR REPLACE INTO staging_runs(staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest) VALUES (?, ?, ?, 'epoch_001', ?, ?, '')", (f"st:{cid}:{session}", cid, session, f"foundation-{cfg.horizon}", ts))
            conn.execute(
                "INSERT OR REPLACE INTO account_snapshots(snapshot_id, cohort_id, epoch_id, session, valuation_at, cash, "
                "long_market_value, short_liability, gross_exposure, net_exposure, margin_used, buying_power, realized_pnl, "
                "unrealized_pnl, gross_equity, slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost, "
                "dividend_cash, net_equity, high_water_mark, valid, invalid_reason) "
                "VALUES (?, ?, 'epoch_001', ?, ?, ?, '0.00', '0.00', '0.00', '0.00', '0.00', ?, '0.00', '0.00', ?, '0.00', '0.00', '0.00', '0.00', '0.00', '0.00', ?, ?, 1, '')",
                (f"snap:{cid}:{session}", cid, session, ts, eq, eq, eq, eq, eq),
            )
        for h in sorted({c.horizon for c in cohorts}):
            for strat in ACTIVE_STRATEGIES:
                conn.execute("INSERT OR REPLACE INTO strategy_health(health_id, epoch_id, session, strategy, status, payload_json) VALUES (?, 'epoch_001', ?, ?, 'legitimate_no_event', ?)", (f"sh:{h}:{strat}:{session}", session, strat, json.dumps({"policy_id": f"foundation-{h}", "strategy": strat, "status": "legitimate_no_event", "evidence": {}})))
    db.close()


def _sample_verified_contracts(count: int, amounts: list[float]) -> tuple[list[str], list[dict[str, Any]]]:
    seen, issuers = set(), []
    for uei, meta in load_govt_contracts_crosswalk()["verified_uei_issuers"].items():
        if meta["ticker"] not in seen:
            seen.add(meta["ticker"]); issuers.append((uei, meta))
        if len(issuers) == count:
            break
    assert len(issuers) == count
    contracts = [
        _award(f"AWD-{i}", uei=uei, name=meta["issuer_name"], amount=amounts[i], status="verified_native_uei", award_key=f"KEY-{i}")
        for i, (uei, meta) in enumerate(issuers)
    ]
    return [m["ticker"] for _, m in issuers], contracts


def _award(award_id: str, *, uei: str, amount: float, name: str = "PRIVATE CONTRACTOR LLC", status: str = "native_award_verified", award_key: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "award_id": award_id, "award_key": award_key or f"KEY-{award_id}",
        "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations",
        "base_obligation_date": SESSION.isoformat(), "observed_at": f"{SESSION.isoformat()}T14:00:00Z",
        "recipient_name": name, "recipient_uei": uei, "recipient_identity_status": status, "amount": amount, **extra,
    }


def _cov(*, complete: bool = True, attr_complete: bool = False, lookup_failures: Any = 0, unresolved: Any = 1, **extra: Any) -> dict[str, Any]:
    return {"mode": "exhaustive_window", "complete": complete, "issuer_attribution": {"complete": attr_complete, "lookup_failures": lookup_failures, "unresolved": unresolved, **extra}}


def _enr_registry(profiles: dict[str, Any], *, calls: list[list[str]] | None = None, error: Exception | None = None) -> Any:
    class _Src:
        def is_available(self) -> bool:
            return True

        def fetch_profiles(self, req: list[str]) -> dict[str, Any]:
            if calls is not None:
                calls.append(list(req))
            if error is not None:
                raise error
            return {"profiles": {t: profiles[t] for t in req if t in profiles} if calls is not None else dict(profiles)}

        def fetch_short_interest(self, _tickers: list[str]) -> dict[str, Any]:
            return {}

        def fetch(self, _params: dict[str, Any]) -> dict[str, Any]:
            return {"factors": {}}

    src = _Src()
    return SimpleNamespace(get=lambda n: src if n == "enrichment" else None)


def _govt_cohort(base: Path) -> CohortConfig:
    return CohortConfig("c_3m_100k", str(base / "c"), "3m", "100k", use_llm=False, committee_mode="formula")


def _govt_cfg(mode: str = "cap_normalized", *, blocked: tuple[str, ...] = (), **usa_kw: Any) -> GenerationConfig:
    return GenerationConfig(enabled_strategies=("govt_contracts",), blocked_tickers=blocked, usaspending=USASpendingConfig(scoring_mode=mode, **usa_kw))


def _run_govt_screen(
    base: Path,
    contracts: list[Any],
    *,
    mode: str = "absolute_legacy",
    cov: Any = ...,
    caps: dict[str, Any] | None = None,
    inline_caps: dict[str, Any] | None = None,
    tickers: list[str] = (),
    strategies: list[Any] | None = None,
    blocked: tuple[str, ...] = (),
    registry: Any = None,
    processed_at: datetime | None = None,
    prior_eks: tuple[str, ...] = (),
    stage: bool = False,
    iso_out: list[Any] | None = None,
    **usa_kw: Any,
):
    cfg = _govt_cfg(mode, blocked=blocked, **usa_kw)
    reg = registry if registry is not None else (_enr_registry(caps) if caps is not None else None)
    runner, state = _seed_runner(base, [_govt_cohort(base)], cfg, {}, list(tickers), registry=reg, strategies=strategies or [GovtContractsStrategy()], processed_at=processed_at or session_close(SESSION))
    try:
        usa: dict[str, Any] = {"data": {"contracts": contracts}}
        if cov is not ...:
            usa["coverage"] = cov
        state.shared_data = {"usaspending": usa}
        if inline_caps is not None:
            state.shared_data["market_caps"] = inline_caps
        errs = _prefetch_govt(runner, state, prior_eks) if mode == "cap_normalized" and inline_caps is None else {}
        prior_map = {runner._policy_id_for_horizon("3m"): {(ek, "govt_contracts") for ek in prior_eks}} if prior_eks else None
        sigs, regime, health = runner._screen_for_horizon(state.shared_data, SESSION.isoformat(), "3m", prior_timely_by_policy=prior_map, govt_profile_errors=errs, isolated_faults_out=iso_out)
        if stage:
            state.horizon_signals["3m"] = (sigs, regime, health)
            _stage_state(runner, state)
        persisted = runner.generation_db.read_strategy_health(state.epoch_id, session=SESSION) if stage else []
        return sigs, health, persisted, errs, state
    finally:
        runner.close()


def _start_matrix_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "matrix layout", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    return repo


def test_worktree_import_and_shim_subtraction() -> None:
    assert_worktree_import()
    assert PROVIDER_LIMITS["sec_edgar"] == ((8, 1),)
    for deleted in ("_expected_cohorts_for_generation", "_reject_json_constant", "_load_strict_json_file"):
        assert not hasattr(cli, deleted)


def test_cli_run_uses_16_book_matrix_layout_and_preserves_zero_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _start_matrix_repo(tmp_path, monkeypatch, capsys)
    try:
        seen: list[int] = []

        class FakeRunner:
            def __init__(self, cohort_configs, config, *, generation_id, generation_commit, state_dir=None):
                seen.append(len(cohort_configs)); self._cohorts = list(cohort_configs); self._state_dir = Path(state_dir)
            def __enter__(self): return self
            def __exit__(self, *_a): return None
            def run_daily(self, trading_date: str):
                _seed_complete_cohorts(self._state_dir, gen_id="gen_001", session=trading_date, cohorts=self._cohorts)
                return {}

        monkeypatch.setattr(cli, "DailyRunner", FakeRunner)
        for _ in range(2):
            assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
            assert capsys.readouterr().out == ""
        assert seen == [16]

        assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
        gen0 = json.loads(capsys.readouterr().out)["generations"][0]
        assert (gen0["total_sessions"], gen0["consecutive_valid_sessions"]) == (1, 1) and "diagnostics" not in gen0
        rep = json.loads((repo / "docs" / "reports" / "2026-10-14-gen_001-operational-report.json").read_text(encoding="utf-8"))
        assert len(rep["cohorts"]) == 16 and rep["outcome"] == "clean"
    finally:
        _cleanup_cli_log_handlers()


def test_cli_report_and_status_emit_frozen_profile_invalid_on_tampered_sha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _start_matrix_repo(tmp_path, monkeypatch, capsys)
    try:
        gen = GenerationManager(repo).get_generation("gen_001")
        assert gen is not None and gen.config_file
        _seed_complete_cohorts(Path(gen.state_dir), gen_id="gen_001", session="2026-10-14", cohorts=build_cohorts_for_config(GenerationConfig(), Path(gen.state_dir)))
        Path(gen.config_file).write_bytes(Path(gen.config_file).read_bytes() + b" ")

        assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
        assert {"code": "frozen_profile_invalid"} in json.loads(capsys.readouterr().out)["generations"][0]["diagnostics"]
        assert cli.main(["status", "--repo-root", str(repo)]) == 0 and "frozen_profile_invalid" in capsys.readouterr().out

        out_dir = tmp_path / "reports"
        for extra in (["--date", "2026-10-14"], []):
            assert cli.main(["report", "--repo-root", str(repo), "--output-dir", str(out_dir), *extra]) == 0
            capsys.readouterr()
            assert {"code": "frozen_profile_invalid"} in json.loads((out_dir / "2026-10-14-gen_001-operational-report.json").read_text(encoding="utf-8"))["diagnostics"]
    finally:
        _cleanup_cli_log_handlers()


def test_daily_pipeline_cap_normalized_prefetches_causal_caps_single_pass(tmp_path: Path) -> None:
    tickers, contracts = _sample_verified_contracts(4, [200e6, 40e6, 30e6, 20e6])
    calls: list[list[str]] = []
    live_profiles = {
        tickers[0]: {"market_cap": 200e9, "sector": "Industrials", "as_of_date": "2026-08-11"},
        tickers[1]: {"market_cap": 1e9, "sector": "Industrials", "as_of_date": "2026-08-11"},
        tickers[2]: {"market_cap": 600e6, "sector": "Industrials", "as_of_date": "2026-08-12"},
        tickers[3]: {"market_cap": 250e6, "sector": "Industrials"},
    }
    sigs, health, persisted, errs, _ = _run_govt_screen(
        tmp_path / "live", contracts, mode="cap_normalized", tickers=tickers,
        registry=_enr_registry(live_profiles, calls=calls), stage=True,
        min_award_amount=10_000_000.0, min_award_to_mcap=0.005, full_score_ratio=0.05,
    )
    assert errs == {} and len(calls) == 1 and set(tickers) <= set(calls[0])
    assert {s["ticker"] for s in sigs} == set(tickers[1:])
    assert all(not s["journal_only"] and s["metadata"]["cap_norm_status"] == "scored" for s in sigs)
    assert "cap_normalization_deferred" not in health[0].evidence and health[0].evidence["admission_manifest"]["budget"] == 3
    assert len(persisted) == 1 and persisted[0].status == "signals" and persisted[0].evidence["admission_manifest"]["budget"] == 3

    # Historical replay: ANY undated/future-dated non-causal cap fails closed unconditionally on govt_contracts (ST-M1).
    hist_profiles = {
        tickers[1]: {"market_cap": 1e9, "sector": "Industrials"},
        tickers[2]: {"market_cap": 600e6, "sector": "Industrials", "as_of_date": "2026-08-13"},
        tickers[3]: {"market_cap": 250e6, "sector": "Industrials", "as_of_date": "2026-08-11"},
    }
    h_iso: list[Any] = []
    sigs_h, _, persisted_h, _, _ = _run_govt_screen(
        tmp_path / "hist", contracts[1:], mode="cap_normalized", tickers=tickers,
        registry=_enr_registry(hist_profiles), processed_at=datetime(2026, 8, 17, 21, 0, tzinfo=timezone.utc),
        stage=True, iso_out=h_iso, min_award_amount=10_000_000.0, min_award_to_mcap=0.005, full_score_ratio=0.05,
    )
    assert h_iso == []
    assert {s["ticker"] for s in sigs_h if s["journal_only"]} == {tickers[1], tickers[2]}
    assert [s["ticker"] for s in sigs_h if not s["journal_only"]] == [tickers[3]]
    assert persisted_h[0].status == "data_failure"
    assert persisted_h[0].evidence["provider_errors"] == {"market_cap": "non_causal_market_cap"}


def test_cap_normalized_missing_market_cap_and_profile_error_health_immutability(tmp_path: Path) -> None:
    tickers, contracts = _sample_verified_contracts(2, [25e6, 15e6])
    cfg = _govt_cfg("cap_normalized")
    runner, state = _seed_runner(tmp_path / "no_enr", [_govt_cohort(tmp_path / "no_enr")], cfg, {}, tickers, registry=SimpleNamespace(get=lambda _n: None), strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
    try:
        for dead in ("_prefetch_and_apply_govt_cap_normalization", "_update_deferred_strategy_health", "_apply_deferred_govt_cap_normalization"):
            assert not hasattr(runner, dead)
        state.shared_data = {"usaspending": {"data": {"contracts": contracts}}}
        errs_no_enr = _prefetch_govt(runner, state)
        assert errs_no_enr == {t: {"status": "unavailable", "reason_code": "unavailable"} for t in tickers}
        iso: list[Any] = []
        sigs, reg, health = runner._screen_for_horizon(state.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs_no_enr, isolated_faults_out=iso)
        state.horizon_signals["3m"] = (sigs, reg, health)
        _stage_state(runner, state)
        after = runner.generation_db.read_strategy_health(state.epoch_id, session=SESSION)[0]
        assert after.status == "data_failure" and "cap_normalization_deferred" not in after.evidence
        assert after.evidence["provider_errors"] == {"yfinance_profile": "unavailable"}
        assert iso == []
        assert after.evidence["actionable_candidate_count"] == 0 and after.evidence["admission_manifest"]["budget"] == 3
        rep = build_operational_report(tmp_path / "no_enr", "gen_hook", SESSION.isoformat(), state_dir=tmp_path / "no_enr" / "state", expected_cohorts=("c_3m_100k",))
        assert rep["outcome"] == "degraded" and rep["input_coverage_valid"] is False
        with pytest.raises(ValueError, match="immutable health_id"):
            runner.generation_db.save_strategy_health(replace(health[0], status="signals"))
    finally:
        runner.close()

    _, h_err, _, errs, _ = _run_govt_screen(
        tmp_path / "err_enr", contracts, mode="cap_normalized", tickers=tickers,
        registry=_enr_registry({}, error=SourceFetchError("yahoo profile 503", reason_code="http_error")),
    )
    assert set(errs) == set(tickers) and h_err[0].status == "data_failure"
    assert h_err[0].evidence["provider_errors"] == {"yfinance_profile": "unavailable"} and h_err[0].evidence["non_actionable_reasons"] == ["missing_market_cap"]


def test_cap_normalized_single_pass_preserves_model_deadline_exhausted_and_coverage(tmp_path: Path) -> None:
    tickers, contracts = _sample_verified_contracts(1, [20e6])
    for label, mcap, expect_kept in (("filtered_empty", 500e9, 0), ("surviving_kept", 500e6, 1)):
        sigs, health, _, _, _ = _run_govt_screen(
            tmp_path / label, contracts, mode="cap_normalized", tickers=tickers,
            caps={tickers[0]: {"market_cap": mcap, "as_of_date": SESSION.isoformat()}},
            min_award_amount=1_000_000.0, min_award_to_mcap=0.005, full_score_ratio=0.05,
        )
        held_sigs, held_health = hold_incomplete_model_sample(sigs, health, incomplete=True)
        assert len(held_sigs) == expect_kept
        if expect_kept:
            assert held_sigs[0]["journal_only"] is True and held_sigs[0]["metadata"]["non_actionable_reason"] == "model_sample_incomplete"
        rec = held_health[0]
        assert rec.status == "data_failure" and rec.evidence["provider_errors"]["analysis"] == "model_deadline_exhausted"
        assert rec.evidence["model_coverage"] == {"complete": False, "reason": "model_deadline_exhausted"}
        assert rec.evidence["actionable_candidate_count"] == 0 and "cap_normalization_deferred" not in rec.evidence and rec.evidence["admission_manifest"]["budget"] == 3


def test_cap_normalized_single_pass_empty_unverified_blocked_and_prior_zero_profile_fetches(tmp_path: Path) -> None:
    tickers, verified = _sample_verified_contracts(1, [25e6])
    unv = _award("UNV-1", uei="", amount=30e6, status="missing_native_recipient")
    prior_ek = canonical_event_key("govt_contracts", tickers[0], {"source": "usaspending", "award_key": verified[0]["award_key"], "award_id": verified[0]["award_id"]}, SESSION)
    for label, contracts, blocked, prior_eks, exp_reasons in (
        ("empty", [], (tickers[0],), (), None),
        ("unverified_only", [unv], (tickers[0],), (), ["unverified_recipient_issuer"]),
        ("blocked_only", verified, (tickers[0],), (), None),
        ("prior_evaluated_only", verified, (), (prior_ek,), None),
    ):
        calls: list[list[str]] = []
        sigs, _, persisted, _, state = _run_govt_screen(
            tmp_path / label, contracts, mode="cap_normalized", cov=_cov(),
            registry=_enr_registry({}, calls=calls), blocked=blocked, prior_eks=prior_eks, stage=True,
        )
        assert calls == [] and state.shared_data["market_caps"] == {} and sigs == [], label
        p = persisted[0]
        assert p.status == "legitimate_no_event" and "cap_normalization_deferred" not in p.evidence
        assert p.evidence["admission_manifest"]["budget"] == 3 and p.evidence.get("non_actionable_reasons") == exp_reasons
        if label == "unverified_only":
            assert p.signal_count == 0 and p.evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1 and p.evidence["actionable_candidate_count"] == 0


def test_daily_pipeline_forwards_min_award_amount_in_absolute_legacy_mode(tmp_path: Path) -> None:
    tickers, contracts = _sample_verified_contracts(2, [15e6, 30e6])
    sigs, health, _, _, _ = _run_govt_screen(tmp_path, contracts, mode="absolute_legacy", tickers=tickers, min_award_amount=25_000_000.0)
    assert [s["ticker"] for s in sigs] == [tickers[1]] and health[0].status == "signals" and "cap_normalization_deferred" not in health[0].evidence


def test_cap_normalized_preserves_strategy_defect_on_malformed_input_and_uses_real_budget(tmp_path: Path) -> None:
    class BoomGovt(GovtContractsStrategy):
        def screen(self, data: dict, date: str, params: dict):
            raise RuntimeError("crosswalk boom")

    sigs, health, _, errs, state = _run_govt_screen(tmp_path / "boom", ["not-a-mapping"], mode="cap_normalized", registry=SimpleNamespace(get=lambda _n: None), strategies=[BoomGovt()])
    assert errs == {} and state.shared_data["market_caps"] == {} and sigs == []
    assert health[0].status == "strategy_defect" and (health[0].evidence["error_type"], health[0].evidence["error"]) == ("RuntimeError", "crosswalk boom")
    assert "cap_normalization_deferred" not in health[0].evidence and "admission_manifest" not in health[0].evidence

    tickers, contracts = _sample_verified_contracts(4, [40e6, 35e6, 30e6, 25e6])
    supplied = {t: {"market_cap": 500e6, "as_of_date": SESSION.isoformat()} for t in tickers}
    calls: list[list[str]] = []
    sigs_s, health_s, _, _, _ = _run_govt_screen(tmp_path / "supplied", contracts, mode="cap_normalized", inline_caps=supplied, tickers=tickers, registry=_enr_registry({}, calls=calls))
    assert calls == [] and len(sigs_s) == 3 and health_s[0].evidence["admission_manifest"]["budget"] == 3 and "cap_normalization_deferred" not in health_s[0].evidence


def test_single_pass_cap_norm_matches_legacy_unverified_counts_and_retained_late(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tickers, verified = _sample_verified_contracts(1, [30e6])
    unv = _award("UNV-MIX-1", uei="", amount=30e6, status="missing_native_recipient")
    prev_day = (SESSION - timedelta(days=1)).isoformat()
    retained_sig = {
        "ticker": "LMT", "strategy": "govt_contracts", "direction": "long", "score": 0.80, "raw_signal_score": 0.80, "journal_only": False,
        "metadata": {"source": "usaspending", "award_id": "AWD-RET-1", "award_key": "KEY-RET-1", "base_obligation_date": prev_day, "observed_at": f"{prev_day}T21:30:00Z", "retained_from_signal_id": "sig-ret-1"},
    }
    caps = {tickers[0]: {"market_cap": 500e6, "as_of_date": SESSION.isoformat()}}
    summary = lambda rec, ss: (rec.signal_count, rec.evidence["discovered_count"], rec.evidence["admitted_count"], rec.evidence["actionable_candidate_count"], rec.status, rec.evidence.get("non_actionable_reasons"), len(ss))

    for label, contracts, expected in (
        ("unverified_only", [unv], (0, 0, 0, 0, "legitimate_no_event", ["unverified_recipient_issuer"], 0)),
        ("mixed", [verified[0], unv], (1, 1, 1, 1, "signals", ["unverified_recipient_issuer"], 1)),
    ):
        leg_sigs, leg_h, _, _, _ = _run_govt_screen(tmp_path / label / "leg", contracts, mode="absolute_legacy", cov=_cov(), tickers=tickers)
        assert summary(leg_h[0], leg_sigs) == expected, label

        r_cap, s_cap = _seed_runner(tmp_path / label / "cap", [_govt_cohort(tmp_path / label)], _govt_cfg("cap_normalized"), {}, tickers, registry=_enr_registry(caps), strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
        try:
            s_cap.shared_data = {"usaspending": {"data": {"contracts": contracts}, "coverage": _cov()}}
            errs = _prefetch_govt(r_cap, s_cap)
            cap_sigs, _, cap_h = r_cap._screen_for_horizon(s_cap.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs)
            assert summary(cap_h[0], cap_sigs) == expected, label
            ret_obj = SimpleNamespace(signal_id="sig-ret-1", strategy="govt_contracts", ticker="LMT", direction="long", observed_at=datetime.fromisoformat(f"{prev_day}T21:30:00+00:00"))
            monkeypatch.setattr(r_cap.cohorts[0].ledger, "read_pending_cutoff_late_signals", lambda *_a: [(ret_obj, {"signal": json.loads(json.dumps(retained_sig))}, {})])
            comb_sigs, comb_h = r_cap._include_retained_late_signals(SESSION, s_cap.epoch_id, "3m", cap_sigs, cap_h)
            assert comb_h[0].evidence["retained_late_candidates"] == 1
            _sc.validate_phase2_signals(comb_sigs, SESSION)
        finally:
            r_cap.close()


def test_single_pass_cap_norm_excludes_unverified_above_budget_without_data_failure(tmp_path: Path) -> None:
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(3, [40e6, 35e6, 30e6])
    unv = _award("UNV-EXCL-1", uei="ZZZZZZZZZZZZ", amount=50e6, status="search_recipient")
    contracts = [*verified, unv]
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}
    snap = lambda rec, ss: (rec.status, rec.signal_count, rec.evidence["discovered_count"], rec.evidence["admitted_count"], rec.evidence["excluded_count"], rec.evidence.get("provider_errors"), rec.evidence.get("non_actionable_reasons"), len(ss))
    expected = ("signals", 3, 3, 3, 1, None, ["unverified_recipient_issuer"], 3)

    for label, kw in (("leg", {"mode": "absolute_legacy"}), ("inl", {"mode": "cap_normalized", "inline_caps": caps}), ("pre", {"mode": "cap_normalized", "caps": caps})):
        sigs, h, _, _, _ = _run_govt_screen(tmp_path / label, contracts, cov=_cov(), tickers=tickers, **kw)
        assert snap(h[0], sigs) == expected and "cap_normalization_deferred" not in h[0].evidence

    _, u_h, _, _, _ = _run_govt_screen(tmp_path / "unv", [unv], mode="cap_normalized", cov=_cov(), caps=caps)
    assert u_h[0].status == "legitimate_no_event" and u_h[0].evidence["non_actionable_reasons"] == ["unverified_recipient_issuer"] and u_h[0].evidence["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1

    d_sigs, d_h, _, _, _ = _run_govt_screen(tmp_path / "dl", contracts, mode="cap_normalized", caps=caps, tickers=tickers)
    _, d_fin = hold_incomplete_model_sample(d_sigs, d_h, incomplete=True)
    assert d_fin[0].status == "data_failure" and d_fin[0].evidence["provider_errors"] == {"analysis": "model_deadline_exhausted"} and d_fin[0].evidence["actionable_candidate_count"] == 0


def test_single_pass_cap_norm_preserves_retained_late_signals_without_remcap_or_budget_displacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert_worktree_import()
    tickers, all_contracts = _sample_verified_contracts(4, [40e6, 20e6, 20e6, 20e6])
    ret_ticker, fresh_tickers, fresh_contracts = tickers[0], tickers[1:], all_contracts[1:]
    prev_day = (SESSION - timedelta(days=1)).isoformat()
    retained_sig = {
        "ticker": ret_ticker, "strategy": "govt_contracts", "direction": "long", "score": 0.80, "raw_signal_score": 0.80, "journal_only": False,
        "metadata": {
            "source": "usaspending", "award_id": "AWD-PREV-1", "award_key": "KEY-PREV-1", "base_obligation_date": prev_day,
            "observed_at": f"{prev_day}T21:30:00Z", "contract_amount": 40e6, "scoring_mode": "cap_normalized",
            "cap_norm_status": "scored", "market_cap": 1e9, "award_to_mcap": 0.04, "cap_tier": "small",
            "as_of_date": prev_day, "issuer_attribution": {"verified": True, "ticker": ret_ticker}, "retained_from_signal_id": "sig-prev-1",
        },
    }
    for label, ret_today_mcap in (("case_a_below_threshold", 10e9), ("case_b_higher_score", 0.5e9)):
        pmap = {ret_ticker: {"market_cap": ret_today_mcap, "as_of_date": SESSION.isoformat()}, **{t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in fresh_tickers}}
        fetched: list[list[str]] = []
        runner, state = _seed_runner(tmp_path / label, [_govt_cohort(tmp_path / label)], _govt_cfg("cap_normalized"), {}, tickers, registry=_enr_registry(pmap, calls=fetched), strategies=[GovtContractsStrategy()], processed_at=session_close(SESSION))
        try:
            state.shared_data = {"usaspending": {"data": {"contracts": fresh_contracts}}}
            errs = _prefetch_govt(runner, state)
            sigs, _, health = runner._screen_for_horizon(state.shared_data, SESSION.isoformat(), "3m", govt_profile_errors=errs)
            ret_obj = SimpleNamespace(signal_id="sig-ret-1", strategy="govt_contracts", ticker=ret_ticker, direction="long", observed_at=datetime.fromisoformat(f"{prev_day}T21:30:00+00:00"))
            monkeypatch.setattr(runner.cohorts[0].ledger, "read_pending_cutoff_late_signals", lambda *_a: [(ret_obj, {"signal": json.loads(json.dumps(retained_sig))}, {})])
            final_sigs, final_h = runner._include_retained_late_signals(SESSION, state.epoch_id, "3m", sigs, health)
            assert fetched == [sorted(fresh_tickers)]
            by_tk = {s["ticker"]: s for s in final_sigs}
            assert set(by_tk) == {ret_ticker, *fresh_tickers}
            assert by_tk[ret_ticker] == {**retained_sig, "metadata": {**retained_sig["metadata"], "retained_from_signal_id": "sig-ret-1"}}
            assert all(by_tk[t]["score"] == pytest.approx(0.40) and by_tk[t]["journal_only"] is False for t in fresh_tickers)
            rec = final_h[0]
            assert (rec.status, rec.evidence["discovered_count"], rec.evidence["admitted_count"], rec.evidence["excluded_count"], rec.evidence["retained_late_candidates"]) == ("signals", 3, 3, 0, 1)
            assert "cap_normalization_deferred" not in rec.evidence
            _sc.validate_phase2_signals(final_sigs, SESSION)
        finally:
            runner.close()


def test_govt_contracts_verified_no_listed_target_and_partial_crosswalk(tmp_path: Path) -> None:
    """Reviewed private contractors stay healthy; unverified/partial crosswalk rules work identically in both modes."""
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    priv1 = _award("PRIV-REV-1", uei="SQLVDBFQ4SD8", amount=95e6, name="REVIEWED PRIVATE 1")
    priv2 = _award("PRIV-REV-2", uei="DMFWBVTL9324", amount=85e6, name="REVIEWED PRIVATE 2")
    small_unv = _award("UNV-SMALL-1", uei="ZZZZZZZZZZZZ", amount=20e6, name="UNREVIEWED SMALL LLC")
    large_unv = _award("UNV-LARGE-1", uei="ZZZZZZZZZZZZ", amount=120e6, name="UNREVIEWED LARGE LLC")
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}
    complete_cov = _cov(attr_complete=True, unresolved=0)
    partial_cov = _cov(resolved=8, verified=1, verified_no_listed_target=7, crosswalk_version="reviewed_2026-10-22")
    capped_cov = _cov(resolved=8, unresolved=3, verified=1, verified_no_listed_target=7, crosswalk_version="reviewed_2026-10-22", detail_lookups_performed=2, detail_lookups_skipped=2, max_detail_lookups=2)

    # Healthy cases: complete_cov (mix/priv/cap) and partial/capped_cov (both modes)
    for tag, mode, contracts, cov, exp_status, exp_priv, exp_act, exp_unv_ids in (
        ("mix", "absolute_legacy", [*verified, priv1], complete_cov, "signals", 1, 1, None),
        ("priv", "absolute_legacy", [priv1], complete_cov, "legitimate_no_event", 1, 0, None),
        ("cap", "cap_normalized", [*verified, priv1], complete_cov, "signals", 1, 1, None),
        ("p_leg", "absolute_legacy", [*verified, priv1, priv2, small_unv], partial_cov, "signals", 2, 1, None),
        ("p_cap", "cap_normalized", [*verified, priv1, priv2], partial_cov, "signals", 2, 1, None),
        ("p_cap_ex", "cap_normalized", [*verified, priv1, priv2, small_unv], partial_cov, "signals", 2, 1, None),
        ("ad_leg", "absolute_legacy", [*verified, priv1, large_unv], partial_cov, "signals", 1, 1, ["UNV-LARGE-1"]),
        ("ad_cap", "cap_normalized", [*verified, priv1, large_unv], partial_cov, "signals", 1, 1, ["UNV-LARGE-1"]),
        ("sk_leg", "absolute_legacy", [*verified, priv1, priv2, small_unv], capped_cov, "signals", 2, 1, None),
        ("sk_cap", "cap_normalized", [*verified, priv1, priv2], capped_cov, "signals", 2, 1, None),
    ):
        _, h, _, _, _ = _run_govt_screen(tmp_path / tag, contracts, mode=mode, cov=cov, caps=caps if mode == "cap_normalized" else None, tickers=tickers)
        ev = h[0].evidence
        assert h[0].status == exp_status and "provider_errors" not in ev, tag
        assert ev["admission_manifest"]["scope_exclusions"]["verified_no_listed_target"] == exp_priv and ev["actionable_candidate_count"] == exp_act, tag
        if exp_unv_ids is not None:
            assert ev["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
            assert ev["unreviewed_award_count"] == 1 and ev["unreviewed_award_ids"] == exp_unv_ids

    # Fail-closed cases: complete_cov contradiction, lookup_failures>0, lookup_failed, lookup_skipped
    for tag, contracts, cov in (
        ("unv_complete", [*verified, _award("UNV-1", uei="ZZZZZZZZZZZZ", amount=95e6)], complete_cov),
        ("bad_cov", [*verified, priv1], _cov(lookup_failures=1)),
        ("cand_fail", [*verified, {**priv1, "recipient_identity_status": "lookup_failed"}], partial_cov),
        ("cand_skip", [*verified, {**priv1, "recipient_identity_status": "lookup_skipped"}], capped_cov),
    ):
        _, h, _, _, _ = _run_govt_screen(tmp_path / tag, contracts, mode="absolute_legacy", cov=cov, tickers=tickers)
        assert h[0].status == "data_failure" and h[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, tag


def _stub_govt(metadata: dict[str, Any], mutate: Any) -> Any:
    class _Stub:
        name, data_sources = "govt_contracts", ("usaspending",)
        def get_default_params(self, horizon: str = "3m") -> dict[str, Any]: return {}
        def screen(self, _data: Any, trading_date: str, _params: Any) -> list[Candidate]:
            cand = Candidate("", trading_date, "long", 0.2, journal_only=True, metadata=json.loads(json.dumps(metadata)))
            if mutate is not None:
                mutate(cand)
            return [cand]
    return _Stub()


@pytest.mark.parametrize("label,mutate", [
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
])
def test_tampered_verified_no_listed_target_fails_closed(tmp_path: Path, label: str, mutate: Any) -> None:
    assert_worktree_import()
    meta = {
        "source": "usaspending", "non_actionable_reason": "verified_no_listed_target",
        "issuer_attribution": {"status": "verified_no_listed_target", "resolved": True, "verified": False, "reason": "verified_no_listed_target", "crosswalk_version": "reviewed_2026-10-22"},
    }
    _, health, _, _, _ = _run_govt_screen(tmp_path / label, [], cov=_cov(attr_complete=True, unresolved=0), strategies=[_stub_govt(meta, mutate)])
    assert health[0].status == "data_failure" and health[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label


@pytest.mark.parametrize("label,bad_cov", [
    ("missing_coverage_key", ...), ("null_coverage", None), ("non_mapping_coverage", "corrupted"), ("empty_coverage", {}),
    ("missing_window_complete", {"mode": "exhaustive_window", "issuer_attribution": {"complete": False, "lookup_failures": 0, "unresolved": 1}}),
    ("window_incomplete_with_complete_attr", _cov(complete=False, attr_complete=True, unresolved=0)),
    ("window_incomplete_with_partial_attr", _cov(complete=False)),
    ("missing_issuer_attribution", {"mode": "exhaustive_window", "complete": True}),
    ("non_mapping_issuer_attribution", {"mode": "exhaustive_window", "complete": True, "issuer_attribution": "corrupted"}),
    ("missing_attr_complete", {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"lookup_failures": 0, "unresolved": 0}}),
    ("missing_lookup_failures_when_complete", {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": True, "unresolved": 0}}),
    ("missing_unresolved_when_complete", {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": True, "lookup_failures": 0}}),
    ("lookup_failures_nonzero", _cov(lookup_failures=1)),
    ("lookup_failures_negative", _cov(lookup_failures=-1)),
    ("lookup_failures_float_zero", _cov(lookup_failures=0.0)),
    ("lookup_failures_nan", _cov(lookup_failures=float("nan"))),
    ("lookup_failures_missing_when_incomplete", {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "unresolved": 1}}),
    ("lookup_failures_bool", _cov(lookup_failures=False)),
    ("incomplete_attr_zero_unresolved", _cov(unresolved=0)),
    ("incomplete_attr_negative_unresolved", _cov(unresolved=-1)),
    ("incomplete_attr_missing_unresolved", {"mode": "exhaustive_window", "complete": True, "issuer_attribution": {"complete": False, "lookup_failures": 0}}),
    ("incomplete_attr_bool_unresolved", _cov(unresolved=True)),
    ("complete_attr_nonzero_unresolved", _cov(attr_complete=True, unresolved=1)),
    ("detail_lookups_skipped_negative", _cov(detail_lookups_skipped=-1)),
    ("detail_lookups_skipped_bool_true", _cov(detail_lookups_skipped=True)),
    ("detail_lookups_skipped_bool_false", _cov(detail_lookups_skipped=False)),
    ("detail_lookups_skipped_float", _cov(detail_lookups_skipped=0.0)),
    ("detail_lookups_skipped_none", _cov(detail_lookups_skipped=None)),
    ("detail_lookups_skipped_str", _cov(detail_lookups_skipped="2")),
    ("complete_attr_nonzero_detail_lookups_skipped", _cov(attr_complete=True, unresolved=0, detail_lookups_skipped=1)),
    ("detail_lookups_skipped_exceeds_unresolved", _cov(detail_lookups_skipped=2)),
])
def test_govt_contracts_verified_no_listed_target_coverage_fail_closed(tmp_path: Path, label: str, bad_cov: Any) -> None:
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    contracts = [*verified, _award("PRIV-REV-1", uei="SQLVDBFQ4SD8", amount=95e6)]
    _, h_leg, _, _, _ = _run_govt_screen(tmp_path / label / "leg", contracts, mode="absolute_legacy", cov=bad_cov, tickers=tickers)
    assert h_leg[0].status == "data_failure" and h_leg[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label

    if label in {"missing_coverage_key", "lookup_failures_nonzero", "window_incomplete_with_partial_attr", "incomplete_attr_zero_unresolved", "detail_lookups_skipped_negative", "detail_lookups_skipped_exceeds_unresolved"}:
        caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}
        _, h_cap, _, _, _ = _run_govt_screen(tmp_path / label / "cap", contracts, mode="cap_normalized", cov=bad_cov, caps=caps, tickers=tickers)
        assert h_cap[0].status == "data_failure" and h_cap[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, label


@pytest.mark.parametrize("identity_status", ["native_award_verified", "search_recipient", "missing_native_recipient"])
def test_govt_contracts_clean_unverified_scope_skip_both_modes_and_quiet_anomaly(tmp_path: Path, identity_status: str) -> None:
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    unv = _award("UNV-CLEAN-1", uei="" if identity_status == "missing_native_recipient" else "ZZZZZZZZZZZZ", amount=120e6, status=identity_status)
    cov_plain = _cov(resolved=1, verified=1, verified_no_listed_target=0, crosswalk_version="reviewed_2026-10-22")
    cov_skip = _cov(resolved=1, unresolved=3, verified=1, verified_no_listed_target=0, crosswalk_version="reviewed_2026-10-22", detail_lookups_performed=2, detail_lookups_skipped=2, max_detail_lookups=2)
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}

    for case_name, contracts, cov, exp_act in (("mixed_plain", [*verified, unv], cov_plain, 1), ("unverified_only", [unv], cov_plain, 0), ("mixed_with_valid_skip", [*verified, unv], cov_skip, 1)):
        exp_status = "legitimate_no_event" if case_name == "unverified_only" else "signals"
        for mode in ("absolute_legacy", "cap_normalized"):
            sigs, h, _, _, _ = _run_govt_screen(tmp_path / identity_status / case_name / mode, contracts, mode=mode, cov=cov, caps=caps if mode == "cap_normalized" else None, tickers=tickers)
            ev = h[0].evidence
            assert h[0].status == exp_status and "provider_errors" not in ev and len(sigs) == exp_act
            assert ev["non_actionable_reasons"] == ["unverified_recipient_issuer"] and ev["admission_manifest"]["scope_exclusions"]["unverified_recipient_issuer"] == 1
            assert (ev["actionable_candidate_count"], ev["unreviewed_award_count"], ev["unreviewed_award_ids"]) == (exp_act, 1, ["UNV-CLEAN-1"])
            assert "cap_normalization_deferred" not in ev


@pytest.mark.parametrize("label,kind,cov", [
    ("lookup_failures_nonzero", "clean_unv", _cov(lookup_failures=1)),
    ("candidate_lookup_failed", "lookup_failed", _cov()),
    ("candidate_lookup_skipped", "lookup_skipped", _cov(unresolved=2, detail_lookups_skipped=1)),
    ("uei_issuer_conflict", "uei_conflict", _cov()),
    ("listed_vs_private_conflict", "listed_private_conflict", _cov()),
    ("unresolved_zero_contradiction", "clean_unv", _cov(attr_complete=True, unresolved=0)),
    ("detail_lookups_skipped_exceeds_unresolved", "clean_unv", _cov(detail_lookups_skipped=2)),
    ("detail_lookups_skipped_equals_unresolved_with_clean_unv", "clean_unv", _cov(detail_lookups_skipped=1)),
    ("two_unverified_exceeds_unresolved_one", "two_clean_unv", _cov()),
    ("missing_coverage", "clean_unv", ...),
    ("window_incomplete", "clean_unv", _cov(complete=False)),
    ("lookup_failures_bool", "clean_unv", _cov(lookup_failures=False)),
    ("detail_lookups_skipped_negative", "clean_unv", _cov(unresolved=2, detail_lookups_skipped=-1)),
    ("detail_lookups_skipped_bool", "clean_unv", _cov(unresolved=2, detail_lookups_skipped=True)),
])
def test_govt_contracts_unverified_issuer_fail_closed_matrix(tmp_path: Path, label: str, kind: str, cov: Any) -> None:
    assert_worktree_import()
    tickers, verified = _sample_verified_contracts(1, [40e6])
    base = _award("UNV-FC-1", uei="ZZZZZZZZZZZZ", amount=120e6)
    extras = {
        "clean_unv": [base],
        "two_clean_unv": [base, {**base, "award_id": "UNV-FC-2", "award_key": "KEY-UNV-FC-2", "amount": 110e6}],
        "lookup_failed": [{**base, "recipient_identity_status": "lookup_failed"}],
        "lookup_skipped": [{**base, "recipient_identity_status": "lookup_skipped"}],
        "uei_conflict": [{**base, "recipient_uei": "WZWRLY4G3PL8", "parent_recipient_uei": "ZFN2JJXBLZT3"}],
        "listed_private_conflict": [{**base, "recipient_uei": "WZWRLY4G3PL8", "parent_recipient_uei": "SQLVDBFQ4SD8"}],
    }[kind]
    caps = {t: {"market_cap": 1e9, "as_of_date": SESSION.isoformat()} for t in tickers}
    for mode in ("absolute_legacy", "cap_normalized"):
        _, h, _, _, _ = _run_govt_screen(tmp_path / label / mode, [*verified, *extras], mode=mode, cov=cov, caps=caps if mode == "cap_normalized" else None, tickers=tickers)
        assert h[0].status == "data_failure" and h[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"}, (label, mode)
        assert "unreviewed_award_ids" not in h[0].evidence and "unreviewed_award_count" not in h[0].evidence


@pytest.mark.parametrize("label,mutate", [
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
])
def test_tampered_unverified_recipient_issuer_fails_closed(tmp_path: Path, label: str, mutate: Any) -> None:
    assert_worktree_import()
    meta = {
        "source": "usaspending", "award_id": "UNV-STUB-1", "recipient_identity_status": "native_award_verified",
        "non_actionable_reason": "unverified_recipient_issuer",
        "issuer_attribution": {"status": "unresolved", "resolved": False, "verified": False, "reason": "unverified_recipient_issuer"},
    }
    _, health, _, _, _ = _run_govt_screen(tmp_path / label, [], cov=_cov(), strategies=[_stub_govt(meta, mutate)])
    if mutate is None:
        assert health[0].status == "signals" and "provider_errors" not in health[0].evidence and health[0].evidence["unreviewed_award_ids"] == ["UNV-STUB-1"]
    else:
        assert health[0].status == "data_failure" and health[0].evidence["provider_errors"] == {"analysis": "required_evidence_unavailable"} and "unreviewed_award_ids" not in health[0].evidence
