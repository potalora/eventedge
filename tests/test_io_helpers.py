"""Tests for stdlib-only ``tradingagents.strategies._io`` and ``fetch_strict_json``."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import sqlite3
import threading
from typing import Any

import numpy as np
import pytest

from tests.conftest import assert_worktree_import
from tradingagents.strategies import _io as io_mod
from tradingagents.strategies._io import (
    _assert_finite_numbers,
    _parse_text_float,
    classify_cap_tier,
    format_utc_iso,
    loads_json_strict,
    open_sqlite,
    parse_utc_timestamp,
    require_finite_float,
)
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    fetch_strict_json,
    provider_budget,
)

pytestmark = pytest.mark.usefixtures("block_live_sockets")


def test_io_timestamps_finite_json_and_cap_tier(tmp_path: Any) -> None:
    assert_worktree_import(io_mod)

    expected = datetime(2026, 5, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
    for raw in (
        "2026-05-01T12:00:00.123456Z",
        "2026-05-01t12:00:00.123456z",
        "2026-05-01 12:00:00.123456+00",
        "2026-05-01T12:00:00.123456+0000",
        "2026-05-01T07:00:00.123456-05",
        "2026-05-01T06:30:00.123456-0530",
        "2026-05-01T12:00:00.123456789Z",
    ):
        assert parse_utc_timestamp(raw) == expected
    assert parse_utc_timestamp("20260501T120000Z") == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_utc_timestamp("2026-05-01T12:00:00.5Z").microsecond == 500_000
    assert format_utc_iso(datetime(42, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)) == "0042-01-02T03:04:05.000006Z"

    for bad_ts in (
        "2026-05-01T12:00:00",
        "2026-05-01",
        "2026-13-01T00:00:00Z",
        "2026-02-30T00:00:00Z",
        "9999-12-31T23:00:00-02:00",
        "0001-01-01T00:00:00+02:00",
        "20260501T12:00:00Z",
        True,
        123,
        datetime(2026, 5, 1, 12, 0),
    ):
        with pytest.raises(ValueError):
            parse_utc_timestamp(bad_ts)  # type: ignore[arg-type]

    assert require_finite_float(None, "x", allow_none=True) is None
    assert require_finite_float(np.float64(2.5), "x") == 2.5
    for bad_f in (None, True, np.bool_(False), float("nan"), float("inf"), 10**400, "1.5"):
        with pytest.raises(ValueError):
            require_finite_float(bad_f, "x")

    assert loads_json_strict(b'{"a":1}') == {"a": 1}
    for bad_j in (b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e400}', b'{"a":1,"a":2}', b"\xff"):
        with pytest.raises(ValueError):
            loads_json_strict(bad_j)
    secret_file = tmp_path / "secret.json"
    secret_file.write_text('{"secret":true}', encoding="utf-8")
    with pytest.raises(ValueError):
        loads_json_strict(str(secret_file))

    assert _parse_text_float(np.bool_(True)) is None
    assert _parse_text_float(np.bool_(False)) is None
    assert _parse_text_float(True) is None
    assert _parse_text_float(1 + 2j) is None
    assert _parse_text_float(object()) is None
    assert classify_cap_tier(np.bool_(True)) == "etf_or_unknown"  # type: ignore[arg-type]
    assert _parse_text_float(np.float64(2.5)) == pytest.approx(2.5)
    assert _parse_text_float(np.int64(7)) == pytest.approx(7.0)
    assert _parse_text_float(Decimal("3.25")) == pytest.approx(3.25)
    assert _parse_text_float(b"1.5") == pytest.approx(1.5)
    assert _parse_text_float(bytearray(b"4.5")) == pytest.approx(4.5)


def test_deep_nested_json_and_iterative_finite_check() -> None:
    mid_deep = b"[" * 1000 + b"]" * 1000
    try:
        loads_json_strict(mid_deep)
    except ValueError:
        pass

    deep = b"[" * 20_000 + b"]" * 20_000
    with pytest.raises(ValueError, match="nesting depth"):
        loads_json_strict(deep)

    class _DeepResp:
        status_code = 200
        headers: dict[str, str] = {}

        def iter_bytes(self, chunk_size: int | None = None):
            yield deep

        def close(self) -> None:
            pass

    with pytest.raises(SourceFetchError) as exc_info:
        fetch_strict_json(
            "sec_edgar",
            "https://example.com/deep?token=TOPSECRET",
            timeout=1.0,
            transport=lambda u, **o: _DeepResp(),
        )
    assert exc_info.value.reason_code == "invalid_response"
    assert "TOPSECRET" not in str(exc_info.value)

    nested_ok: Any = 1.5
    nested_bad: Any = float("nan")
    for _ in range(2500):
        nested_ok = [nested_ok]
        nested_bad = {"k": nested_bad}
    _assert_finite_numbers(nested_ok)
    with pytest.raises(ValueError, match="non-finite"):
        _assert_finite_numbers(nested_bad)


def test_fetch_strict_json_budget_retries_and_query_redaction() -> None:
    import httpx

    class _FakeResp:
        def __init__(
            self, status: int, chunks: list[bytes], *, provider: str, seen_deadlines: list[float | None], fail_mid: bool = False
        ) -> None:
            self.status_code = status
            self.headers: dict[str, str] = {}
            self._chunks = chunks
            self._provider = provider
            self._seen = seen_deadlines
            self._fail_mid = fail_mid
            self.closed = False

        def iter_bytes(self, chunk_size: int | None = None):
            self._seen.append(current_provider_deadline(self._provider))
            for chunk in self._chunks:
                yield chunk
            if self._fail_mid:
                raise httpx.ReadTimeout("mid-stream timeout")

        def close(self) -> None:
            self.closed = True

    seen_deadlines: list[float | None] = []
    attempts = 0
    now = [100.0]

    def _transport(url: str, **opts: Any) -> _FakeResp:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _FakeResp(503, [b"retry"], provider="sec_edgar", seen_deadlines=seen_deadlines)
        return _FakeResp(200, [b'{"ok": ', b"true}"], provider="sec_edgar", seen_deadlines=seen_deadlines)

    with provider_budget(
        "sec_edgar",
        102.0,
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        random_fn=lambda: 0.0,
        max_attempts=3,
        limits=((8, 1),),
        base_backoff=0.1,
        jitter=0.0,
    ) as diags:
        data = fetch_strict_json("sec_edgar", "https://data.sec.gov/test?api_key=TOPSECRET", timeout=10.0, transport=_transport)
    assert data == {"ok": True} and attempts == 2
    assert len(seen_deadlines) == 1 and seen_deadlines[0] == pytest.approx(102.0)
    assert diags[-1]["recovered"] is True

    auto_dl: list[float | None] = []
    fetch_strict_json(
        "finnhub",
        "https://example.com/m",
        timeout=1.5,
        transport=lambda u, **o: _FakeResp(200, [b"[1,2]"], provider="finnhub", seen_deadlines=auto_dl),
    )
    assert auto_dl[0] is not None

    with pytest.raises(SourceFetchError) as exc_http:
        fetch_strict_json(
            "finnhub",
            "https://example.com/m?token=SECRET123",
            timeout=1.0,
            transport=lambda u, **o: _FakeResp(404, [b"{}"], provider="finnhub", seen_deadlines=[]),
        )
    assert "SECRET123" not in str(exc_http.value) and exc_http.value.http_status == 404

    with pytest.raises(SourceFetchError) as exc_big:
        fetch_strict_json(
            "finnhub",
            "https://example.com/m?token=SECRET123",
            max_bytes=4,
            timeout=1.0,
            transport=lambda u, **o: _FakeResp(200, [b'{"k":"toolong"}'], provider="finnhub", seen_deadlines=[]),
        )
    assert "SECRET123" not in str(exc_big.value) and exc_big.value.reason_code == "invalid_response"

    with pytest.raises(SourceFetchError) as exc_dup:
        fetch_strict_json(
            "finnhub",
            "https://example.com/m?token=SECRET123",
            timeout=1.0,
            transport=lambda u, **o: _FakeResp(200, [b'{"a":1,"a":2}'], provider="finnhub", seen_deadlines=[]),
        )
    assert "SECRET123" not in str(exc_dup.value) and exc_dup.value.reason_code == "invalid_response"

    # Mid-stream ReadTimeout retries and falsy JSON round-trips cleanly.
    resps: list[_FakeResp] = []
    now2 = [200.0]

    def _flaky(url: str, **opts: Any) -> _FakeResp:
        r = _FakeResp(200, [b'{"partial":' if not resps else b'{"ok":true}'], provider="finnhub", seen_deadlines=[], fail_mid=not resps)
        resps.append(r)
        return r

    with provider_budget(
        "finnhub",
        210.0,
        clock=lambda: now2[0],
        sleep=lambda dt: now2.__setitem__(0, now2[0] + dt),
        random_fn=lambda: 0.0,
        max_attempts=3,
        limits=((10, 1),),
        base_backoff=0.05,
        jitter=0.0,
    ) as diags2:
        out = fetch_strict_json("finnhub", "https://example.com/stream", timeout=5.0, transport=_flaky)
    assert out == {"ok": True}
    assert len(resps) == 2 and all(r.closed for r in resps)
    assert len(diags2) == 1 and diags2[0]["recovered"] is True

    for raw_b, expected in ((b"null", None), (b"false", False), (b"0", 0)):
        got = fetch_strict_json(
            "finnhub",
            "https://example.com/v",
            timeout=1.0,
            transport=lambda u, _b=raw_b, **o: _FakeResp(200, [_b], provider="finnhub", seen_deadlines=[]),
        )
        assert got is expected if expected in (None, False) else got == expected


def test_sqlite_wal_retry_and_deadline_clamping(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Cur:
        def __init__(self, row: tuple[str, ...] | None = ("wal",)) -> None:
            self._row = row

        def fetchone(self) -> tuple[str, ...] | None:
            return self._row

    class _FakeConn:
        def __init__(self, modes: list[str], fail_wal_times: int = 0) -> None:
            self.calls: list[str] = []
            self._modes = list(modes)
            self._fail_wal_times = fail_wal_times

        def execute(self, sql: str) -> _Cur:
            self.calls.append(sql)
            if sql == "PRAGMA journal_mode":
                mode = self._modes.pop(0) if len(self._modes) > 1 else self._modes[0]
                return _Cur((mode,))
            if sql == "PRAGMA journal_mode=WAL":
                if self._fail_wal_times > 0:
                    self._fail_wal_times -= 1
                    raise sqlite3.OperationalError("database is locked")
                return _Cur(("wal",))
            return _Cur(None)

    already_wal = _FakeConn(["wal"])
    io_mod._configure_writable_wal(already_wal, 1000)  # type: ignore[arg-type]
    assert already_wal.calls == ["PRAGMA journal_mode", "PRAGMA synchronous=FULL"]

    raced_wal = _FakeConn(["delete", "wal"], fail_wal_times=1)
    io_mod._configure_writable_wal(raced_wal, 2000)  # type: ignore[arg-type]
    non_bt = [c for c in raced_wal.calls if not c.startswith("PRAGMA busy_timeout=")]
    assert non_bt == ["PRAGMA journal_mode", "PRAGMA journal_mode=WAL", "PRAGMA journal_mode", "PRAGMA synchronous=FULL"]
    assert raced_wal.calls[-1] == "PRAGMA busy_timeout=2000"

    # Simultaneous 6-thread opens on brand-new SQLite files succeed with 0 lock errors.
    for trial in range(4):
        db_open = tmp_path / f"barrier_open_{trial}.sqlite3"
        barrier = threading.Barrier(6)
        errs: list[BaseException] = []

        def _worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                with open_sqlite(db_open, readonly=False) as conn:
                    assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            except BaseException as exc:
                errs.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
        assert not errs, errs

    # Deadline clamping skips a post-deadline retry when 995ms of 1000ms already elapsed.
    now = [0.0]
    sleeps: list[float] = []
    monkeypatch.setattr(io_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(io_mod.time, "sleep", lambda dt: (sleeps.append(dt), now.__setitem__(0, now[0] + dt)))
    monkeypatch.setattr(io_mod.random, "random", lambda: 0.5)

    class _SlowLockConn:
        def __init__(self, first_wait_s: float, initial_timeout_ms: int) -> None:
            self.attempts = 0
            self.first_wait_s = first_wait_s
            self.timeout_ms = initial_timeout_ms

        def execute(self, sql: str) -> _Cur:
            if sql.startswith("PRAGMA busy_timeout="):
                self.timeout_ms = int(sql.split("=", 1)[1])
                return _Cur(None)
            if sql == "PRAGMA journal_mode":
                return _Cur(("delete",))
            if sql == "PRAGMA journal_mode=WAL":
                self.attempts += 1
                wait_s = self.first_wait_s if self.attempts == 1 else self.timeout_ms / 1000.0
                now[0] += wait_s
                raise sqlite3.OperationalError("database is locked")
            return _Cur(None)

    slow_995 = _SlowLockConn(0.995, 1000)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(slow_995, 1000)  # type: ignore[arg-type]
    assert slow_995.attempts == 1 and sleeps == []
