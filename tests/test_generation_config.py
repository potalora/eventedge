"""Frozen generation profiles cannot change policy or credential/state ownership."""
import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_generation_manager import git_repo, manager
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies import config as config_mod
from tradingagents.strategies.config import (
    ConfigValidationError,
    MAX_CONFIG_BYTES,
    read_generation_config_bytes,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GEMINI4_PROFILE = REPO_ROOT / "config" / "profiles" / "gemini4-clean.json"


@pytest.fixture
def profile(tmp_path):
    payload = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
    payload.setdefault("paper_ledger", {})["policy_id"] = "reduced"
    path = tmp_path / "profile.json"
    path.write_bytes((json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    return path


def test_loader_returns_typed_config_and_binds_exact_bytes(profile):
    defaults = DEFAULT_GENERATION_CONFIG
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    _, loaded, file_sha = read_generation_config_bytes(profile, expected_file_sha256=digest)
    bound = loaded.bind_config_file_sha(file_sha)
    assert defaults.paper_ledger.policy_id is None
    assert bound.paper_ledger.policy_id == "reduced-generation-config-" + digest


@pytest.mark.parametrize(
    "body",
    [
        b"{} trailing",
        b"[]",
        b'{"a":1,"a":2}',
        b'{"a":NaN}',
        b'{"a":1e999}',
        b'{"a":{"b":1,"b":2}}',
        b"\xff",
        b'{"blocked_tickers":["' + b"A" * 65536 + b'"]}',
        b'{"state_dir":"/unowned"}',
        b'{"fred_api_key":"secret"}',
        b'{"paper_ledger":{"Authorization":"Bearer secret"}}',
        b'{"paper_ledger":{"refresh_token":"secret"}}',
        b'{"blocked_tickers":["sk-proj-private"]}',
        b"[" * 1500 + b"0" + b"]" * 1500,
    ],
    ids=[
        "trailing",
        "array",
        "duplicate",
        "nan",
        "overflow",
        "nested_duplicate",
        "utf8",
        "oversize",
        "state_override",
        "api_key",
        "authorization",
        "refresh_token",
        "secret_value",
        "depth",
    ],
)
def test_invalid_or_secret_profile_is_rejected(tmp_path, body):
    path = tmp_path / "bad.json"
    path.write_bytes(body)
    with pytest.raises((ConfigValidationError, ValueError, RecursionError)):
        read_generation_config_bytes(path)


def test_missing_symlink_parent_symlink_and_changed_profile_fail(tmp_path, profile):
    digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    link = tmp_path / "link.json"
    link.symlink_to(profile)
    with pytest.raises(ConfigValidationError, match="symlinks"):
        read_generation_config_bytes(link)
    with pytest.raises(ConfigValidationError):
        read_generation_config_bytes(tmp_path / "missing.json")
    profile.write_bytes(profile.read_bytes() + b" ")
    with pytest.raises(ConfigValidationError, match="sha256 mismatch"):
        read_generation_config_bytes(profile, expected_file_sha256=digest)


def test_retired_keys_rejected_on_new_configs_and_ignored_for_legacy(tmp_path):
    payload = json.loads(GEMINI4_PROFILE.read_text(encoding="utf-8"))
    payload["search_mode"] = "push"
    payload["prediction_market_enrichment"] = False
    path = tmp_path / "legacy-profile.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    with pytest.raises(ConfigValidationError, match="unknown key"):
        read_generation_config_bytes(path)

    _, legacy_cfg, file_sha = read_generation_config_bytes(
        path, expected_file_sha256=digest, allow_legacy_keys=True
    )
    bound = legacy_cfg.bind_config_file_sha(file_sha)
    assert bound.paper_ledger.policy_id == "generation-config-" + digest


def test_max_config_bytes_bounds_profiles_to_64_kib(tmp_path):
    assert MAX_CONFIG_BYTES == 64 * 1024
    assert GEMINI4_PROFILE.stat().st_size <= MAX_CONFIG_BYTES
    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b'{"execution_mode":"paper","extra":"' + b"A" * MAX_CONFIG_BYTES + b'"}')
    with pytest.raises(ConfigValidationError, match="out of bounds"):
        read_generation_config_bytes(oversized)


def test_start_freezes_exact_profile_and_legacy_manifest_stays_unchanged(manager, profile):
    info = manager.start_generation("profiled", config_file=profile)
    frozen_bytes = Path(info.config_file).read_bytes()
    assert Path(info.config_file).parent == Path(info.state_dir)
    assert info.config_sha256 == hashlib.sha256(frozen_bytes).hexdigest()
    _, resolved_cfg, _ = read_generation_config_bytes(
        Path(info.config_file), expected_file_sha256=info.config_sha256
    )
    assert resolved_cfg.paper_ledger.policy_id == "reduced"
    assert Path(info.config_file).stat().st_mode & 0o777 == 0o600
    profile.write_text("{}")
    assert Path(info.config_file).read_bytes() == frozen_bytes
    assert manager.get_generation(info.gen_id).config_sha256 == info.config_sha256
    legacy = manager.start_generation("legacy")
    row = next(row for row in json.loads(manager._manifest_path.read_text())["generations"] if row["gen_id"] == legacy.gen_id)
    assert "config_file" not in row and "config_sha256" not in row
    assert manager.get_generation(legacy.gen_id).config_file is None


def test_invalid_profile_does_not_create_generation(manager, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"password":"private"}')
    with pytest.raises(ConfigValidationError):
        manager.start_generation("bad", config_file=path)
    assert manager.list_generations() == []
    assert not (manager.generations_dir / "gen_001").exists()


def test_corrupted_frozen_profile_fails_closed_before_runner(manager, profile, monkeypatch):
    from tradingagents import cli

    info = manager.start_generation("profiled", config_file=profile)
    Path(info.config_file).write_text("not-json")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyCliTestKey12345")
    monkeypatch.setattr(cli, "DailyRunner", lambda *a, **k: pytest.fail("invalid profile must not start DailyRunner"))
    assert cli.main(["run", "--repo-root", str(manager.repo_root), "--date", "2026-10-09"]) == 1


def test_runtime_config_keeps_environment_credentials_and_blocks_dotenv_policy(manager, profile, monkeypatch):
    from tradingagents import cli

    info = manager.start_generation("profiled", config_file=profile)
    (manager.repo_root / ".env").write_text("BLOCKED_TICKERS=SPY\nFRED_API_KEY=dotenv-fred-key\n", encoding="utf-8")
    monkeypatch.delenv("BLOCKED_TICKERS", raising=False)
    monkeypatch.setenv("FRED_API_KEY", "explicit-private-environment")
    cli._load_secret_dotenv(manager.repo_root)
    config = cli._load_runtime_config(manager.repo_root, info)
    assert config.paper_ledger.policy_id == "reduced-generation-config-" + info.config_sha256
    assert "SPY" not in config.blocked_tickers
    assert os.environ.get("FRED_API_KEY") == "explicit-private-environment"


def test_start_cli_accepts_config_file_and_fails_closed_without_credentials(manager, profile, monkeypatch):
    from tradingagents import cli

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert cli.main(["start", "gemini-cutover", "--config-file", str(GEMINI4_PROFILE), "--repo-root", str(manager.repo_root)]) == 1
    assert manager.list_generations() == []

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyCliTestKey12345")
    assert cli.main(["start", "profiled", "--config-file", str(profile), "--repo-root", str(manager.repo_root)]) == 0
    gen = manager.list_generations()[0]
    assert gen.config_sha256 == hashlib.sha256(Path(gen.config_file).read_bytes()).hexdigest()
