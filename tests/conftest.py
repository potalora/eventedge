"""Shared pytest fixtures and lightweight guard helpers for EventEdge tests."""

from __future__ import annotations

from pathlib import Path
import socket
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT: Path = Path(__file__).resolve().parents[1]


def assert_worktree_import(module: ModuleType | None = None) -> Path:
    """Assert ``tradingagents`` (or *module*) resolves inside this worktree, not a stale ``.pth``."""
    target = module
    if target is None:
        import tradingagents

        target = tradingagents
    mod_file = getattr(target, "__file__", None)
    assert mod_file is not None, f"module {target!r} has no __file__"
    resolved = Path(mod_file).resolve()
    assert REPO_ROOT in resolved.parents, (
        f"stale import resolution: {resolved} is outside worktree {REPO_ROOT}"
    )
    return resolved


def deny_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch stdlib socket and native curl_cffi paths to fail fast on live network calls."""

    def _deny(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Live network socket call attempted during unit test")

    def _deny_native(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Live native curl_cffi network call attempted during unit test")

    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)
    try:
        import curl_cffi
    except ImportError:
        curl_cffi = None
    if curl_cffi is not None:
        monkeypatch.setattr(curl_cffi.Curl, "perform", _deny_native)
        monkeypatch.setattr(curl_cffi.AsyncCurl, "add_handle", _deny_native)


@pytest.fixture
def block_live_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in fixture blocking live outbound/connect sockets during offline unit tests."""
    deny_live_sockets(monkeypatch)
