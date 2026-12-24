"""Dedicated PR 3 tests: frozen gen_014 read-only compat, sparse gemini4-clean config, size_order, & hard gates."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

from tests.conftest import deny_live_sockets
from tradingagents import cli
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import (
    GenerationConfig,
    RiskGateSettings,
    SIZE_PROFILES,
    read_generation_config_bytes,
)
from tradingagents.strategies.execution import (
    AccountState,
    MarketBar,
    OrderIntent,
    SignalRecord,
)
from tradingagents.strategies.execution.cost_model import PaperCostModel
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.metrics.models import MetricEpoch
from tradingagents.strategies.orchestration.generation_manager import (
    GENERATION_DB_FILENAME,
    GenerationManager,
)
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
)
from tradingagents.strategies.trading_calendar import session_close, session_open

UTC = timezone.utc
REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"
FRIDAY = date(2026, 7, 31)
MONDAY = date(2026, 8, 3)


@pytest.fixture(autouse=True)
def _block_live_network(monkeypatch: pytest.MonkeyPatch) -> None:
    deny_live_sockets(monkeypatch)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def _base_risk_ctx(
    size: str = "50k",
    *,
    policy_enabled: bool = True,
    short_eligible: bool | None = None,
    buying_power: Decimal = Decimal("50000"),
    net_equity: Decimal = Decimal("50000"),
    min_position_value: Decimal = Decimal("100"),
) -> PortfolioRiskContext:
    profile = SIZE_PROFILES[size]
    cfg = PortfolioPolicyConfig.from_size_profile(
        profile, DEFAULT_GENERATION_CONFIG.portfolio_policy
    )
    if short_eligible is not None:
        cfg = replace(cfg, short_eligible=short_eligible)
    return PortfolioRiskContext(
        portfolio_value=float(net_equity),
        cash=float(buying_power),
        positions=(),
        pending_positions=(),
        sectors={"AAPL": "Technology", "MSFT": "Technology"},
        annualized_volatility={"AAPL": 0.25, "MSFT": 0.25},
        earnings_dates={},
        short_interest={},
        borrow_available={"AAPL": True, "MSFT": True},
        margin_used=0.0,
        consumed_event_keys=frozenset(),
        config=cfg,
        policy_enabled=policy_enabled,
        net_equity=net_equity,
        buying_power=buying_power,
        cash_decimal=buying_power,
        margin_used_decimal=Decimal("0"),
        high_water_mark=net_equity,
        min_position_value=min_position_value,
    )


def test_frozen_gen014_28_table_db_and_legacy_config_run_status_and_report_readonly(
    tmp_path: Path, capsys
) -> None:
    """28-table gen_014 SQLite (no skipped_events, legacy meta_json dict) + verbose config pass status & report."""
    repo = tmp_path / "repo"
    commit = _init_git_repo(repo)
    gen_dir = repo / "data" / "generations"
    state_dir = gen_dir / "gen_014"
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / GENERATION_DB_FILENAME

    session_str = "2026-10-14"
    sess = date.fromisoformat(session_str)
    closed_at = session_close(sess)

    # Build a full matrix-style DB, record a clean session + legacy meta_json annualized_volatility dict,
    # then drop skipped_events to mirror the exact frozen 28-table gen_014 schema.
    db = GenerationDB(db_path)
    db.initialize()
    db.save_epoch(
        MetricEpoch(
            epoch_id="epoch_014",
            generation_id="gen_014",
            generation_commit=commit,
            behavior_hash="b",
            config_hash="c",
            metric_schema_version=3,
            execution_clock_version="close-v1",
            pricing_version="raw-alpaca-sip-v1",
            cost_model_version="cost-v1",
            start_session=sess,
            end_session=None,
            status="open",
            boundary_reason="started",
        )
    )
    db.save_regime_snapshot(
        {
            "overall_regime": "normal",
            "vix_level": 18.4,
            "credit_spread_bps": 320.0,
            "yield_curve_slope": 0.45,
            "session": session_str,
            "epoch_id": "epoch_014",
            "timestamp": closed_at.isoformat(),
        },
        session=sess,
        epoch_id="epoch_014",
        horizon="3m",
        execution_valid=True,
        staging_valid=True,
    )
    for strat in DEFAULT_GENERATION_CONFIG.enabled_strategies:
        db.save_strategy_health(
            classify_strategy_run(
                epoch_id="epoch_014",
                session=sess,
                policy_id="foundation-3m",
                strategy=strat,
                data_sources=(),
                candidates=[],
                provider_errors={},
                exception=None,
            )
        )
    ledger = PortfolioLedger(db, "horizon_3m_size_100k", Decimal("100000"))
    try:
        sig = SignalRecord(
            "sig-legacy-14",
            "epoch_014",
            "foundation-3m",
            "ev-legacy-14",
            "earnings_call",
            "AAPL",
            "long",
            closed_at,
            closed_at,
            sess,
            Decimal("100"),
            closed_at,
            "hash-14",
        )
        ledger.record_signal(sig)
        intent = OrderIntent(
            "intent-legacy-14",
            (sig.signal_id,),
            "horizon_3m_size_100k",
            "buy",
            10,
            closed_at,
            date(2026, 10, 15),
            "next_session_open",
            "pending",
            None,
            None,
        )
        ledger.stage_intent(
            intent,
            meta={"annualized_volatility": {"AAPL": 0.25}, "sector": "Technology"},
        )
        ledger.snapshot_account(sess, "epoch_014", closed_at)
    finally:
        ledger.close()

    from tests.test_cli import _seed_complete_session

    _seed_complete_session(state_dir, gen_id="gen_014", session=session_str, epoch_id="epoch_014")

    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE skipped_events")
        table_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
        )
        assert table_count == 28
        conn.commit()

    base_dict = DEFAULT_GENERATION_CONFIG.to_dict()
    verbose_legacy_cfg = {
        **base_dict,
        "prediction_market_enrichment": False,
        "search_mode": "push",
        "pull_max_calls": 8,
        "cohort_layout": "matrix",
        "isolated_horizon": "3m",
        "finnhub_reliability": {
            **base_dict["finnhub_reliability"],
            "rate_delay_s": 0.25,
        },
        "portfolio_policy": {
            **base_dict["portfolio_policy"],
            "max_position_risk_contribution_pct": 0.25,
        },
        "risk_gate": {
            **base_dict["risk_gate"],
            "long_only": True,
        },
    }
    cfg_path = state_dir / "generation-config.json"
    cfg_bytes = (json.dumps(verbose_legacy_cfg, indent=2) + "\n").encode("utf-8")
    cfg_path.write_bytes(cfg_bytes)
    cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()

    (gen_dir / "manifest.json").write_text(
        json.dumps(
            {
                "generations": [
                    {
                        "gen_id": "gen_014",
                        "description": "frozen gen_014",
                        "git_commit": commit,
                        "git_branch": "main",
                        "created_at": closed_at.isoformat(),
                        "state_dir": str(state_dir),
                        "worktree_path": "",
                        "status": "active",
                        "run_history": [],
                        "config_file": str(cfg_path),
                        "config_sha256": cfg_sha,
                    }
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    db_sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
    raw_status = capsys.readouterr().out
    status_out = json.loads(raw_status)
    assert status_out["generations"][0]["gen_id"] == "gen_014"
    assert status_out["generations"][0]["total_sessions"] == 1
    assert status_out["generations"][0]["diagnostics"] == []

    # Unmocked contract check: real cli.py status --json satisfies scripts/dress_rehearsal.py.
    spec = importlib.util.spec_from_file_location("dress_rehearsal_contract", REPO_ROOT / "scripts" / "dress_rehearsal.py")
    assert spec is not None and spec.loader is not None
    dr_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dr_mod)
    summary, errors = dr_mod._validate_status_json(raw_status)
    assert errors == [] and summary is not None and summary["gen_id"] == "gen_014"

    out_dir = tmp_path / "reports"
    assert (
        cli.main(
            [
                "report",
                "--repo-root",
                str(repo),
                "--gen",
                "gen_014",
                "--date",
                session_str,
                "--output-dir",
                str(out_dir),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (out_dir / f"{session_str}-gen_014-operational-report.json").is_file()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_sha_before


def test_sparse_gemini4_profile_long_only_follows_size_profiles_and_manager_freezes_resolved(
    tmp_path: Path,
) -> None:
    """Live gemini4-clean.json sets long_only=False (5k/10k long-only, 50k/100k short-eligible); Python default stays fail-closed True."""
    assert RiskGateSettings().long_only is True
    assert GenerationConfig().risk_gate.long_only is True
    for sz in ("5k", "10k", "50k", "100k"):
        sp = SIZE_PROFILES[sz]
        c_def = DEFAULT_GENERATION_CONFIG.for_size_profile(sp)
        assert c_def.risk_gate.long_only is True
        assert (
            PortfolioPolicyConfig.from_size_profile(
                sp, c_def.portfolio_policy, force_long_only=bool(c_def.risk_gate.long_only)
            ).short_eligible
            is False
        )

    raw = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
    assert set(raw.get("paper_ledger", {})) == {
        "benchmark_symbols",
        "cost_model_version",
        "slippage_bps",
    }
    assert "rate_delay_s" not in json.dumps(raw)
    assert raw["risk_gate"]["long_only"] is False

    _, cfg, _ = read_generation_config_bytes(GEMINI4_PROFILE, allow_legacy_keys=False)
    assert cfg.risk_gate.long_only is False
    for small in ("5k", "10k"):
        sp = SIZE_PROFILES[small]
        c_small = cfg.for_size_profile(sp)
        assert c_small.risk_gate.long_only is True
        assert (
            PortfolioPolicyConfig.from_size_profile(
                sp, c_small.portfolio_policy, force_long_only=bool(c_small.risk_gate.long_only)
            ).short_eligible
            is False
        )
    for large in ("50k", "100k"):
        sp = SIZE_PROFILES[large]
        c_large = cfg.for_size_profile(sp)
        assert c_large.risk_gate.long_only is False
        assert (
            PortfolioPolicyConfig.from_size_profile(
                sp, c_large.portfolio_policy, force_long_only=bool(c_large.risk_gate.long_only)
            ).short_eligible
            is True
        )

    locked = replace(cfg, risk_gate=replace(cfg.risk_gate, long_only=True))
    for sz in ("5k", "10k", "50k", "100k"):
        sp = SIZE_PROFILES[sz]
        c_locked = locked.for_size_profile(sp)
        assert c_locked.risk_gate.long_only is True
        assert (
            PortfolioPolicyConfig.from_size_profile(
                sp, c_locked.portfolio_policy, force_long_only=bool(c_locked.risk_gate.long_only)
            ).short_eligible
            is False
        )

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = GenerationManager(repo)
    info = mgr.start_generation("sparse-freeze", config_file=GEMINI4_PROFILE)
    frozen_path = Path(info.config_file)
    frozen_bytes = frozen_path.read_bytes()
    assert info.config_sha256 == hashlib.sha256(frozen_bytes).hexdigest()
    frozen_json = json.loads(frozen_bytes.decode("utf-8"))
    assert {"paper_ledger", "portfolio_policy", "risk_gate", "short_selling"}.issubset(frozen_json.keys())
    assert frozen_json["risk_gate"]["long_only"] is False


def test_retired_gen001_to_gen007_legacy_config_keys_allowed_readonly_and_rejected_strict() -> None:
    """ZO-M3: all 7 retired gen_001..gen_007 legacy config keys load with allow_legacy_keys=True and fail strict."""
    from tradingagents.strategies.config import ConfigValidationError, GenerationConfig

    base = DEFAULT_GENERATION_CONFIG.to_dict()
    legacy_payload = {
        **base,
        "chatgpt_plan_auth_path": "/legacy/auth.json",
        "llm_billing_mode": "subscription",
        "proposals_per_strategy": 5,
        "disabled_strategies": ["weather_ag"],
        "portfolio_policy": {**base["portfolio_policy"], "options_overlays_enabled": False},
        "short_selling": {
            **base["short_selling"],
            "borrow_cost_tiers": {"easy": 0.01},
            "hard_to_borrow_si_pct": 0.25,
        },
    }
    loaded = GenerationConfig.from_dict(legacy_payload, allow_legacy_keys=True)
    assert loaded == DEFAULT_GENERATION_CONFIG

    # Every single one of the 7 retired keys must be rejected individually when allow_legacy_keys=False.
    strict_cases = [
        {"chatgpt_plan_auth_path": "/legacy/auth.json"},
        {"llm_billing_mode": "subscription"},
        {"proposals_per_strategy": 5},
        {"disabled_strategies": ["weather_ag"]},
        {"portfolio_policy": {**base["portfolio_policy"], "options_overlays_enabled": False}},
        {"short_selling": {**base["short_selling"], "borrow_cost_tiers": {"easy": 0.01}}},
        {"short_selling": {**base["short_selling"], "hard_to_borrow_si_pct": 0.25}},
    ]
    for override in strict_cases:
        with pytest.raises(ConfigValidationError):
            GenerationConfig.from_dict({**base, **override}, allow_legacy_keys=False)


def test_size_order_gaps_costed_notional_and_short_deposit() -> None:
    """Verify favorable gap-down allow, adverse gap-up reject, costed notional bound, & short 0.50x BP deposit."""
    policy = PortfolioPolicy()
    cost_model = PaperCostModel()
    ctx = _base_risk_ctx("50k")
    buy_rec = TradeRecommendation("AAPL", "long", 0.10, 0.85, "beat", ["earnings_call"])

    # Favorable -8% gap-down on buy is allowed when within caps
    fav = policy.size_order(
        buy_rec,
        ctx,
        Decimal("92"),
        cost_fn=cost_model.estimate_entry_cost,
        max_qty=25,
        staged_notional=Decimal("2500"),
        adverse_gap_pct=-0.08,
    )
    assert fav.approved_qty == 25 and fav.hard_rejected is False

    # Adverse +8% gap-up on buy fails hard max_open_chase_pct gate
    adv = policy.size_order(
        buy_rec,
        ctx,
        Decimal("108"),
        cost_fn=cost_model.estimate_entry_cost,
        max_qty=25,
        staged_notional=Decimal("2500"),
        adverse_gap_pct=0.08,
    )
    assert adv.approved_qty == 0 and adv.hard_rejected is True and "max_open_chase_pct" in adv.reason

    # Costed notional bound: qty * ref + entry_cost <= max_allowed_notional
    tight_ctx = _base_risk_ctx("50k", buying_power=Decimal("8000"), net_equity=Decimal("50000"))
    costed = policy.size_order(
        buy_rec,
        tight_ctx,
        Decimal("100"),
        cost_fn=cost_model.estimate_entry_cost,
    )
    assert costed.approved_qty >= 1
    assert (
        Decimal(costed.approved_qty) * Decimal("100")
        + cost_model.estimate_entry_cost(costed.approved_qty, Decimal("100"), "buy")
        <= costed.max_allowed_notional
    )

    # Short 0.50x BP deposit: $3,000 short (30 @ $100) only consumes $1,500 BP deposit
    short_ctx = _base_risk_ctx(
        "50k", policy_enabled=False, short_eligible=True, buying_power=Decimal("2000"), net_equity=Decimal("10000")
    )
    short_rec = TradeRecommendation("MSFT", "short", 0.30, 0.85, "miss", ["earnings_call"])
    short_ok = policy.size_order(short_rec, short_ctx, Decimal("100"), max_qty=30)
    assert short_ok.approved_qty == 30 and short_ok.hard_rejected is False
    short_bp_fail = policy.size_order(
        short_rec, replace(short_ctx, pending_bp_used=Decimal("800")), Decimal("100"), max_qty=30
    )
    assert short_bp_fail.approved_qty == 0 and "buying_power" in short_bp_fail.reason


def test_execution_bridge_t1_trim_with_staged_cap_notional_and_policy_disabled_hard_gates(
    tmp_path: Path,
) -> None:
    """Verify staged_cap_notional T+1 open trim & policy_enabled=False ExecutionBridge enforcing all 6 hard gates."""
    from tests.test_gen003_signals_trading import _TrimAwareLedger

    cfg = replace(
        DEFAULT_GENERATION_CONFIG,
        total_capital=5000.0,
        risk_gate=replace(
            DEFAULT_GENERATION_CONFIG.risk_gate,
            long_only=False,
            min_position_value=100.0,
            max_position_pct=0.20,
            per_strategy_max=1,
            daily_loss_limit_pct=0.05,
            max_drawdown_pct=0.10,
        ),
        portfolio_policy=replace(
            DEFAULT_GENERATION_CONFIG.portfolio_policy,
            max_open_chase_pct=0.05,
        ),
    )
    ledger = _TrimAwareLedger(tmp_path / "bridge.db", "cohort", Decimal("5000"))
    try:
        bridge = ExecutionBridge(cfg, ledger=ledger)
        cutoff = session_close(FRIDAY)
        sig = SignalRecord(
            "sig-trim", "ep", "pol", "ev-trim", "earnings_call", "AAPL", "long",
            cutoff, cutoff, FRIDAY, Decimal("100"), cutoff, "h1",
        )
        ledger.record_signal(sig)
        rec = TradeRecommendation("AAPL", "long", 0.20, 0.85, "beat", ["earnings_call"])
        intent = bridge.stage_intent(
            rec, (sig,), ledger.account_state(), cutoff, MONDAY, meta={"staged_cap_notional": "1000"}
        )
        assert intent.requested_qty == 10

        # Open price +2% ($102, within 5% max_open_chase_pct): $1,020 > $1,000 staged_cap -> trims 10 -> 9!
        bar_mon = MarketBar("AAPL", MONDAY, Decimal("102"), Decimal("103"), Decimal("101"), Decimal("102"), "fixture", session_close(MONDAY), False)
        pol_cfg = PortfolioPolicyConfig.from_size_profile(
            replace(SIZE_PROFILES["5k"], max_position_pct=0.20), cfg.portfolio_policy
        )
        pol_ctx = PortfolioRiskContext(
            portfolio_value=5000.0, cash=5000.0, positions=(), pending_positions=(),
            sectors={"AAPL": "Technology"}, annualized_volatility={"AAPL": 0.15},
            earnings_dates={}, short_interest={}, borrow_available={}, margin_used=0.0,
            consumed_event_keys=frozenset(), config=pol_cfg,
        )
        res = bridge.execute_due_intent(
            intent,
            bar_mon,
            ledger.account_state(),
            {"processing_at": session_close(MONDAY), "portfolio_context": pol_ctx, "recommendation": rec},
            PaperCostModel(),
        )
        assert res.status == "filled" and res.fill is not None and res.fill.quantity == 9
        assert res.trimmed_at_open is True
        assert res.reason == "trimmed_at_open:requested=10,filled=9"
        assert bridge.last_open_trim is not None and bridge.last_open_trim["filled_qty"] == 9
    finally:
        ledger.close()

    # Policy-disabled (portfolio_context=None) still enforces all 6 hard gates directly via size_order!
    policy = PortfolioPolicy()
    base = _base_risk_ctx("50k", policy_enabled=False, short_eligible=False, net_equity=Decimal("10000"), buying_power=Decimal("10000"), min_position_value=Decimal("200"))
    long_rec = TradeRecommendation("MSFT", "long", 0.10, 0.85, "beat", ["earnings_call"])
    short_rec = TradeRecommendation("MSFT", "short", 0.10, 0.85, "miss", ["earnings_call"])

    assert policy.size_order(short_rec, base, Decimal("100"), max_qty=10).reason == "portfolio_policy:short_ineligible"
    assert "max_open_chase_pct" in policy.size_order(long_rec, base, Decimal("106"), max_qty=10, adverse_gap_pct=0.06).reason
    assert "per_strategy_max" in policy.size_order(long_rec, replace(base, per_strategy_max=1), Decimal("100"), max_qty=10, prior_strategy_counts={"earnings_call": 1}).reason
    assert "cooldown" in policy.size_order(long_rec, replace(base, cooling_tickers=frozenset({"MSFT"})), Decimal("100"), max_qty=10).reason
    assert "daily_loss_limit" in policy.size_order(long_rec, replace(base, daily_loss_limit_pct=0.03, session_realized_net=Decimal("-400")), Decimal("100"), max_qty=10).reason
    assert "max_drawdown" in policy.size_order(long_rec, replace(base, max_drawdown_pct=0.10, high_water_mark=Decimal("12000")), Decimal("100"), max_qty=10).reason
    assert "min_position_value" in policy.size_order(long_rec, base, Decimal("100"), max_qty=1).reason


def _write_schema_version_db(db_path: Path, version: int) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE schema_metadata (metadata_key TEXT PRIMARY KEY, metadata_value TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_metadata (metadata_key, metadata_value) VALUES ('schema_version', ?)", (str(version),))
        conn.commit()
    finally:
        conn.close()


def test_cli_status_tolerates_retired_v2_archive_and_fails_closed_on_active_or_future_schema(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Retired pre-v3 archives do not crash `cli.py status`; active v2 or future/corrupt schemas still fail closed."""
    repo = tmp_path / "mixed_repo"
    commit = _init_git_repo(repo)
    gen_dir = repo / "data" / "generations"
    legacy_dir = gen_dir / "gen_007"
    active_dir = gen_dir / "gen_014"
    _write_schema_version_db(legacy_dir / GENERATION_DB_FILENAME, 2)
    GenerationDB(active_dir / GENERATION_DB_FILENAME)

    cfg_bytes = (json.dumps(DEFAULT_GENERATION_CONFIG.to_dict(), indent=2) + "\n").encode("utf-8")
    cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()
    for d in (legacy_dir, active_dir):
        (d / "generation-config.json").write_bytes(cfg_bytes)

    manifest_path = gen_dir / "manifest.json"

    def _write_manifest(legacy_status: str) -> None:
        manifest_path.write_text(
            json.dumps(
                {
                    "generations": [
                        {
                            "gen_id": "gen_007",
                            "description": "retired v2 archive",
                            "git_commit": commit,
                            "git_branch": "main",
                            "created_at": "2026-12-01T00:00:00+00:00",
                            "state_dir": str(legacy_dir),
                            "worktree_path": "",
                            "status": legacy_status,
                            "run_history": [],
                            "config_file": str(legacy_dir / "generation-config.json"),
                            "config_sha256": cfg_sha,
                        },
                        {
                            "gen_id": "gen_014",
                            "description": "active v3 generation",
                            "git_commit": commit,
                            "git_branch": "main",
                            "created_at": "2026-12-17T00:00:00+00:00",
                            "state_dir": str(active_dir),
                            "worktree_path": "",
                            "status": "active",
                            "run_history": [],
                            "config_file": str(active_dir / "generation-config.json"),
                            "config_sha256": cfg_sha,
                        },
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    _write_manifest("retired")
    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)["generations"]
    assert [g["gen_id"] for g in payload] == ["gen_007", "gen_014"]
    assert payload[0]["legacy_schema_version"] == 2 and payload[0]["diagnostics"] == []
    assert "legacy_schema_version" not in payload[1] and payload[1]["diagnostics"] == []

    assert cli.main(["status", "--repo-root", str(repo)]) == 0
    text_out = capsys.readouterr().out
    assert "gen_007 [retired]" in text_out and "legacy_schema=v2" in text_out
    assert "gen_014 [active]" in text_out

    # Active generation with schema_version=2 must still fail closed.
    _write_manifest("active")
    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 1
    assert "schema_version: 2" in capsys.readouterr().err

    # Future, zero/negative, or corrupt DBs must fail closed even on a retired generation.
    _write_manifest("retired")
    for bad_ver in (99, 0):
        (legacy_dir / GENERATION_DB_FILENAME).unlink()
        _write_schema_version_db(legacy_dir / GENERATION_DB_FILENAME, bad_ver)
        assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 1
        assert f"schema_version: {bad_ver}" in capsys.readouterr().err

    (legacy_dir / GENERATION_DB_FILENAME).write_bytes(b"not-a-sqlite-database")
    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 1
    assert capsys.readouterr().err.strip() != ""
