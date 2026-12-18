"""Tests for stdlib-only ``tradingagents.strategies._io`` and ``fetch_strict_json``."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import sqlite3
import threading
from typing import Any

import httpx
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
from tradingagents.strategies.data_sources.request_policy import current_provider_deadline, fetch_strict_json, provider_budget

pytestmark = pytest.mark.usefixtures("block_live_sockets")


def test_io_timestamps_finite_json_depth_and_cap_tier(tmp_path: Any) -> None:
    assert_worktree_import(io_mod)
    expected = datetime(2026, 5, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
    for raw in (
        "2026-05-01T12:00:00.123456Z", "2026-05-01t12:00:00.123456z", "2026-05-01 12:00:00.123456+00",
        "2026-05-01T12:00:00.123456+0000", "2026-05-01T07:00:00.123456-05", "2026-05-01T06:30:00.123456-0530",
        "2026-05-01T12:00:00.123456789Z",
    ):
        assert parse_utc_timestamp(raw) == expected
    assert parse_utc_timestamp("20260501T120000Z") == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_utc_timestamp("2026-05-01T12:00:00.5Z").microsecond == 500_000
    assert format_utc_iso(datetime(42, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)) == "0042-01-02T03:04:05.000006Z"
    for bad_ts in ("2026-05-01T12:00:00", "2026-05-01", "2026-13-01T00:00:00Z", "2026-02-30T00:00:00Z",
                   "9999-12-31T23:00:00-02:00", "0001-01-01T00:00:00+02:00", "20260501T12:00:00Z", True, 123, datetime(2026, 5, 1, 12, 0)):
        with pytest.raises(ValueError):
            parse_utc_timestamp(bad_ts)  # type: ignore[arg-type]

    assert require_finite_float(None, "x", allow_none=True) is None and require_finite_float(np.float64(2.5), "x") == 2.5
    for bad_f in (None, True, np.bool_(False), float("nan"), float("inf"), 10**400, "1.5"):
        with pytest.raises(ValueError):
            require_finite_float(bad_f, "x")

    assert loads_json_strict(b'{"a":1}') == {"a": 1}
    for bad_j in (b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e400}', b'{"a":1,"a":2}', b"\xff"):
        with pytest.raises(ValueError):
            loads_json_strict(bad_j)
    secret_file = tmp_path / "secret.json"; secret_file.write_text('{"secret":true}', encoding="utf-8")
    with pytest.raises(ValueError):
        loads_json_strict(str(secret_file))

    for val in (np.bool_(True), np.bool_(False), True, 1 + 2j, object()):
        assert _parse_text_float(val) is None
    assert classify_cap_tier(np.bool_(True)) == "etf_or_unknown"  # type: ignore[arg-type]
    for raw_n, exp in ((np.float64(2.5), 2.5), (np.int64(7), 7.0), (Decimal("3.25"), 3.25), (b"1.5", 1.5), (bytearray(b"4.5"), 4.5)):
        assert _parse_text_float(raw_n) == pytest.approx(exp)

    deep = b"[" * 20_000 + b"]" * 20_000
    with pytest.raises(ValueError, match="nesting depth"):
        loads_json_strict(deep)
    nested_ok: Any = 1.5
    nested_bad: Any = float("nan")
    for _ in range(2500):
        nested_ok, nested_bad = [nested_ok], {"k": nested_bad}
    _assert_finite_numbers(nested_ok)
    with pytest.raises(ValueError, match="non-finite"):
        _assert_finite_numbers(nested_bad)


def test_fetch_strict_json_budget_retries_and_query_redaction() -> None:
    class _FakeResp:
        def __init__(self, status: int, chunks: list[bytes], *, provider: str, seen: list[float | None], fail_mid: bool = False):
            self.status_code, self.headers, self._chunks, self._provider, self._seen, self._fail_mid, self.closed = status, {}, chunks, provider, seen, fail_mid, False
        def iter_bytes(self, chunk_size: int | None = None):
            self._seen.append(current_provider_deadline(self._provider))
            yield from self._chunks
            if self._fail_mid:
                raise httpx.ReadTimeout("mid-stream timeout")
        def close(self) -> None:
            self.closed = True

    seen: list[float | None] = []
    attempts, now = 0, [100.0]
    def _transport(url: str, **opts: Any) -> _FakeResp:
        nonlocal attempts
        attempts += 1
        return _FakeResp(503, [b"retry"], provider="sec_edgar", seen=seen) if attempts == 1 else _FakeResp(200, [b'{"ok": ', b"true}"], provider="sec_edgar", seen=seen)

    with provider_budget("sec_edgar", 102.0, clock=lambda: now[0], sleep=lambda dt: now.__setitem__(0, now[0] + dt), random_fn=lambda: 0.0, max_attempts=3, limits=((8, 1),), base_backoff=0.1, jitter=0.0) as diags:
        assert fetch_strict_json("sec_edgar", "https://data.sec.gov/test?api_key=TOPSECRET", timeout=10.0, transport=_transport) == {"ok": True}
    assert attempts == 2 and len(seen) == 1 and seen[0] == pytest.approx(102.0) and diags[-1]["recovered"] is True

    auto_dl: list[float | None] = []
    fetch_strict_json("finnhub", "https://example.com/m", timeout=1.5, transport=lambda u, **o: _FakeResp(200, [b"[1,2]"], provider="finnhub", seen=auto_dl))
    assert auto_dl[0] is not None

    for status, body, kw, code in (
        (404, b"{}", {}, None),
        (200, b'{"k":"toolong"}', {"max_bytes": 4}, "invalid_response"),
        (200, b'{"a":1,"a":2}', {}, "invalid_response"),
        (200, b"[" * 20_000 + b"]" * 20_000, {}, "invalid_response"),
    ):
        with pytest.raises(SourceFetchError) as exc:
            fetch_strict_json("finnhub", "https://example.com/m?token=SECRET123", timeout=1.0, transport=lambda u, _s=status, _b=body, **o: _FakeResp(_s, [_b], provider="finnhub", seen=[]), **kw)
        assert "SECRET123" not in str(exc.value)
        assert (exc.value.http_status == 404) if code is None else (exc.value.reason_code == code)

    resps: list[_FakeResp] = []
    now2 = [200.0]
    def _flaky(url: str, **opts: Any) -> _FakeResp:
        r = _FakeResp(200, [b'{"partial":' if not resps else b'{"ok":true}'], provider="finnhub", seen=[], fail_mid=not resps)
        resps.append(r); return r
    with provider_budget("finnhub", 210.0, clock=lambda: now2[0], sleep=lambda dt: now2.__setitem__(0, now2[0] + dt), random_fn=lambda: 0.0, max_attempts=3, limits=((10, 1),), base_backoff=0.05, jitter=0.0) as diags2:
        assert fetch_strict_json("finnhub", "https://example.com/stream", timeout=5.0, transport=_flaky) == {"ok": True}
    assert len(resps) == 2 and all(r.closed for r in resps) and len(diags2) == 1 and diags2[0]["recovered"] is True

    for raw_b, expected in ((b"null", None), (b"false", False), (b"0", 0)):
        got = fetch_strict_json("finnhub", "https://example.com/v", timeout=1.0, transport=lambda u, _b=raw_b, **o: _FakeResp(200, [_b], provider="finnhub", seen=[]))
        assert (got is expected) if expected in (None, False) else (got == expected)


def test_sqlite_wal_retry_concurrency_and_deadline_clamping(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Cur:
        def __init__(self, row: tuple[str, ...] | None = ("wal",)): self._row = row
        def fetchone(self): return self._row

    class _FakeConn:
        def __init__(self, modes: list[str], fail_wal_times: int = 0):
            self.calls, self._modes, self._fail = [], list(modes), fail_wal_times
        def execute(self, sql: str) -> _Cur:
            self.calls.append(sql)
            if sql == "PRAGMA journal_mode":
                return _Cur((self._modes.pop(0) if len(self._modes) > 1 else self._modes[0],))
            if sql == "PRAGMA journal_mode=WAL":
                if self._fail > 0:
                    self._fail -= 1; raise sqlite3.OperationalError("database is locked")
                return _Cur(("wal",))
            return _Cur(None)

    already = _FakeConn(["wal"]); io_mod._configure_writable_wal(already, 1000)  # type: ignore[arg-type]
    assert already.calls == ["PRAGMA journal_mode", "PRAGMA synchronous=FULL"]
    raced = _FakeConn(["delete", "wal"], fail_wal_times=1); io_mod._configure_writable_wal(raced, 2000)  # type: ignore[arg-type]
    assert [c for c in raced.calls if not c.startswith("PRAGMA busy_timeout=")] == ["PRAGMA journal_mode", "PRAGMA journal_mode=WAL", "PRAGMA journal_mode", "PRAGMA synchronous=FULL"]
    assert raced.calls[-1] == "PRAGMA busy_timeout=2000"

    for trial in range(4):
        db = tmp_path / f"barrier_{trial}.sqlite3"
        barrier, errs = threading.Barrier(6), []
        def _worker():
            try:
                barrier.wait(timeout=5.0)
                with open_sqlite(db, readonly=False) as conn:
                    assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            except BaseException as exc:
                errs.append(exc)
        threads = [threading.Thread(target=_worker) for _ in range(6)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=15.0)
        assert not errs, errs

    now, sleeps = [0.0], []
    monkeypatch.setattr(io_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(io_mod.time, "sleep", lambda dt: (sleeps.append(dt), now.__setitem__(0, now[0] + dt)))
    monkeypatch.setattr(io_mod.random, "random", lambda: 0.5)
    class _SlowLock:
        attempts, timeout_ms = 0, 1000
        def execute(self, sql: str) -> _Cur:
            if sql.startswith("PRAGMA busy_timeout="): self.timeout_ms = int(sql.split("=", 1)[1]); return _Cur(None)
            if sql == "PRAGMA journal_mode": return _Cur(("delete",))
            if sql == "PRAGMA journal_mode=WAL":
                self.attempts += 1; now[0] += 0.995 if self.attempts == 1 else self.timeout_ms / 1000.0
                raise sqlite3.OperationalError("database is locked")
            return _Cur(None)
    slow = _SlowLock()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        io_mod._configure_writable_wal(slow, 1000)  # type: ignore[arg-type]
    assert slow.attempts == 1 and sleeps == []


def test_python310_z_suffix_timestamps_and_cftc_fetch_error_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """ZO-M8: 'Z'/'z' ISO timestamps parse cleanly on Python >=3.10; CFTCSource.fetch preserves error metadata."""
    from datetime import datetime, timezone
    from tradingagents.strategies.data_sources import cftc_source, drought_monitor_source
    from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError, source_date
    from tradingagents.strategies.state.ledger.connection import _datetime

    for ts in ("2026-08-10T20:00:00Z", "2026-08-10T20:00:00z"):
        assert source_date(ts) is True
        dt_conn = _datetime(ts)
        assert dt_conn == datetime(2026, 8, 10, 20, 0, tzinfo=timezone.utc)
        assert cftc_source._parse_iso_dt(ts) == dt_conn

    scope = cftc_source._report_freshness_scope("2026-08-10", "2026-08-10T20:30:00Z")
    assert scope["cutoff_date"] == "2026-08-10" and scope["expected_observation_date"] == "2026-08-04"

    monkeypatch.setattr(drought_monitor_source, "acquisition_time", lambda: "2026-08-10T20:30:00Z")
    assert drought_monitor_source._published_observation_start("2026-08-10") == "2026-08-04"

    # CFTCSource.fetch preserves reason_code / http_status / attempts on SourceFetchError.
    src = cftc_source.CFTCSource()
    monkeypatch.setattr(
        cftc_source,
        "_fetch_open_data_rows",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            SourceFetchError("cftc down", reason_code="http_error", http_status=503, attempts=3)
        ),
    )
    today = cftc_source.current_session_date()
    out = src.fetch({"method": "cot_report", "as_of": today, "commodities": ["gold"]})
    assert out["reason_code"] == "http_error" and out["http_status"] == 503 and out["attempts"] == 3
