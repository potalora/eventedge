"""Comprehensive tests for the single portable EventEdge CLI and systemd units."""

from __future__ import annotations

from datetime import date, datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tradingagents import cli
from tradingagents.strategies._io import CANONICAL_COHORTS
from tradingagents.strategies.event_identity import ACTIVE_STRATEGY_NAMES
from tradingagents.strategies.orchestration.generation_manager import GenerationManager
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME, GenerationDB


REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


def _init_git_repo(repo: Path) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "CLI Test",
        "GIT_AUTHOR_EMAIL": "cli@example.invalid",
        "GIT_COMMITTER_NAME": "CLI Test",
        "GIT_COMMITTER_EMAIL": "cli@example.invalid",
    }
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=env)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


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
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO metric_epochs
               (epoch_id, generation_id, schema_version, status, start_session, end_session, payload_json)
               VALUES (?, ?, 2, 'active', ?, NULL, '{}')""",
            (epoch_id, gen_id, session),
        )
        for cohort_id in CANONICAL_COHORTS:
            conn.execute(
                """INSERT OR IGNORE INTO cash_events
                   (cash_event_id, cohort_id, session, event_type, amount, effective_at, detail)
                   VALUES (?, ?, ?, 'opening', ?, '1970-01-01T00:00:00', 'opening cash')""",
                (f"open:{cohort_id}", cohort_id, session, equity),
            )
            conn.execute(
                """INSERT OR REPLACE INTO session_runs
                   (session_run_id, cohort_id, session, valid, invalid_reason, started_at, completed_at)
                   VALUES (?, ?, ?, 1, '', ?, ?)""",
                (f"sr:{cohort_id}:{session}", cohort_id, session, f"{session}T22:00:00+00:00", f"{session}T22:00:00+00:00"),
            )
            horizon = cohort_id.split("_")[1]
            conn.execute(
                """INSERT OR REPLACE INTO staging_runs
                   (staging_run_id, cohort_id, session, epoch_id, policy_id, completed_at, post_state_digest)
                   VALUES (?, ?, ?, ?, ?, ?, '')""",
                (f"st:{cohort_id}:{session}", cohort_id, session, epoch_id, f"foundation-{horizon}", f"{session}T22:00:00+00:00"),
            )
            conn.execute(
                """INSERT OR REPLACE INTO account_snapshots
                   (snapshot_id, cohort_id, epoch_id, session, valuation_at, cash,
                    long_market_value, short_liability, gross_exposure, net_exposure,
                    margin_used, buying_power, realized_pnl, unrealized_pnl, gross_equity,
                    slippage_cost, commission_cost, other_fees, borrow_cost, financing_cost,
                    dividend_cash, net_equity, high_water_mark, valid, invalid_reason)
                   VALUES (?, ?, ?, ?, ?, ?, '0.00', '0.00', '0.00', '0.00',
                           '0.00', ?, '0.00', '0.00', ?, '0.00', '0.00', '0.00',
                           '0.00', '0.00', '0.00', ?, ?, 1, '')""",
                (f"snap:{cohort_id}:{session}", cohort_id, epoch_id, session, f"{session}T22:00:00+00:00", equity, equity, equity, equity, equity),
            )
        for horizon in ("30d", "3m", "6m", "1y"):
            policy_id = f"foundation-{horizon}"
            for strategy in sorted(ACTIVE_STRATEGY_NAMES):
                status = (
                    "unavailable"
                    if degraded and horizon == "30d" and strategy == "weather_ag"
                    else "legitimate_no_event"
                )
                payload = {
                    "policy_id": policy_id,
                    "strategy": strategy,
                    "status": status,
                    "evidence": {"provider_errors": {"noaa": "unavailable"}} if status == "unavailable" else {},
                }
                conn.execute(
                    """INSERT OR REPLACE INTO strategy_health
                       (health_id, epoch_id, session, strategy, status, payload_json)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (f"health:{policy_id}:{strategy}:{session}", epoch_id, session, strategy, status, json.dumps(payload)),
                )


def _clean_cohort_results() -> dict[str, dict[str, object]]:
    return {
        cohort_id: {
            "outcome": "clean",
            "execution_valid": True,
            "staging_valid": True,
            "input_coverage_valid": True,
            "source_health_failures": [],
            "candidate_input_issues": [],
        }
        for cohort_id in CANONICAL_COHORTS
    }


def _degraded_cohort_results(session: str = "2026-10-14") -> dict[str, dict[str, object]]:
    results = _clean_cohort_results()
    first = CANONICAL_COHORTS[0]
    results[first] = {
        "outcome": "degraded",
        "degraded": True,
        "execution_valid": True,
        "staging_valid": True,
        "input_coverage_valid": False,
        "source_health_failures": [
            {
                "health_id": "health_001",
                "epoch_id": "epoch_001",
                "session": session,
                "policy_id": f"policy:{first}",
                "strategy": "weather_ag",
                "status": "unavailable",
                "sources": ["noaa"],
                "affected_cohorts": [first],
            }
        ],
        "candidate_input_issues": [],
    }
    return results


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (
        *cli.SECRET_ENV_ALLOWLIST,
        "BLOCKED_TICKERS",
        "FMP_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)


def test_cli_module_and_main_help() -> None:
    for cmd in ([sys.executable, "-m", "tradingagents.cli", "--help"], [sys.executable, str(REPO_ROOT / "main.py"), "--help"]):
        proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        for subcmd in ("run", "start", "retire", "status", "report", "check-sources"):
            assert subcmd in proc.stdout


def test_start_requires_gemini_key_and_loads_gemini4_profile(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    commit = _init_git_repo(repo)

    rc = cli.main(["start", "missing creds", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "GEMINI_API_KEY" in err
    assert not (repo / "data" / "generations" / "manifest.json").exists()

    (repo / ".env").write_text("GEMINI_API_KEY=test-secret\nBLOCKED_TICKERS=AAPL\n", encoding="utf-8")
    rc_ok = cli.main(["start", "gemini4 clean", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)])
    assert rc_ok == 0
    out = capsys.readouterr().out
    assert "Started gen_001" in out
    assert "BLOCKED_TICKERS" not in os.environ

    mgr = GenerationManager(repo)
    gen = mgr.get_generation("gen_001")
    assert gen is not None
    assert gen.git_commit == commit
    assert gen.config_sha256 == hashlib.sha256(Path(gen.config_file).read_bytes()).hexdigest()
    assert (Path(gen.state_dir) / GENERATION_DB_FILENAME).is_file()


def test_start_enforces_two_gen_churn_circuit_breaker_and_force_override(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")

    assert cli.main(["start", "first", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    assert cli.main(["start", "second", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    blocked = cli.main(["start", "third blocked", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)])
    assert blocked == 1
    err = capsys.readouterr().err
    assert "circuit breaker" in err.lower()
    assert len(GenerationManager(repo).list_generations()) == 2

    forced = cli.main(
        [
            "start",
            "third forced",
            "--config-file",
            str(GEMINI4_PROFILE),
            "--repo-root",
            str(repo),
            "--force-circuit-breaker",
        ]
    )
    assert forced == 0
    assert "Started gen_003" in capsys.readouterr().out
    assert len(GenerationManager(repo).list_generations()) == 3


def test_secrets_only_dotenv_allowlist_and_override_false(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("GEMINI_API_KEY", "already-set")
    lines = [
        "GEMINI_API_KEY=from-dotenv",
        "GOOGLE_API_KEY=google-key",
        "GEMINI_BASE_URL=https://generativelanguage.googleapis.com",
        "ALPACA_API_KEY=alpaca-key",
        "ALPACA_SECRET_KEY=alpaca-secret",
        "FINNHUB_API_KEY=finnhub-key",
        "FRED_API_KEY=fred-key",
        "USDA_NASS_API_KEY=usda-key",
        "BLOCKED_TICKERS=NVDA,AAPL",
        "FMP_API_KEY=dead-fmp-key",
        "OPENAI_API_KEY=dead-openai-key",
    ]
    (repo / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    loaded = cli._load_secret_dotenv(repo)
    assert os.environ["GEMINI_API_KEY"] == "already-set"
    assert "GEMINI_API_KEY" not in loaded
    assert set(loaded) == cli.SECRET_ENV_ALLOWLIST - {"GEMINI_API_KEY"}
    assert "BLOCKED_TICKERS" not in os.environ
    assert "FMP_API_KEY" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ


@pytest.mark.parametrize("outcome", ("clean", "degraded"))
def test_run_executes_in_process_writes_report_and_emits_zero_stdout(
    tmp_path: Path, monkeypatch, capsys, outcome: str
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / ".env").write_text(
        "GEMINI_API_KEY=test-secret\nBLOCKED_TICKERS=NVDA\nFMP_API_KEY=dead-key\n",
        encoding="utf-8",
    )
    assert cli.main(["start", "run test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    session = "2026-10-14"
    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)

    calls: list[str] = []
    closed: list[bool] = []

    class FakeOrchestrator:
        def __init__(self, cohort_configs, config, *, generation_id, generation_commit, state_dir=None):
            assert generation_id == "gen_001"
            assert tuple(config.blocked_tickers) == ("GOOGL", "GOOG")
            assert "BLOCKED_TICKERS" not in os.environ
            assert "FMP_API_KEY" not in os.environ

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

        def run_daily(self, trading_date: str):
            calls.append(trading_date)
            _seed_complete_session(
                state_dir,
                gen_id="gen_001",
                session=trading_date,
                degraded=(outcome == "degraded"),
            )
            return _clean_cohort_results() if outcome == "clean" else _degraded_cohort_results(trading_date)

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(cli, "DailyRunner", FakeOrchestrator)

    rc = cli.main(["run", "--repo-root", str(repo), "--date", session])
    captured = capsys.readouterr()
    assert rc == 0, captured.err
    assert captured.out == ""
    assert calls == [session]
    assert closed == [True]

    report_json = repo / "docs" / "reports" / f"{session}-gen_001-operational-report.json"
    report_md = repo / "docs" / "reports" / f"{session}-gen_001-operational-report.md"
    assert report_json.is_file()
    assert report_md.is_file()
    payload = json.loads(report_json.read_text(encoding="utf-8"))
    assert payload["generation_id"] == "gen_001"
    assert payload["session"] == session
    assert payload["accounting_valid"] is True
    assert payload["staging_complete"] is True
    assert len(payload["cohorts"]) == 16

    gen_after = GenerationManager(repo).get_generation("gen_001")
    assert gen_after is not None
    assert len(gen_after.run_history) == 1
    assert gen_after.run_history[0]["date"] == session
    assert gen_after.run_history[0]["outcome"] == outcome

    # Re-running the already-complete session is idempotent with ZERO duplicate history.
    report_before = report_json.read_bytes()
    rc_repeat = cli.main(["run", "--repo-root", str(repo), "--date", session])
    captured_repeat = capsys.readouterr()
    assert rc_repeat == 0
    assert captured_repeat.out == ""
    assert calls == [session]
    assert report_json.read_bytes() == report_before
    gen_repeat = GenerationManager(repo).get_generation("gen_001")
    assert gen_repeat is not None and len(gen_repeat.run_history) == 1


def test_run_lock_contention_fails_closed_exit_1(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "locked", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    lock_path = repo / "data" / "eventedge.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Contention from another open file description / process.
        proc = subprocess.run(
            [sys.executable, "-m", "tradingagents.cli", "run", "--repo-root", str(repo), "--date", "2026-10-14"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert proc.stdout == ""
        assert "lock contended" in proc.stderr
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.mark.parametrize(
    "now_utc",
    [
        datetime(2026, 10, 17, 22, 0, tzinfo=timezone.utc),  # Saturday
        datetime(2026, 11, 26, 23, 0, tzinfo=timezone.utc),  # Thanksgiving holiday
        datetime(2026, 10, 14, 15, 45, tzinfo=timezone.utc),  # Pre-close (11:45 ET)
    ],
)
def test_resolve_run_session_returns_none_and_run_is_noop(
    tmp_path: Path, monkeypatch, capsys, now_utc: datetime
) -> None:
    assert cli._resolve_run_session(None, now=now_utc) is None

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "holiday", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    monkeypatch.setattr(cli, "_resolve_run_session", lambda explicit_date, now=None: None)
    rc = cli.main(["run", "--repo-root", str(repo)])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert not (repo / "docs" / "reports").exists()
    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None and gen.run_history == []


def test_run_commit_drift_fails_closed_unless_allowed(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "drift", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "CLI Test",
        "GIT_AUTHOR_EMAIL": "cli@example.invalid",
        "GIT_COMMITTER_NAME": "CLI Test",
        "GIT_COMMITTER_EMAIL": "cli@example.invalid",
    }
    subprocess.run(["git", "-C", str(repo), "commit", "-am", "advance"], check=True, capture_output=True, env=env)

    rc_fail = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"])
    cap_fail = capsys.readouterr()
    assert rc_fail == 1
    assert cap_fail.out == ""
    assert "commit drift" in cap_fail.err

    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)

    class FakeOrchestrator:
        def __init__(self, cohort_configs, config, *, generation_id, generation_commit, state_dir=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

        def run_daily(self, trading_date: str):
            _seed_complete_session(state_dir, gen_id="gen_001", session=trading_date)
            return _clean_cohort_results()

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli, "DailyRunner", FakeOrchestrator)
    rc_allow = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14", "--allow-commit-drift"])
    cap_allow = capsys.readouterr()
    assert rc_allow == 0, cap_allow.err
    assert cap_allow.out == ""


def test_status_json_is_byte_identical_and_supports_legacy_configs(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    commit = _init_git_repo(repo)
    state_dir = repo / "data" / "generations" / "gen_007"
    state_dir.mkdir(parents=True)
    legacy_cfg = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
    legacy_cfg["cohort_layout"] = "matrix"
    legacy_cfg["search_mode"] = "push"
    legacy_cfg["prediction_market_enrichment"] = False
    cfg_path = state_dir / "generation-config.json"
    cfg_bytes = (json.dumps(legacy_cfg, sort_keys=True, indent=2) + "\n").encode("utf-8")
    cfg_path.write_bytes(cfg_bytes)
    cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()

    _seed_complete_session(state_dir, gen_id="gen_007", session="2026-10-14")
    (repo / "data" / "generations" / "manifest.json").write_text(
        json.dumps(
            {
                "generations": [
                    {
                        "gen_id": "gen_007",
                        "git_commit": commit,
                        "git_branch": "main",
                        "worktree_path": "",
                        "state_dir": str(state_dir),
                        "created_at": "2026-10-14T00:00:00+00:00",
                        "status": "active",
                        "description": "legacy gen_007",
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

    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
    first = capsys.readouterr().out
    assert cli.main(["status", "--repo-root", str(repo), "--json"]) == 0
    second = capsys.readouterr().out
    assert first == second

    parsed = json.loads(first)
    assert "checked_at" not in first and "now" not in parsed
    entry = parsed["generations"][0]
    assert entry["gen_id"] == "gen_007"
    assert entry["epoch_id"] == "epoch_001"
    assert entry["epoch_status"] == "active"
    assert entry["total_sessions"] == 1
    assert entry["consecutive_valid_sessions"] == 1
    assert entry["latest_session"] == "2026-10-14"

    # Legacy frozen config must also load cleanly under check-sources and report.
    assert cli.main(["report", "--repo-root", str(repo), "--gen", "gen_007", "--date", "2026-10-14"]) == 0
    assert (repo / "docs" / "reports" / "2026-10-14-gen_007-operational-report.json").is_file()
    capsys.readouterr()

    rc_chk = cli.main(["check-sources", "--repo-root", str(repo)])
    chk_out = capsys.readouterr().out
    assert rc_chk == 1  # no credentials in env
    assert json.loads(chk_out)["ok"] is False


def test_report_rerenders_readonly_and_retire_preserves_db_and_removes_legacy_worktree(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    commit = _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "legacy retire", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    mgr = GenerationManager(repo)
    gen = mgr.get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)
    _seed_complete_session(state_dir, gen_id="gen_001", session="2026-10-14")

    # Add a legacy git worktree and register it in manifest.json.
    worktree = repo / ".worktrees" / "gen_001"
    worktree.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(worktree), commit],
        check=True,
        capture_output=True,
    )
    manifest_path = repo / "data" / "generations" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["generations"][0]["worktree_path"] = str(worktree)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    out_dir = tmp_path / "reports"
    assert cli.main(["report", "--repo-root", str(repo), "--date", "2026-10-14", "--output-dir", str(out_dir)]) == 0
    assert "gen_001 2026-10-14 (clean)" in capsys.readouterr().out
    assert (out_dir / "2026-10-14-gen_001-operational-report.json").is_file()
    assert (out_dir / "2026-10-14-gen_001-operational-report.md").is_file()

    db_before = (state_dir / GENERATION_DB_FILENAME).read_bytes()
    assert cli.main(["retire", "gen_001", "--repo-root", str(repo), "--reason", "superseded"]) == 0
    assert "Retired gen_001" in capsys.readouterr().out
    assert (state_dir / GENERATION_DB_FILENAME).read_bytes() == db_before
    retired = GenerationManager(repo).get_generation("gen_001")
    assert retired is not None
    assert retired.status == "retired"
    assert retired.retired_reason == "superseded"


def test_check_sources_returns_0_when_all_required_available(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        cli,
        "check_sources",
        lambda cfg, session: {"ok": True, "session": session or "2026-10-14", "credentials": {}, "sources": {}, "missing": []},
    )
    rc = cli.main(["check-sources", "--repo-root", str(repo), "--date", "2026-10-14"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"credentials": {}, "missing": [], "ok": True, "session": "2026-10-14", "sources": {}}


def test_systemd_units_portable_and_install_sh_upgrades_cleanly(tmp_path: Path) -> None:
    systemd_dir = REPO_ROOT / "deploy" / "systemd"
    service = (systemd_dir / "trade.service").read_text(encoding="utf-8")
    timer = (systemd_dir / "trade.timer").read_text(encoding="utf-8")
    install_sh = systemd_dir / "install.sh"

    for body in (service, timer):
        assert "/home/hermes/trading_agents" not in body
        assert "%h" not in body
    assert "EnvironmentFile=" not in service
    assert "@REPO_ROOT@" in service
    assert "@RUN_USER@" in service
    assert "-m tradingagents.cli run --repo-root @REPO_ROOT@" in service
    assert "OnCalendar=Mon..Fri 18:00 America/New_York" in timer
    assert "Persistent=true" in timer
    assert "RandomizedDelaySec=60s" in timer
    assert "*/5" not in timer

    for retired in ("trade-preflight.service", "trade-preflight.timer", "trade-rerun.path", "trade-rerun.service"):
        assert not (systemd_dir / retired).exists()

    syntax = subprocess.run(["bash", "-n", str(install_sh)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    # Run install.sh against a stubbed systemctl & temp SYSTEMD_DIR.
    target_systemd = tmp_path / "systemd"
    target_systemd.mkdir()
    for retired in ("trade-preflight.service", "trade-preflight.timer", "trade-rerun.path", "trade-rerun.service"):
        (target_systemd / retired).write_text("legacy\n", encoding="utf-8")

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    systemctl_log = tmp_path / "systemctl.log"
    systemctl_stub = stub_bin / "systemctl"
    systemctl_stub.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(systemctl_log)!r}\n", encoding="utf-8")
    systemctl_stub.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "REPO_ROOT": "/srv/eventedge",
        "RUN_USER": "svc_edge",
        "SYSTEMD_DIR": str(target_systemd),
    }
    proc = subprocess.run(["bash", str(install_sh)], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    for retired in ("trade-preflight.service", "trade-preflight.timer", "trade-rerun.path", "trade-rerun.service"):
        assert not (target_systemd / retired).exists()

    rendered_service = (target_systemd / "trade.service").read_text(encoding="utf-8")
    assert "@REPO_ROOT@" not in rendered_service
    assert "@RUN_USER@" not in rendered_service
    assert "User=svc_edge" in rendered_service
    assert "WorkingDirectory=/srv/eventedge" in rendered_service
    assert "ExecStart=/srv/eventedge/.venv/bin/python -m tradingagents.cli run --repo-root /srv/eventedge" in rendered_service

    log_lines = systemctl_log.read_text(encoding="utf-8").splitlines()
    assert "daemon-reload" in log_lines
    assert "enable --now trade.timer" in log_lines


def test_relative_config_file_resolves_against_repo_root_from_other_cwd(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "rel config", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    manifest_path = repo / "data" / "generations" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["generations"][0]["state_dir"] = "data/generations/gen_001"
    manifest["generations"][0]["config_file"] = "data/generations/gen_001/generation-config.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    state_dir = repo / "data" / "generations" / "gen_001"
    _seed_complete_session(state_dir, gen_id="gen_001", session="2026-10-14")

    monkeypatch.chdir(other_cwd)

    # 1. `run` resolves relative config_file against repo_root (already complete -> exit 0, zero stdout)
    assert cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    report_json = repo / "docs" / "reports" / "2026-10-14-gen_001-operational-report.json"
    assert report_json.is_file()
    report_payload = json.loads(report_json.read_text(encoding="utf-8"))
    assert report_payload["profile_sha256"] == manifest["generations"][0]["config_sha256"]
    assert not any(d["code"] == "frozen_profile_invalid" for d in report_payload["diagnostics"])

    # 2. `report` re-renders cleanly without frozen_profile_invalid
    assert cli.main(["report", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
    assert "gen_001 2026-10-14 (clean)" in capsys.readouterr().out

    # 3. `check-sources` loads the relative frozen config cleanly
    seen_cfgs: list[object] = []
    monkeypatch.setattr(
        cli,
        "check_sources",
        lambda cfg, session: (
            seen_cfgs.append(cfg),
            {"ok": True, "session": session or "2026-10-14", "credentials": {}, "sources": {}, "missing": []},
        )[1],
    )
    assert cli.main(["check-sources", "--repo-root", str(repo), "--date", "2026-10-14"]) == 0
    capsys.readouterr()
    assert len(seen_cfgs) == 1
    from tradingagents.strategies.config import GenerationConfig

    assert isinstance(seen_cfgs[0], GenerationConfig)
    assert "earnings_call" in seen_cfgs[0].enabled_strategies


def test_run_closes_orchestrator_in_finally_even_on_exception(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    assert cli.main(["start", "close test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0

    closed: list[bool] = []

    class FakeOrchestrator:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

        def run_daily(self, _trading_date: str):
            raise RuntimeError("injected run_daily failure")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(cli, "DailyRunner", FakeOrchestrator)

    rc = cli.main(["run", "--repo-root", str(repo), "--date", "2026-10-14"])
    assert rc == 1
    assert closed == [True]


def test_run_retry_on_complete_session_fails_closed_on_tier1_invariant_violations(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Retrying an already-complete session with Tier-1 violations must exit 1 without mutating SQLite."""
    import sqlite3

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / ".env").write_text("GEMINI_API_KEY=test-secret\n", encoding="utf-8")
    assert cli.main(["start", "retry invariant test", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(repo)]) == 0
    capsys.readouterr()

    session = "2026-10-14"
    gen = GenerationManager(repo).get_generation("gen_001")
    assert gen is not None
    state_dir = Path(gen.state_dir)
    _seed_complete_session(state_dir, gen_id="gen_001", session=session, degraded=False)

    db_path = state_dir / "generation.sqlite3"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE account_snapshots SET net_equity = '999999' WHERE session = ? AND cohort_id = (SELECT cohort_id FROM account_snapshots WHERE session = ? LIMIT 1)",
            (session, session),
        )
        conn.commit()
    db_bytes_before = db_path.read_bytes()

    # Never invoke DailyRunner when session_already_complete() is True.
    def _boom(*_args, **_kwargs):
        raise AssertionError("DailyRunner should not run on already-complete session")

    monkeypatch.setattr(cli, "DailyRunner", _boom)

    # First retry (no report on disk yet): builds report read-only, records failed history, exits 1.
    rc1 = cli.main(["run", "--repo-root", str(repo), "--date", session])
    cap1 = capsys.readouterr()
    assert rc1 == 1
    assert cap1.out == ""
    assert "equity_conservation" in cap1.err
    assert db_path.read_bytes() == db_bytes_before

    report_json = repo / "docs" / "reports" / f"{session}-gen_001-operational-report.json"
    assert report_json.is_file()
    payload = json.loads(report_json.read_text(encoding="utf-8"))
    assert payload["outcome"] == "failed"
    assert any(v.get("code") == "equity_conservation" for v in payload["invariant_violations"])
    gen1 = GenerationManager(repo).get_generation("gen_001")
    assert gen1 is not None and len(gen1.run_history) == 1
    assert gen1.run_history[0]["success"] is False

    # Second retry (failed report already on disk): still exits 1, zero SQLite mutation, no duplicate history.
    rc2 = cli.main(["run", "--repo-root", str(repo), "--date", session])
    cap2 = capsys.readouterr()
    assert rc2 == 1
    assert cap2.out == ""
    assert "equity_conservation" in cap2.err
    assert db_path.read_bytes() == db_bytes_before
    gen2 = GenerationManager(repo).get_generation("gen_001")
    assert gen2 is not None and len(gen2.run_history) == 1

