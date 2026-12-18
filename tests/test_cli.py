"""Tests for the EventEdge CLI (`start`, `run`, `status`, `report`, `retire`, `check-sources`) and systemd units."""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from tradingagents import cli
from tradingagents.strategies._io import CANONICAL_COHORTS
from tradingagents.strategies.config import GenerationConfig
from tradingagents.strategies.event_identity import ACTIVE_STRATEGY_NAMES
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


def _git_env() -> dict[str, str]:
    return {
        **os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "CLI Test", "GIT_AUTHOR_EMAIL": "cli@example.invalid",
        "GIT_COMMITTER_NAME": "CLI Test", "GIT_COMMITTER_EMAIL": "cli@example.invalid",
    }


def _init_git_repo(repo: Path) -> str:
    env = _git_env()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=env)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=env).stdout.strip()


def _seed_complete_session(
    state_dir: Path,
    *,
    gen_id: str,
    session: str,
    epoch_id: str = "epoch_001",
    equity: str = "10000.00",
    degraded: bool = False,
) -> None:
    db = GenerationDB(state_dir / GENERATION_DB_FILENAME)
    ts = f"{session}T22:00:00+00:00"
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO metric_epochs (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json) VALUES (?, ?, 2, 'active', ?, NULL, '{}')",
            (epoch_id, gen_id, session),
        )
        for cid in CANONICAL_COHORTS:
            conn.execute("INSERT OR IGNORE INTO cash_events (cash_event_id, cohort_id, session, event_type, amount, effective_at, detail) VALUES (?, ?, ?, 'opening', ?, '1970-01-01T00:00:00', 'opening cash')", (f"open:{cid}", cid, session, equity))
            conn.execute("INSERT OR REPLACE INTO session_runs (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at) VALUES (?, ?, ?, 1, '', ?, ?)", (f"sr:{cid}:{session}", cid, session, ts, ts))
            horizon = cid.split("_")[1]
            conn.execute("INSERT OR REPLACE INTO staging_runs (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest) VALUES (?, ?, ?, ?, ?, ?, '')", (f"st:{cid}:{session}", cid, session, epoch_id, f"foundation-{horizon}", ts))
            conn.execute(
                "INSERT OR REPLACE INTO account_snapshots (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash, long_market_value, short_liability, gross_exposure, net_exposure, margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity, slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost, dividend_cash, net_equity, high_water_mark, valid, invalid_reason) VALUES (?, ?, ?, ?, ?, ?, '0.00', '0.00', '0.00', '0.00', '0.00', ?, '0.00', '0.00', ?, '0.00', '0.00', '0.00', '0.00', '0.00', '0.00', ?, ?, 1, '')",
                (f"snap:{cid}:{session}", cid, epoch_id, session, ts, equity, equity, equity, equity, equity),
            )
        for horizon in ("30d", "3m", "6m", "1y"):
            pid = f"foundation-{horizon}"
            for strat in sorted(ACTIVE_STRATEGY_NAMES):
                status = "unavailable" if degraded and horizon == "30d" and strat == "weather_ag" else "legitimate_no_event"
                payload = {"policy_id": pid, "strategy": strat, "status": status, "evidence": {"provider_errors": {"noaa": "unavailable"}} if status == "unavailable" else {}}
                conn.execute("INSERT OR REPLACE INTO strategy_health (health_id, epoch_id, session, strategy, status, payload_json) VALUES (?, ?, ?, ?, ?, ?)", (f"health:{pid}:{strat}:{session}", epoch_id, session, strat, status, json.dumps(payload)))


def _cohort_results(*, degraded: bool = False, session: str = "2026-10-14") -> dict[str, dict[str, object]]:
    res: dict[str, dict[str, object]] = {
        c: {"outcome": "clean", "execution_valid": True, "staging_valid": True, "input_coverage_valid": True, "source_health_failures": [], "candidate_input_issues": []}
        for c in CANONICAL_COHORTS
    }
    if degraded:
        c0 = CANONICAL_COHORTS[0]
        res[c0] = {
            "outcome": "degraded", "degraded": True, "execution_valid": True, "staging_valid": True, "input_coverage_valid": False,
            "source_health_failures": [{"health_id": "h1", "epoch_id": "epoch_001", "session": session, "policy_id": f"policy:{c0}", "strategy": "weather_ag", "status": "unavailable", "sources": ["noaa"], "affected_cohorts": [c0]}],
            "candidate_input_issues": [],
        }
    return res


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (*cli.SECRET_ENV_ALLOWLIST, "BLOCKED_TICKERS", "FMP_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(key, raising=False)


def test_cli_help_start_circuit_breaker_and_dotenv_allowlist(tmp_path: Path, monkeypatch, capsys) -> None:
    for cmd in ([sys.executable, "-m", "tradingagents.cli", "--help"], [sys.executable, str(REPO_ROOT / "main.py"), "--help"]):
        proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
        assert proc.returncode == 0 and all(s in proc.stdout for s in ("run", "start", "retire", "status", "report", "check-sources"))

    repo = tmp_path / "repo"
    commit = _init_git_repo(repo)
    assert cli.main(["start", "missing creds", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 1
    assert "GEMINI_API_KEY" in capsys.readouterr().err and not (repo / "data" / "generations" / "manifest.json").exists()

    (repo / ".env").write_text(
        "GEMINI_API_KEY=from-dotenv\nGOOGLE_API_KEY=g\nGEMINI_BASE_URL=https://generativelanguage.googleapis.com\n"
        "ALPACA_API_KEY=a\nALPACA_SECRET_KEY=s\nFINNHUB_API_KEY=f\nFRED_API_KEY=fr\nUSDA_NASS_API_KEY=u\n"
        "BLOCKED_TICKERS=NVDA\nFMP_API_KEY=dead\nOPENAI_API_KEY=dead\n",
        encoding="utf-8",
    )
    assert cli.main(["start", "first", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    assert "Started gen_001" in capsys.readouterr().out and "BLOCKED_TICKERS" not in os.environ
    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None and gen.git_commit == commit and gen.config_sha256 == hashlib.sha256(Path(gen.config_file).read_bytes()).hexdigest()

    # 2-gen churn circuit breaker & --force-circuit-breaker override.
    assert cli.main(["start", "second", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    assert cli.main(["start", "third", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 1
    assert "circuit breaker" in capsys.readouterr().err.lower()
    assert cli.main(["start", "third forced", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo), "--force-circuit-breaker"]) == 0
    assert "Started gen_003" in capsys.readouterr().out

    # Dotenv allowlist preserves existing env (override=False).
    monkeypatch.setenv("GEMINI_API_KEY", "already-set")
    loaded = cli._load_secret_dotenv(repo)
    assert os.environ["GEMINI_API_KEY"] == "already-set" and "GEMINI_API_KEY" not in loaded
    assert not ({"BLOCKED_TICKERS", "FMP_API_KEY", "OPENAI_API_KEY"} & set(os.environ))


@pytest.mark.parametrize("outcome", ("clean", "degraded"))
def test_run_idempotent_zero_stdout_and_finally_close(tmp_path: Path, monkeypatch, capsys, outcome: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / ".env").write_text("GEMINI_API_KEY=test-secret\nBLOCKED_TICKERS=NVDA\n", encoding="utf-8")
    assert cli.main(["start", "run test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()
    state_dir = Path(GenerationManager(repo).get_generation("gen_001").state_dir)
    calls, closed = [], []

    class _FakeRunner:
        def __init__(self, _c, config, *, generation_id, **_kw):
            assert generation_id == "gen_001" and tuple(config.blocked_tickers) == ("GOOGL", "GOOG")

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self.close()

        def run_daily(self, d: str):
            calls.append(d)
            _seed_complete_session(state_dir, gen_id="gen_001", session=d, degraded=(outcome == "degraded"))
            return _cohort_results(degraded=(outcome == "degraded"), session=d)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "DailyRunner", _FakeRunner)
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
    assert capsys.readouterr().out == "" and calls == ["2026-10-14"] and closed == [True]
    rj = repo / "docs" / "reports" / "2026-10-14-gen_001-operational-report.json"
    assert json.loads(rj.read_text())["accounting_valid"] is True and len(GenerationManager(repo).get_generation("gen_001").run_history) == 1

    # Re-run is idempotent with zero duplicate history.
    before = rj.read_bytes()
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
    assert rj.read_bytes() == before and calls == ["2026-10-14"]

    # Exception still closes runner in finally.
    closed2: list[bool] = []

    class _BoomRunner:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self.close()

        def run_daily(self, _d):
            raise RuntimeError("boom")

        def close(self):
            closed2.append(True)

    monkeypatch.setattr(cli, "DailyRunner", _BoomRunner)
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-15"]) == 1 and closed2 == [True]


def test_run_lock_contention_holiday_noop_commit_drift_and_tampered_retry(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "guards", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    # Non-trading / pre-close -> _resolve_run_session returns None and run is noop.
    for dt in (datetime(2026, 10, 17, 22, 0, tzinfo=timezone.utc), datetime(2026, 11, 26, 23, 0, tzinfo=timezone.utc), datetime(2026, 10, 14, 15, 45, tzinfo=timezone.utc)):
        assert cli._resolve_run_session(None, now=dt) is None
    monkeypatch.setattr(cli, "_resolve_run_session", lambda _d, now=None: None)
    assert cli.main(["run", "--repo-root", str(repo)]) == 0 and not (repo / "docs" / "reports").exists()
    monkeypatch.undo()
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")

    # Lock contention fails closed exit 1.
    lock_path = repo / "data" / "eventedge.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = subprocess.run([sys.executable, "-m", "tradingagents.cli", "run", "--repo-root", str(repo), "--date", "2026-10-14"], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
        assert proc.returncode == 1 and "lock contended" in proc.stderr
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # Commit drift fails closed unless --allow-commit-drift.
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-am", "advance"], check=True, capture_output=True, env=_git_env())
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"]) == 1
    assert "commit drift" in capsys.readouterr().err

    state_dir = Path(GenerationManager(repo).get_generation("gen_001").state_dir)

    class _OkRunner:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def run_daily(self, d):
            _seed_complete_session(state_dir, gen_id="gen_001", session=d)
            return _cohort_results(session=d)

    monkeypatch.setattr(cli, "DailyRunner", _OkRunner)
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14", "--allow-commit-drift"]) == 0

    # Retrying already-complete session with Tier-1 violation fails closed exit 1 without mutating SQLite.
    _seed_complete_session(state_dir, gen_id="gen_001", session="2026-10-15")
    db_path = state_dir / GENERATION_DB_FILENAME
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE account_snapshots SET net_equity = '999999' WHERE session = '2026-10-15' AND cohort_id = (SELECT cohort_id FROM account_snapshots WHERE session = '2026-10-15' LIMIT 1)")
        conn.commit()
    before_bytes = db_path.read_bytes()
    monkeypatch.setattr(cli, "DailyRunner", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not invoke runner")))
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-15", "--allow-commit-drift"]) == 1
    assert "equity_conservation" in capsys.readouterr().err and db_path.read_bytes() == before_bytes
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-15", "--allow-commit-drift"]) == 1
    assert db_path.read_bytes() == before_bytes


def test_status_legacy_config_report_retire_relative_paths_and_systemd(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    commit = _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "rel", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    # Relative config/state paths + legacy retired keys work from other CWD and produce byte-identical status JSON.
    mp = repo / "data" / "generations" / "manifest.json"
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    manifest["generations"][0]["state_dir"] = "data/generations/gen_001"
    manifest["generations"][0]["config_file"] = "data/generations/gen_001/generation-config.json"
    cfg_path = repo / "data" / "generations" / "gen_001" / "generation-config.json"
    leg_cfg = {**json.loads(cfg_path.read_text(encoding="utf-8")), "cohort_layout": "matrix", "search_mode": "push", "prediction_market_enrichment": False}
    cfg_bytes = (json.dumps(leg_cfg, sort_keys=True, indent=2) + "\n").encode("utf-8")
    cfg_path.write_bytes(cfg_bytes)
    manifest["generations"][0]["config_sha256"] = hashlib.sha256(cfg_bytes).hexdigest()
    mp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    state_dir = repo / "data" / "generations" / "gen_001"
    _seed_complete_session(state_dir, gen_id="gen_001", session="2026-10-14")
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)

    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
    s1 = capsys.readouterr().out
    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
    assert s1 == capsys.readouterr().out and "checked_at" not in s1

    assert cli.main(["report", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
    assert "gen_001 2026-10-14 (clean)" in capsys.readouterr().out

    seen_cfgs: list[object] = []
    monkeypatch.setattr(cli, "check_sources", lambda cfg, s: (seen_cfgs.append(cfg), {"ok": True, "session": s or "2026-10-14", "credentials": {}, "sources": {}, "missing": []})[1])
    assert cli.main(["check-sources", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
    assert len(seen_cfgs) == 1 and isinstance(seen_cfgs[0], GenerationConfig)

    # Retire preserves DB bytes cleanly.
    db_before = (state_dir / GENERATION_DB_FILENAME).read_bytes()
    assert cli.main(["retire", "gen_001", "--repo-root", str(repo), "--reason", "superseded"]) == 0
    assert (state_dir / GENERATION_DB_FILENAME).read_bytes() == db_before
    assert GenerationManager(repo).get_generation("gen_001").status == "retired"

    # Systemd units portability & install.sh smoke test.
    sd = REPO_ROOT / "deploy" / "systemd"
    svc, tmr = (sd / "trade.service").read_text(), (sd / "trade.timer").read_text()
    assert "@REPO_ROOT@" in svc and "@RUN_USER@" in svc and "EnvironmentFile=" not in svc and "/home/hermes/trading_agents" not in svc
    assert "OnCalendar=Mon..Fri 18:00 America/New_York" in tmr and "Persistent=true" in tmr
    assert subprocess.run(["bash", "-n", str(sd / "install.sh")], capture_output=True).returncode == 0
    target_sd, stub_bin = tmp_path / "systemd", tmp_path / "bin"
    target_sd.mkdir()
    stub_bin.mkdir()
    log = tmp_path / "sc.log"
    sc = stub_bin / "systemctl"
    sc.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(log)!r}\n")
    sc.chmod(0o755)
    proc = subprocess.run(["bash", str(sd / "install.sh")], env={**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}", "REPO_ROOT": "/srv/ee", "RUN_USER": "ee", "SYSTEMD_DIR": str(target_sd)}, capture_output=True, text=True)
    assert proc.returncode == 0 and "User=ee" in (target_sd / "trade.service").read_text() and "enable --now trade.timer" in log.read_text()


def test_cli_incomplete_retry_single_history_and_stale_report_self_heal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """DC-M9 (1-shot retry writes run_history once with 300s cap) & DC-B2 (stale incomplete JSON self-heals from SQLite)."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "retry and self-heal test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)
    attempts, sleeps = [0], []

    class _RetryRunner:
        def __init__(self, *_a, **_kw) -> None:
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            pass
        def run_daily(self, trading_date: str):
            attempts[0] += 1
            staged_limit = 10 if attempts[0] == 1 else 16
            _seed_complete_session(state_dir, gen_id="gen_001", session=trading_date)
            if staged_limit < 16:
                db = GenerationDB(state_dir / GENERATION_DB_FILENAME)
                with db.transaction(immediate=True) as conn:
                    for cid in CANONICAL_COHORTS[staged_limit:]:
                        conn.execute("DELETE FROM staging_runs WHERE cohort_id = ? AND session = ?", (cid, trading_date))
            return {}

    monkeypatch.setattr(cli, "DailyRunner", _RetryRunner)
    monkeypatch.setattr(cli.time, "sleep", lambda s: sleeps.append(s))
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14", "--incomplete-retry-delay-s", "999"]) == 0
    assert attempts[0] == 2 and sleeps == [300.0]
    updated = GenerationManager(repo).get_generation("gen_001")
    assert updated is not None and len(updated.run_history) == 1 and updated.run_history[0]["retried"] is True

    # DC-B2: crash-window stale incomplete/failed/violated report JSON on disk is rebuilt from SQLite.
    report_path = repo / "docs" / "reports" / "2026-10-15-gen_001-operational-report.json"
    _seed_complete_session(state_dir, gen_id="gen_001", session="2026-10-15")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    for bad_payload in (
        {"outcome": "incomplete", "invariant_violations": []},
        {"outcome": "failed", "invariant_violations": []},
        {"outcome": "clean", "invariant_violations": ["stale_err"]},
    ):
        report_path.write_text(json.dumps(bad_payload), encoding="utf-8")
        assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-15"]) == 0
        rebuilt = json.loads(report_path.read_text(encoding="utf-8"))
        assert rebuilt["outcome"] == "clean" and rebuilt["invariant_violations"] == []
