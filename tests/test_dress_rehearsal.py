"""Offline unit tests for scripts/dress_rehearsal.py (zero network/LLM)."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import REPO_ROOT


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("dress_rehearsal", REPO_ROOT / "scripts" / "dress_rehearsal.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_source_repo(tmp_path: Path) -> Path:
    src = tmp_path / "src_repo"
    (src / "config" / "profiles").mkdir(parents=True)
    (src / "config" / "profiles" / "gemini4-clean.json").write_text('{"execution_mode":"paper"}\n', encoding="utf-8")
    (src / ".env").write_text("GEMINI_API_KEY=dummy\n", encoding="utf-8")
    gen_dir = src / "data" / "generations" / "gen_001"
    gen_dir.mkdir(parents=True)
    (gen_dir / "generation.sqlite3").write_bytes(b"live-db-bytes")
    (src / "data" / "generations" / "manifest.json").write_text(
        json.dumps({"generations": [{"gen_id": "gen_001", "status": "active", "state_dir": str(gen_dir)}]}),
        encoding="utf-8",
    )
    return src


def _init_fake_db(db_path: Path, *, fills_s2: int = 2, fills_s1: int = 0, open_lots: int = 2) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS fills (id INTEGER PRIMARY KEY, session TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS lots (id INTEGER PRIMARY KEY, open_qty TEXT)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS committee_decisions ("
            "cohort_id TEXT NOT NULL, session TEXT NOT NULL, epoch_id TEXT NOT NULL, "
            "policy_id TEXT NOT NULL, payload_json TEXT NOT NULL, "
            "PRIMARY KEY(cohort_id, session, epoch_id, policy_id))"
        )
        conn.execute("DELETE FROM fills")
        conn.execute("DELETE FROM lots")
        conn.execute("DELETE FROM committee_decisions")
        for _ in range(fills_s1):
            conn.execute("INSERT INTO fills (session) VALUES ('2026-12-03')")
        for _ in range(fills_s2):
            conn.execute("INSERT INTO fills (session) VALUES ('2026-12-04')")
        for _ in range(open_lots):
            conn.execute("INSERT INTO lots (open_qty) VALUES ('5')")
        if fills_s2 > 0 or fills_s1 > 0:
            conn.execute(
                "INSERT INTO committee_decisions (cohort_id, session, epoch_id, policy_id, payload_json) "
                "VALUES ('a', '2026-12-03', 'ep1', 'p1', ?)",
                (json.dumps({"status": {"status": "selected", "degraded": False}}),),
            )
            conn.execute(
                "INSERT INTO committee_decisions (cohort_id, session, epoch_id, policy_id, payload_json) "
                "VALUES ('a', '2026-12-04', 'ep1', 'p1', ?)",
                (json.dumps({"status": {"status": "abstained", "degraded": False}}),),
            )
        conn.commit()
    finally:
        conn.close()


def _valid_audit_payload() -> dict[str, Any]:
    section = {"status": "insufficient_data", "n": 0, "spread": None, "decision_threshold": 0.0, "noise_floor": None, "limiter": "sample"}
    return {
        "schema_version": 1,
        "generated_at": "2026-12-04T21:00:00+00:00",
        "config_sha256": "a" * 64,
        "dataset_fingerprint": "b" * 64,
        "pre_registered_thresholds": {},
        "parameters": {},
        "databases": [{"name": "generation.sqlite3"}],
        "corpus_summary": {"total_unique_signals": 2},
        "sections": {
            "causal_car": section,
            "matched_random_null": section,
            "track1_breakdown": section,
            "pm_selection_spread": section,
            "rule_only_replay": section,
            "budget_sweep": section,
        },
        "ledger_record": None,
    }


def _base_args(src: Path, tmp_base: Path, **overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "repo_root": str(src),
        "config_file": None,
        "sessions": "2026-12-03,2026-12-04",
        "clock_et": "15:55",
        "no_llm": False,
        "allow_degraded": False,
        "min_fills": None,
        "tmp_dir": str(tmp_base),
        "session_timeout": 60,
        "keep_tmp": False,
        "json": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _fake_runner(
    *,
    outcome_s1: str = "clean",
    outcome_s2: str = "clean",
    fills_s2: int = 2,
    fills_s1: int = 0,
    mutate_replay: bool = False,
    mutate_replay_wal: bool = False,
    audit_rc: int = 0,
    audit_stdout: str | None = None,
    stdout_on_s1: str = "",
    timeout_on_s1: bool = False,
    stderr_with_secret_url: str = "",
    expected_acq_s1: str = "2026-12-03T20:55:00+00:00",
    tamper_live_path: Path | None = None,
    invariant_violations_s1: Any = (),
    invariant_violations_s2: Any = (),
    omit_invariant_violations_s1: bool = False,
    staging_valid_s1: Any = True,
    omit_staging_valid_s1: bool = False,
    candidate_input_issues_s1: Any = (),
    omit_candidate_input_issues_s1: bool = False,
    diagnostics_s1: Any = (),
    omit_diagnostics_s1: bool = False,
    quiet_anomalies_s1: Any = (),
) -> tuple[Any, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    seen_s2 = {"count": 0}

    def run_proc(cmd: list[str], *, cwd: str, env: dict[str, str], **kwargs: Any) -> SimpleNamespace:
        calls.append({"cmd": cmd, "cwd": cwd, "env": env})
        work_repo = Path(cwd)
        db_path = work_repo / "data" / "generations" / "gen_001" / "generation.sqlite3"
        if "start" in cmd:
            _init_fake_db(db_path, fills_s2=0, open_lots=0)
            return SimpleNamespace(returncode=0, stdout="Started gen_001\n", stderr="")
        if "audit" in cmd:
            out = audit_stdout if audit_stdout is not None else json.dumps(_valid_audit_payload())
            return SimpleNamespace(returncode=audit_rc, stdout=out, stderr="")
        sess, acq = cmd[4], cmd[5]
        if sess == "2026-12-03":
            assert acq == expected_acq_s1
            if timeout_on_s1:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1))
            if stderr_with_secret_url:
                return SimpleNamespace(returncode=1, stdout="", stderr=stderr_with_secret_url)
            rep_s1: dict[str, Any] = {
                "outcome": outcome_s1,
                "accounting_valid": True,
                "input_coverage_valid": outcome_s1 == "clean",
                "cohorts": {"a": {}},
                "quiet_anomalies": list(quiet_anomalies_s1),
            }
            if not omit_invariant_violations_s1:
                rep_s1["invariant_violations"] = list(invariant_violations_s1)
            if not omit_staging_valid_s1:
                rep_s1["staging_valid"] = staging_valid_s1
            if not omit_candidate_input_issues_s1:
                rep_s1["candidate_input_issues"] = list(candidate_input_issues_s1)
            if not omit_diagnostics_s1:
                rep_s1["diagnostics"] = list(diagnostics_s1)
            (work_repo / "docs" / "reports" / f"{sess}-gen_001-operational-report.json").write_text(
                json.dumps(rep_s1),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout=stdout_on_s1, stderr="")
        seen_s2["count"] += 1
        if seen_s2["count"] == 1:
            _init_fake_db(db_path, fills_s2=fills_s2, fills_s1=fills_s1, open_lots=fills_s2)
            rep_s2: dict[str, Any] = {
                "outcome": outcome_s2,
                "accounting_valid": True,
                "input_coverage_valid": outcome_s2 == "clean",
                "staging_valid": True,
                "cohorts": {"a": {}},
                "candidate_input_issues": [],
                "diagnostics": [],
                "quiet_anomalies": [],
                "invariant_violations": list(invariant_violations_s2),
            }
            (work_repo / "docs" / "reports" / f"{sess}-gen_001-operational-report.json").write_text(
                json.dumps(rep_s2),
                encoding="utf-8",
            )
            if tamper_live_path is not None:
                tamper_live_path.write_bytes(b"TAMPERED")
        elif mutate_replay:
            _init_fake_db(db_path, fills_s2=fills_s2 + 1, open_lots=fills_s2 + 1)
        elif mutate_replay_wal:
            Path(f"{db_path}-wal").write_bytes(b"uncheckpointed-frame")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return run_proc, calls


def test_clean_pass_isolates_env_caches_git_and_cleans_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_module()
    src = _make_source_repo(tmp_path)
    tmp_base = tmp_path / "tmp#special?dir"
    monkeypatch.setenv("GEMINI_API_KEY", "AMBIENT_SHOULD_BE_STRIPPED")
    monkeypatch.setenv("ALPACA_API_KEY", "AMBIENT_ALPACA")
    monkeypatch.setenv("EVENTEDGE_YFINANCE_CACHE_DIR", str(tmp_path / "outside_cache"))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "wrong.git"))
    runner, calls = _fake_runner(fills_s2=3)

    res = mod.run_rehearsal(_base_args(src, tmp_base), run_proc=runner)
    assert res["ok"] is True
    assert res["fills"] == 3 and res["open_lots"] == 3
    assert res["replay_db_unchanged"] is True and res["live_unchanged"] is True
    assert res["quick_check"] == "ok" and res["audit_rc"] == 0
    assert res["audit_summary"]["schema_version"] == 1
    assert res["committee_decisions"] == {
        "table_present": True,
        "total_rows": 2,
        "by_session": {"2026-12-03": {"selected": 1}, "2026-12-04": {"abstained": 1}},
    }
    assert not list(tmp_base.glob("eventedge-rehearsal-*"))
    for call in calls:
        assert "GEMINI_API_KEY" not in call["env"] and "ALPACA_API_KEY" not in call["env"]
        assert call["env"]["PYTHONNOUSERSITE"] == "1"
        assert str(tmp_base) in call["env"]["EVENTEDGE_YFINANCE_CACHE_DIR"]
        assert call["env"]["PYTHONPATH"] == str(REPO_ROOT)


def test_no_llm_allow_degraded_and_clock_none_pass(tmp_path: Path) -> None:
    mod = _load_module()
    src = _make_source_repo(tmp_path)
    runner, _ = _fake_runner(outcome_s1="degraded", outcome_s2="degraded", fills_s2=0, expected_acq_s1="")
    res = mod.run_rehearsal(
        _base_args(src, tmp_path / "tmp", no_llm=True, allow_degraded=True, clock_et="none"),
        run_proc=runner,
    )
    assert res["ok"] is True and res["min_fills"] == 0 and res["use_llm"] is False


@pytest.mark.parametrize(
    "label,kwargs,expected_substr",
    [
        ("degraded_rejected", {"outcome_s1": "degraded"}, "expected 'clean'"),
        ("zero_t1_fills_rejected", {"fills_s2": 0, "fills_s1": 5}, "fills=0 < min_fills=1"),
        ("replay_db_mutation", {"mutate_replay": True}, "mutated generation.sqlite3"),
        ("replay_wal_mutation", {"mutate_replay_wal": True}, "mutated generation.sqlite3"),
        ("audit_failure", {"audit_rc": 1}, "audit failed"),
        ("audit_invalid_json", {"audit_stdout": "not-json"}, "invalid JSON"),
        ("audit_non_dict", {"audit_stdout": "[]"}, "expected JSON object"),
        ("audit_missing_keys", {"audit_stdout": "{}"}, "missing keys"),
        ("audit_error_field", {"audit_stdout": json.dumps({**_valid_audit_payload(), "error": "boom"})}, "unexpected error"),
        ("staging_valid_false", {"staging_valid_s1": False}, "staging_valid=False"),
        ("staging_valid_missing", {"omit_staging_valid_s1": True}, "missing staging_valid"),
        ("candidate_input_issues_nonempty", {"candidate_input_issues_s1": [{"issue_id": "x"}]}, "candidate_input_issues=1"),
        ("candidate_input_issues_missing", {"omit_candidate_input_issues_s1": True}, "missing candidate_input_issues"),
        ("diagnostics_nonempty", {"diagnostics_s1": [{"code": "db_warn"}]}, "diagnostics=1"),
        ("diagnostics_missing", {"omit_diagnostics_s1": True}, "missing diagnostics"),
        ("stdout_rejected", {"stdout_on_s1": "noisy"}, "stdout bytes"),
        ("timeout_caught", {"timeout_on_s1": True}, "exited 124"),
    ],
)
def test_fails_closed_on_gate_violations(
    tmp_path: Path, label: str, kwargs: dict[str, Any], expected_substr: str
) -> None:
    mod = _load_module()
    src = _make_source_repo(tmp_path / label)
    runner, _ = _fake_runner(**kwargs)
    res = mod.run_rehearsal(_base_args(src, tmp_path / f"tmp_{label}"), run_proc=runner)
    assert res["ok"] is False and res["live_unchanged"] is True
    assert any(expected_substr in f for f in res["failures"]), res["failures"]


@pytest.mark.parametrize(
    "label,kwargs,allow_degraded,expected_substr",
    [
        (
            "nonempty_invariants_rejected_even_allow_degraded",
            {
                "outcome_s1": "degraded",
                "outcome_s2": "degraded",
                "invariant_violations_s1": [{"code": "equity_conservation", "cohort": "a"}],
            },
            True,
            "invariant_violations=1",
        ),
        (
            "missing_invariants_key_rejected_even_allow_degraded",
            {
                "outcome_s1": "clean",
                "outcome_s2": "clean",
                "omit_invariant_violations_s1": True,
            },
            True,
            "missing invariant_violations",
        ),
    ],
)
def test_fails_closed_on_invariant_violations_even_with_allow_degraded(
    tmp_path: Path,
    label: str,
    kwargs: dict[str, Any],
    allow_degraded: bool,
    expected_substr: str,
) -> None:
    mod = _load_module()
    src = _make_source_repo(tmp_path / label)
    runner, _ = _fake_runner(**kwargs)
    res = mod.run_rehearsal(
        _base_args(src, tmp_path / f"tmp_{label}", allow_degraded=allow_degraded),
        run_proc=runner,
    )
    assert res["ok"] is False and res["live_unchanged"] is True
    assert any(expected_substr in f for f in res["failures"]), res["failures"]


def test_surfaces_quiet_anomalies_without_inventing_report_keys(tmp_path: Path) -> None:
    mod = _load_module()
    src = _make_source_repo(tmp_path)
    anomalies = [{"code": "quiet_zero_intent_session", "cohort": "a"}]
    runner, _ = _fake_runner(quiet_anomalies_s1=anomalies)
    res = mod.run_rehearsal(_base_args(src, tmp_path / "tmp"), run_proc=runner)
    assert res["ok"] is True
    assert res["reports"]["2026-12-03"]["quiet_anomalies"] == anomalies
    assert "committee_decision_status" not in res["reports"]["2026-12-03"]


def test_redacts_query_string_in_failure_hint(tmp_path: Path) -> None:
    mod = _load_module()
    src = _make_source_repo(tmp_path)
    runner, _ = _fake_runner(stderr_with_secret_url="GET https://example.com/api?token=SUPERSECRET failed")
    res = mod.run_rehearsal(_base_args(src, tmp_path / "tmp"), run_proc=runner)
    assert res["ok"] is False
    assert "SUPERSECRET" not in json.dumps(res)


def test_detects_live_db_and_wal_mutation(tmp_path: Path) -> None:
    mod = _load_module()
    for suffix in ("", "-wal"):
        src = _make_source_repo(tmp_path / f"case_{suffix or 'db'}")
        target = Path(f"{src / 'data' / 'generations' / 'gen_001' / 'generation.sqlite3'}{suffix}")
        runner, _ = _fake_runner(tamper_live_path=target)
        res = mod.run_rehearsal(_base_args(src, tmp_path / f"tmp_{suffix or 'db'}"), run_proc=runner)
        assert res["ok"] is False and res["live_unchanged"] is False


def test_rejects_invalid_args_and_main_returns_nonzero(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_module()
    with pytest.raises(ValueError):
        mod._resolve_sessions("2026-12-05,2026-12-06")  # weekend
    with pytest.raises(ValueError):
        mod._resolve_sessions("2026-12-04,2026-12-03")  # descending
    with pytest.raises(ValueError):
        mod._resolve_sessions("2026-12-01,2026-12-04")  # non-consecutive
    with pytest.raises(ValueError):
        mod._parse_clock_et("25:99")
    assert mod._parse_clock_et("none") is None

    src = _make_source_repo(tmp_path)
    with pytest.raises(ValueError, match="min-fills"):
        mod.run_rehearsal(_base_args(src, tmp_path / "t1", min_fills=-1))
    with pytest.raises(ValueError, match="session-timeout"):
        mod.run_rehearsal(_base_args(src, tmp_path / "t2", session_timeout=0))

    runner, _ = _fake_runner(fills_s2=0)
    monkeypatch.setattr(mod.subprocess, "run", runner)
    monkeypatch.setattr(mod, "_git_init_repo", lambda _p: None)
    rc = mod.main(["--repo-root", str(src), "--sessions", "2026-12-03,2026-12-04", "--tmp-dir", str(tmp_path / "tm"), "--json"])
    assert rc == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
