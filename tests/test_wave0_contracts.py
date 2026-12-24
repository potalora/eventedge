"""Foundational contract tests for GenerationConfig, _io, and GenerationDB."""

from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import stat

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies._io import (
    CANONICAL_COHORTS, COHORT_HORIZONS, COHORT_SIZES, SOURCE_TAXONOMY,
    atomic_write_json, atomic_write_text, load_json_strict, open_sqlite, snapshot_sqlite,
)
from tradingagents.strategies.config import (
    ACTIVE_STRATEGIES, ConfigValidationError, GenerationConfig, read_generation_config_bytes,
)
from tradingagents.strategies.state.generation_db import (
    ALL_TABLES, COHORT_TABLES, GENERATION_DB_FILENAME, SCHEMA_VERSION, SHARED_TABLES, GenerationDB,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


class TestGenerationConfig:
    def test_gemini4_clean_profile_and_defaults_contract(self, tmp_path: Path) -> None:
        _, cfg, _ = read_generation_config_bytes(GEMINI4_PROFILE, allow_legacy_keys=False)
        assert DEFAULT_GENERATION_CONFIG.risk_gate.long_only is True
        assert DEFAULT_GENERATION_CONFIG.enabled_strategies == ACTIVE_STRATEGIES == (
            "earnings_call", "supply_chain", "govt_contracts", "weather_ag", "commodity_macro",
        )
        assert DEFAULT_GENERATION_CONFIG.paper_ledger.slippage_bps == "10"
        assert DEFAULT_GENERATION_CONFIG.paper_ledger.benchmark_symbols == ("SPY", "BIL", "VTI", "VT")

        assert cfg.execution_mode == "paper"
        assert cfg.enabled_strategies == ("earnings_call",)
        assert cfg.risk_gate.long_only is False
        assert cfg.risk_gate.global_stop_loss_pct == 0.15
        assert not hasattr(cfg, "award_attribution_policy")
        assert (cfg.thesis_model, cfg.thesis_effort) == ("gemini-4-neon", "high")
        assert (cfg.portfolio_committee_model, cfg.portfolio_committee_effort) == ("gemini-4-neon", "high")
        assert (cfg.bounded_model, cfg.bounded_effort) == ("gemini-4-hydrogen", "high")
        assert cfg.blocked_tickers == ("GOOGL", "GOOG")

        pl, pp, rd = cfg.paper_ledger, cfg.portfolio_policy, cfg.risk_discipline
        assert (pl.calendar, pl.pricing_version, pl.cost_model_version, pl.execution_clock_version) == (
            "XNYS", "raw-alpaca-sip-v1", "equity-25bps-act365-v3", "causal-xnys-open-stops-v2",
        )
        assert pl.benchmark_symbols == ("SPY", "IWM", "BIL", "VTI", "VT")
        assert (pl.slippage_bps, pl.commission_per_fill, pl.other_fee_per_fill) == ("25", "0", "0")
        assert (pl.margin_requirement, pl.existing_short_missing_borrow_rate) == ("1.50", "0.30")
        assert (pl.idle_cash_yield_rate, pl.margin_financing_rate, pl.bar_max_age_hours) == ("0", "0", 24)
        assert (pp.version, pp.annualized_volatility_floor, pp.volatility_lookback_sessions, pp.max_open_chase_pct) == (
            "portfolio_policy_v2", 0.15, 60, 0.05,
        )
        assert (rd.reentry_cooldown_days, rd.regime_vix_stressed, rd.short_conviction_threshold) == (7, 25.0, 0.60)
        assert cfg.short_selling.borrow_cost_reject_above == 0.05

        for dead_key in (
            "cache_model", "live_model", "strategist_model", "cro_model", "state_economics_policy",
            "edgar_user_agent", "regulations_api_key", "courtlistener_token", "fmp_api_key",
            "walk_forward_windows", "fast_backtest", "llm_billing_mode", "chatgpt_plan_auth_path",
            "proposals_per_strategy", "disabled_strategies",
        ):
            assert not hasattr(cfg, dead_key)
        assert not (REPO_ROOT / "configs").exists()
        assert not (REPO_ROOT / "config" / "profiles" / "gen003-clean.json").exists()
        for v in (1, 2, 3):
            assert not (REPO_ROOT / "config" / "profiles" / f"stabilization-v{v}.json").exists()

        # Roundtrip canonical JSON and expected_sha256 vs expected_file_sha256 pinning
        rt = GenerationConfig.from_dict(cfg.to_dict())
        assert rt == cfg and rt.canonical_json() == cfg.canonical_json() and rt.sha256() == cfg.sha256() and len(cfg.sha256()) == 64
        raw_sha = hashlib.sha256(GEMINI4_PROFILE.read_bytes()).hexdigest()
        assert read_generation_config_bytes(GEMINI4_PROFILE, expected_sha256=cfg.sha256(), expected_file_sha256=raw_sha)[1] == cfg
        with pytest.raises(ConfigValidationError, match="canonical sha256 mismatch"):
            read_generation_config_bytes(GEMINI4_PROFILE, expected_sha256="0" * 64)
        with pytest.raises(ConfigValidationError, match="file sha256 mismatch"):
            read_generation_config_bytes(GEMINI4_PROFILE, expected_file_sha256="f" * 64)
        compact = tmp_path / "compact.json"
        compact.write_text(cfg.canonical_json(), encoding="utf-8")
        assert read_generation_config_bytes(compact, expected_sha256=cfg.sha256())[1] == cfg

    def test_rejects_unknown_keys_and_invalid_values(self) -> None:
        base = GenerationConfig().to_dict()
        with pytest.raises(ConfigValidationError, match="unknown key"):
            GenerationConfig.from_dict({**base, "filing_research_policy": "disabled_v1"})
        for section in ("paper_ledger", "portfolio_policy", "risk_discipline", "short_selling", "risk_gate", "finnhub_reliability"):
            with pytest.raises(ConfigValidationError, match="unknown key"):
                GenerationConfig.from_dict({**base, section: {**base[section], "bogus_switch": True}})

        for override in (
            {"enabled_strategies": ["litigation"]}, {"enabled_strategies": ["earnings_call", "earnings_call"]},
            {"enabled_strategies": []}, {"llm_billing_mode": "bedrock"},
            {"llm_billing_mode": "chatgpt_plan", "chatgpt_plan_auth_path": None},
            {"chatgpt_plan_auth_path": "relative/plan-auth.json"}, {"thesis_effort": "ultra"},
            {"execution_mode": "live"}, {"blocked_tickers": ["GOOG", "GOOG"]},
            {"paper_ledger": {"calendar": "XNAS"}}, {"paper_ledger": {"slippage_bps": "-1"}},
            {"paper_ledger": {"margin_requirement": "0.50"}}, {"paper_ledger": {"bar_max_age_hours": True}},
            {"portfolio_policy": {"version": "portfolio_policy_v1"}}, {"portfolio_policy": {"max_open_chase_pct": 0.0}},
            {"portfolio_policy": {"annualized_volatility_floor": float("nan")}},
            {"risk_discipline": {"reentry_cooldown_days": True}}, {"risk_discipline": {"short_conviction_threshold": 1.5}},
            {"short_selling": {"borrow_cost_tiers": {"5": 0.05, "15": 0.01}}},
            {"short_selling": {"borrow_cost_tiers": {"bad": 0.01}}}, {"thesis_model": "sk-secret-key-1234"},
        ):
            payload = GenerationConfig().to_dict()
            for k, v in override.items():
                payload[k] = {**payload[k], **v} if isinstance(v, dict) and isinstance(payload.get(k), dict) else v
            with pytest.raises(ConfigValidationError):
                GenerationConfig.from_dict(payload)


class TestOrchestrationIO:
    def test_atomic_write_strict_json_sqlite_snapshot_and_taxonomy(self, tmp_path: Path) -> None:
        txt_path = tmp_path / "nested" / "note.txt"
        atomic_write_text(txt_path, "first")
        assert txt_path.read_text(encoding="utf-8") == "first" and stat.S_IMODE(txt_path.stat().st_mode) == 0o600
        atomic_write_text(txt_path, "second", mode=0o640)
        assert txt_path.read_text(encoding="utf-8") == "second" and stat.S_IMODE(txt_path.stat().st_mode) == 0o640
        assert [p.name for p in txt_path.parent.iterdir()] == ["note.txt"]

        json_path = tmp_path / "data.json"
        atomic_write_json(json_path, {"b": 2, "a": 1})
        assert stat.S_IMODE(json_path.stat().st_mode) == 0o600 and load_json_strict(json_path) == {"a": 1, "b": 2}
        with pytest.raises(ValueError):
            atomic_write_json(json_path, {"bad": float("nan")})
        link = tmp_path / "sym.txt"
        link.symlink_to(txt_path)
        with pytest.raises(ValueError, match="symlink"):
            atomic_write_text(link, "blocked")

        # load_json_strict file dup/symlink + NaN/Infinity
        for bad, match in (('{"a":1,"a":2}', "duplicate JSON key"), ('{"outer":{"k":1,"k":2}}', "duplicate JSON key"), ('{"x":NaN}', "invalid JSON constant"), ('{"x":Infinity}', "invalid JSON constant")):
            with pytest.raises(ValueError, match=match):
                load_json_strict(bad)
        dup_f = tmp_path / "dup.json"
        dup_f.write_text('{"x": 1, "x": 2}', encoding="utf-8")
        with pytest.raises(ValueError, match="duplicate JSON key"):
            load_json_strict(dup_f)
        sym_f = tmp_path / "sym.json"
        sym_f.symlink_to(dup_f)
        with pytest.raises(ValueError, match="symlink"):
            load_json_strict(sym_f)

        # open_sqlite pragmas, closing, readonly, rollback, active WAL snapshot
        db_path = tmp_path / "test.sqlite3"
        with open_sqlite(db_path, readonly=False, busy_timeout_ms=10000) as conn:
            captured = conn
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert (conn.execute("PRAGMA foreign_keys").fetchone()[0], conn.execute("PRAGMA synchronous").fetchone()[0], conn.execute("PRAGMA busy_timeout").fetchone()[0]) == (1, 2, 10000)
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO items VALUES (1, 'ok')")
        with pytest.raises(sqlite3.ProgrammingError):
            captured.execute("SELECT 1")
        with open_sqlite(db_path, readonly=True) as ro:
            assert ro.execute("PRAGMA query_only").fetchone()[0] == 1 and ro.execute("SELECT val FROM items WHERE id=1").fetchone()["val"] == "ok"
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("INSERT INTO items VALUES (2, 'nope')")
        with pytest.raises(RuntimeError):
            with open_sqlite(db_path, readonly=False) as conn:
                conn.execute("INSERT INTO items VALUES (2, 'rb')")
                raise RuntimeError("boom")
        with open_sqlite(db_path, readonly=True) as ro:
            assert ro.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1

        dst = tmp_path / "backups" / "snap.sqlite3"
        with open_sqlite(db_path, readonly=False) as w:
            w.execute("INSERT INTO items VALUES (2, 'wal')")
            w.commit()
            assert snapshot_sqlite(db_path, dst) == dst
        assert stat.S_IMODE(dst.stat().st_mode) == 0o600
        with open_sqlite(dst, readonly=True) as sc:
            assert [(r["id"], r["val"]) for r in sc.execute("SELECT id, val FROM items ORDER BY id")] == [(1, "ok"), (2, "wal")]
        with pytest.raises(ValueError, match="distinct"):
            snapshot_sqlite(db_path, db_path)

        # Canonical cohorts and source taxonomy
        assert len(CANONICAL_COHORTS) == len(set(CANONICAL_COHORTS)) == 16
        assert COHORT_HORIZONS == ("30d", "3m", "6m", "1y") and COHORT_SIZES == ("5k", "10k", "50k", "100k")
        assert (CANONICAL_COHORTS[0], CANONICAL_COHORTS[-1]) == ("horizon_30d_size_5k", "horizon_1y_size_100k")
        assert SOURCE_TAXONOMY.accounting_sources == frozenset({"alpaca_sip", "alpaca_corporate_actions"})
        assert SOURCE_TAXONOMY.strategy_sources == frozenset({"finnhub", "yfinance_research", "usaspending", "noaa", "usda", "drought_monitor", "cftc", "fred"})
        assert SOURCE_TAXONOMY.optional_enrichment == frozenset({"yfinance_profile"})
        assert (SOURCE_TAXONOMY.tier_for("alpaca_sip"), SOURCE_TAXONOMY.tier_for("finnhub"), SOURCE_TAXONOMY.tier_for("yfinance_profile")) == ("tier1_accounting", "tier2_strategy", "tier2_optional_enrichment")
        assert SOURCE_TAXONOMY.is_tier1("alpaca_sip") and SOURCE_TAXONOMY.is_tier2("finnhub")
        for retired in ("openbb", "courtlistener", "congress", "regulations", "edgar", "finra_short_interest", "ken_french", "prediction_markets"):
            assert retired not in SOURCE_TAXONOMY.all_sources
            with pytest.raises(KeyError):
                SOURCE_TAXONOMY.tier_for(retired)


class TestGenerationDB:
    def test_schema_indexing_foreign_keys_readonly_and_snapshot(self, tmp_path: Path) -> None:
        db = GenerationDB.for_state_dir(tmp_path)
        assert db.path == tmp_path / GENERATION_DB_FILENAME and db.schema_version() == SCHEMA_VERSION and db.check_integrity() is True
        tables = db.table_names()
        assert (len(SHARED_TABLES), len(COHORT_TABLES), len(ALL_TABLES)) == (12, 17, 29) and tables == ALL_TABLES
        for retired in ("session_shared_seals", "session_phases", "session_execution_contexts", "critical_gap_markers", "bar_recoveries", "policy_audit_records", "dividend_events"):
            assert retired not in tables

        with db.connect(readonly=False) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert (conn.execute("PRAGMA foreign_keys").fetchone()[0], conn.execute("PRAGMA synchronous").fetchone()[0], conn.execute("PRAGMA busy_timeout").fetchone()[0]) == (1, 2, 10000)
            for table in sorted(COHORT_TABLES - {"exit_intent_lots", "lot_action_applications", "intent_action_adjustments"}):
                info = conn.execute(f"PRAGMA table_info({table})").fetchall()
                assert "cohort_id" in [r["name"] for r in info]
                leading = {conn.execute(f"PRAGMA index_info({idx['name']})").fetchall()[0]["name"] for idx in conn.execute(f"PRAGMA index_list({table})").fetchall() if conn.execute(f"PRAGMA index_info({idx['name']})").fetchall()}
                assert "cohort_id" in leading or [r["name"] for r in info if r["pk"] == 1] == ["cohort_id"]
            assert conn.execute("SELECT type FROM sqlite_master WHERE name = 'accounting_state'").fetchone()["type"] == "view"

        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction() as conn:
                conn.execute("INSERT INTO order_intents (intent_id, cohort_id, side, requested_qty, created_at, eligible_session, price_rule, status) VALUES ('i1', 'horizon_30d_size_5k', 'buy', 10, '2026-11-10T21:00:00+00:00', '2026-11-11', 'next_session_open', 'pending')")
                conn.execute("INSERT INTO intent_signals (cohort_id, intent_id, signal_id, signal_order) VALUES ('horizon_30d_size_5k', 'i1', 'missing_signal', 0)")
        with db.connect(readonly=True) as conn:
            assert conn.execute("SELECT COUNT(*) FROM order_intents").fetchone()[0] == 0

        db.save_regime_snapshot({"session": "2026-11-10", "overall_regime": "normal", "vix_close": 16.5})
        ro = GenerationDB.open_readonly(db.path)
        with ro.connect(readonly=True) as conn:
            rows = [(r["session"], r["regime_label"]) for r in conn.execute("SELECT session, regime_label FROM regime_snapshots")]
        assert rows == [("2026-11-10", "normal")]
        with pytest.raises(PermissionError):
            with ro.transaction():
                pass
        snap_path = tmp_path / "snapshot.sqlite3"
        db.snapshot(snap_path)
        snap_db = GenerationDB.open_readonly(snap_path)
        assert snap_db.check_integrity() is True
        with snap_db.connect(readonly=True) as conn:
            assert [(r["session"], r["regime_label"]) for r in conn.execute("SELECT session, regime_label FROM regime_snapshots")] == rows
