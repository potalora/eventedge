"""Operator diagnostics must survive without changing the command's outcome."""

import sys

from types import SimpleNamespace

import pytest

from scripts import run_generations
from tradingagents.strategies.orchestration.generation_manager import GenerationManager


def _run(monkeypatch, command, result):
    monkeypatch.setattr(GenerationManager, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(
        GenerationManager,
        "list_generations",
        lambda self: [SimpleNamespace(gen_id="gen_013", status="active", config_file=None)],
    )
    monkeypatch.setattr(
        GenerationManager, "run_daily", lambda self, *a, **k: {"gen_013": result}
    )
    argv = ["run_generations.py", command, "--date", "2026-09-04"]
    monkeypatch.setattr(sys, "argv", argv)
    run_generations.main()


def test_failed_governed_daily_prints_reason_and_evidence(monkeypatch, capsys):
    result = {
        "outcome": "failed",
        "success": False,
        "elapsed_s": 3.5,
        "error": "invalid BIL/2026-09-04",
        "governed_failure_map": {"BIL": "invalid BIL/2026-09-04"},
        "evidence_path": "/logs/run_attempts/friday.json",
    }
    with pytest.raises(SystemExit) as raised:
        _run(monkeypatch, "run-daily", result)

    assert raised.value.code == 1
    output = capsys.readouterr().out
    assert "FAILED" in output
    assert "invalid BIL/2026-09-04" in output
    assert "Evidence: /logs/run_attempts/friday.json" in output


def test_success_prints_evidence_location(monkeypatch, capsys):
    _run(
        monkeypatch,
        "run-daily",
        {
            "outcome": "clean",
            "success": True,
            "elapsed_s": 1.0,
            "evidence_path": "/logs/run_attempts/success.json",
        },
    )
    assert "Evidence: /logs/run_attempts/success.json" in capsys.readouterr().out


@pytest.mark.parametrize("failed", [False, True])
def test_archive_failure_is_visible_without_changing_exit(
    monkeypatch, capsys, failed
):
    result = {
        "outcome": "failed" if failed else "clean",
        "success": not failed,
        "elapsed_s": 1.0,
        "evidence_error": "PermissionError: cannot write attempt evidence",
    }
    if failed:
        with pytest.raises(SystemExit) as raised:
            _run(monkeypatch, "run-daily", result)
        assert raised.value.code == 1
    else:
        _run(monkeypatch, "run-daily", result)
    assert "Evidence unavailable:" in capsys.readouterr().out


def test_preflight_cli_uses_in_process_check_sources(monkeypatch, capsys):
    import tradingagents.strategies.orchestration.data_acquisition as data_acq

    monkeypatch.setattr(
        data_acq,
        "check_sources",
        lambda cfg, trading_date: {"ok": False, "missing": ["gemini_credentials"]},
    )
    with pytest.raises(SystemExit) as raised:
        _run(monkeypatch, "preflight", {})
    assert raised.value.code == 1
    assert "PREFLIGHT FAILED" in capsys.readouterr().out
    assert "Evidence:" not in capsys.readouterr().out
