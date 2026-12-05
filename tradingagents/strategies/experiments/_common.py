"""Shared internal primitives for EventEdge experiment modules.

Provides canonical UTC timestamps (py >=3.10 safe), exact integer epoch-μs
conversion, finite-float validation, strict JSON parsing, Tier-1 DB isolation,
budget-bound HTTP JSON fetching, atomic report writing, and single-source
read-only DB corpus / XNYS total-return loading aligned with ``metrics/outcomes``.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, DecimalException
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any, Mapping, Sequence

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError, source_number
from tradingagents.strategies.data_sources.request_policy import (
    current_provider_deadline,
    provider_clock_time,
    provider_request,
    provider_subbudget,
    read_bounded_response,
)
from tradingagents.strategies.http_client import httpx_request, strip_url_query
from tradingagents.strategies.orchestration._io import (
    _assert_finite_numbers,
    _reject_duplicate_keys,
    _reject_nonstandard_constant,
    atomic_write_json,
    atomic_write_text,
    open_sqlite,
)
from tradingagents.strategies.orchestration.trading_calendar import XNYSCalendar
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.ledger.book import _unpack_signal_context

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_US_SEC, _US_DAY = 1_000_000, 86_400_000_000
_MIN_EPOCH_US = (datetime.min.replace(tzinfo=timezone.utc) - _EPOCH_UTC).days * _US_DAY
_MAX_D = datetime.max.replace(tzinfo=timezone.utc) - _EPOCH_UTC
_MAX_EPOCH_US = (_MAX_D.days * 86_400 + _MAX_D.seconds) * _US_SEC + _MAX_D.microseconds
_ISO_TS_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2}|\d{8})[Tt ]"
    r"(?P<time>\d{2}:\d{2}(?::\d{2}(?:\.(?P<f1>\d+))?)?|\d{4}(?:\d{2}(?:\.(?P<f2>\d+))?)?)"
    r"(?P<tz>[Zz]|[+-]\d{2}(?::?\d{2})?)?$"
)
_INT_STR_RE = re.compile(r"^[+-]?\d+$")
_COHORT_RE = re.compile(r"^horizon_([^_]+)_size_([^_]+)$")

BENCHMARK_RETURN_BASIS = "paired_total_return_index_v2"
SQLITE_MAGIC = b"SQLite format 3\x00"
FORBIDDEN_DB_BASENAMES: frozenset[str] = frozenset({"generation.sqlite3"})
TIER1_FORBIDDEN_TABLES: frozenset[str] = frozenset({"lots", "fills", "order_intents", "account_snapshots"})
CAP_TIERS: tuple[str, ...] = ("micro", "small", "mid", "large", "mega", "etf_or_unknown")


def parse_utc_timestamp(value: str | datetime, *, field_name: str = "timestamp") -> datetime:
    """Parse a timezone-aware ISO-8601 string or datetime into UTC (py3.10 safe)."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware (naive datetime rejected)")
        try:
            return value.astimezone(timezone.utc)
        except OverflowError as exc:
            raise ValueError(f"{field_name} out of UTC range: {value!r}") from exc
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty timezone-aware ISO-8601 string")
    match = _ISO_TS_RE.match(value.strip())
    if match is None:
        raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp: {value!r}")
    tz_raw = match.group("tz")
    if not tz_raw:
        raise ValueError(f"{field_name} must be timezone-aware (naive timestamp rejected): {value!r}")
    d_part, t_part = match.group("date"), match.group("time").split(".", 1)[0]
    if ("-" in d_part) != (":" in t_part):
        raise ValueError(f"{field_name} mixes basic and extended ISO-8601 formats: {value!r}")
    if len(d_part) == 8:
        d_part = f"{d_part[:4]}-{d_part[4:6]}-{d_part[6:8]}"
    if ":" not in t_part:
        t_part = f"{t_part[:2]}:{t_part[2:4]}" + (f":{t_part[4:6]}" if len(t_part) == 6 else "")
    frac = match.group("f1") or match.group("f2")
    frac_norm = f".{frac[:6].ljust(6, '0')}" if frac else ""
    tz_norm = "+00:00" if tz_raw in ("Z", "z") else (f"{tz_raw}:00" if len(tz_raw) == 3 else (f"{tz_raw[:3]}:{tz_raw[3:]}" if len(tz_raw) == 5 else tz_raw))
    try:
        parsed = datetime.fromisoformat(f"{d_part}T{t_part}{frac_norm}{tz_norm}")
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware: {value!r}")
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} is not a valid UTC timestamp: {value!r}") from exc


def format_utc_iso(dt: datetime) -> str:
    """Format an aware ``datetime`` as fixed-width ``YYYY-MM-DDTHH:MM:SS.ffffffZ``."""
    if not isinstance(dt, datetime):
        raise ValueError(f"dt must be a timezone-aware datetime, got {type(dt).__name__}")
    u = parse_utc_timestamp(dt, field_name="dt")
    return f"{u.year:04d}-{u.month:02d}-{u.day:02d}T{u.hour:02d}:{u.minute:02d}:{u.second:02d}.{u.microsecond:06d}Z"


def _us_to_datetime(us: int, field_name: str) -> datetime:
    if isinstance(us, bool) or not isinstance(us, int):
        raise ValueError(f"{field_name} must be an int, got {us!r}")
    if not (_MIN_EPOCH_US <= us <= _MAX_EPOCH_US):
        raise ValueError(f"{field_name} out of UTC datetime range: {us!r}")
    days, rem = divmod(us, _US_DAY)
    seconds, micros = divmod(rem, _US_SEC)
    return _EPOCH_UTC + timedelta(days=days, seconds=seconds, microseconds=micros)


def to_epoch_us(value: str | datetime, *, field_name: str = "timestamp") -> int:
    """Convert an aware timestamp to exact integer microseconds since Unix epoch."""
    delta = parse_utc_timestamp(value, field_name=field_name) - _EPOCH_UTC
    return (delta.days * 86_400 + delta.seconds) * _US_SEC + delta.microseconds


def from_epoch_us(us: int, *, field_name: str = "epoch_us") -> str:
    """Convert exact integer Unix epoch-μs to fixed-width UTC ISO-8601 string."""
    return format_utc_iso(_us_to_datetime(us, field_name))


def parse_epoch_ms_utc(value: int | float | str, *, field_name: str = "timestamp") -> datetime:
    """Parse Unix epoch milliseconds (int/float/numeric str, e.g. Polymarket CLOB) to UTC."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be epoch milliseconds, not bool")
    if isinstance(value, int):
        us = value * 1_000
    elif isinstance(value, float):
        if not math.isfinite(value) or not math.isfinite(value * 1_000.0) or not (_MIN_EPOCH_US <= value * 1_000.0 <= _MAX_EPOCH_US):
            raise ValueError(f"{field_name} invalid or out of range: {value!r}")
        us = round(value * 1_000.0)
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 40:
            raise ValueError(f"{field_name} is not valid epoch milliseconds: {value!r}")
        if _INT_STR_RE.fullmatch(text):
            us = int(text) * 1_000
        else:
            try:
                dec = Decimal(text)
                if not dec.is_finite() or not (_MIN_EPOCH_US // 1_000 - 1 <= dec <= _MAX_EPOCH_US // 1_000 + 1):
                    raise ValueError(f"{field_name} invalid or out of range: {value!r}")
                scaled_dec = dec * 1_000
                if not (_MIN_EPOCH_US <= scaled_dec <= _MAX_EPOCH_US):
                    raise ValueError(f"{field_name} invalid or out of range: {value!r}")
                us = int(scaled_dec.to_integral_value())
            except DecimalException as exc:
                raise ValueError(f"{field_name} is not valid epoch milliseconds: {value!r}") from exc
    else:
        raise ValueError(f"{field_name} must be int, float, or numeric str, got {type(value).__name__}")
    return _us_to_datetime(us, field_name)


def require_finite_float(value: Any, name: str, *, allow_none: bool = False) -> float | None:
    """Validate *value* is a real finite number (rejecting ``bool``, ``NaN``, ``Inf``)."""
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} must be a finite real number, got None")
    if not source_number(value):
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    return float(value)


def loads_json_strict(raw: bytes | str, *, max_bytes: int = 16 * 1024 * 1024) -> Any:
    """Parse raw UTF-8 JSON bytes/str, rejecting NaN/Infinity, overflow, and duplicate keys."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive int")
    if isinstance(raw, (bytes, bytearray, memoryview)):
        buf = bytes(raw)
        if len(buf) > max_bytes:
            raise ValueError(f"JSON payload exceeds max_bytes ({max_bytes})")
        try:
            text = buf.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("JSON payload is not valid UTF-8") from exc
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > max_bytes:
            raise ValueError(f"JSON payload exceeds max_bytes ({max_bytes})")
        text = raw
    else:
        raise TypeError(f"expected bytes or str, got {type(raw).__name__}")
    parsed = json.loads(text, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_nonstandard_constant)
    _assert_finite_numbers(parsed)
    return parsed


def read_file_header(path: Path, n_bytes: int = 16, *, reject_symlink: bool = True) -> tuple[int, bytes]:
    """Safely fstat and read up to *n_bytes* from a regular file (``O_NONBLOCK``)."""
    abs_path = path.absolute()
    if reject_symlink and abs_path.is_symlink():
        raise ValueError(f"refusing symlink database path: {path}")
    flags = os.O_RDONLY | (os.O_NOFOLLOW if reject_symlink and hasattr(os, "O_NOFOLLOW") else 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(abs_path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symlink database path: {path}") from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"database path is not a regular file: {path}")
        return info.st_size, handle.read(n_bytes)


def assert_not_tier1_db(path: str | Path, *, reject_symlink: bool = True) -> Path:
    """Reject ``generation.sqlite3`` (raw/resolved/dangling symlink) and Tier-1 equity tables."""
    text = str(path).strip()
    if not text or text == ":memory:" or text.startswith("file:"):
        raise ValueError(f"expected a regular file path, got {path!r}")
    raw = Path(path).expanduser()
    if raw.name.lower() in FORBIDDEN_DB_BASENAMES:
        raise ValueError(f"refusing Tier-1 database filename {raw.name!r}: {raw}")
    if reject_symlink and raw.is_symlink():
        raise ValueError(f"refusing symlink database path: {raw}")
    try:
        resolved = raw.resolve(strict=False)
    except OSError as exc:
        raise ValueError(f"cannot resolve database path {raw}: {exc}") from exc
    if resolved.name.lower() in FORBIDDEN_DB_BASENAMES:
        raise ValueError(f"refusing Tier-1 database filename {resolved.name!r}: {raw}")
    if os.path.lexists(str(resolved)):
        size, header = read_file_header(raw if reject_symlink else resolved, len(SQLITE_MAGIC), reject_symlink=reject_symlink)
        if size > 0 and header == SQLITE_MAGIC:
            try:
                with open_sqlite(resolved, readonly=True) as conn:
                    names = {str(r["name"]).lower() for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
            except sqlite3.DatabaseError as exc:
                raise ValueError(f"corrupt SQLite database {raw}: {exc}") from exc
            overlap = sorted(names & TIER1_FORBIDDEN_TABLES)
            if overlap:
                raise ValueError(f"refusing database containing Tier-1 equity tables {overlap}: {raw}")
    return raw


def write_report_files(out_dir: str | Path, stem: str, payload: Mapping[str, Any], markdown: str, *, mode: int = 0o600) -> dict[str, str]:
    """Atomically write ``<stem>.json`` (strict JSON) and ``<stem>.md`` into ``out_dir``."""
    if not isinstance(stem, str) or not stem.strip() or "/" in stem or "\\" in stem or stem in (".", ".."):
        raise ValueError(f"invalid report file stem: {stem!r}")
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    return {
        "json": str(atomic_write_json(base / f"{stem}.json", payload, mode=mode)),
        "markdown": str(atomic_write_text(base / f"{stem}.md", markdown, mode=mode)),
    }


def fmt_num(value: float | None, digits: int = 4, *, pct: bool = False) -> str:
    """Format a finite number for Markdown tables (``n/a`` when missing/non-finite)."""
    if value is None or not source_number(value):
        return "n/a"
    return f"{float(value) * 100:.2f}%" if pct else f"{float(value):.{digits}f}"


def fetch_strict_json(
    provider: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    timeout: float | None = None,
    max_bytes: int = 4 * 1024 * 1024,
    transport: Any = None,
    operation: str = "get",
    client: Any = None,
) -> Any:
    """Fetch bounded strict JSON via ``provider_request`` inside an active provider budget."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive int, got {max_bytes!r}")
    req_timeout = 15.0 if timeout is None else require_finite_float(timeout, "timeout")
    assert req_timeout is not None
    if req_timeout <= 0.0:
        raise ValueError(f"timeout must be positive, got {timeout!r}")
    parent_dl = current_provider_deadline(provider)
    if parent_dl is None:
        scope: Any = provider_subbudget(provider, maximum_seconds=req_timeout, absolute_deadline=provider_clock_time(provider) + req_timeout)
    elif timeout is not None:
        scope = provider_subbudget(provider, maximum_seconds=req_timeout, absolute_deadline=parent_dl)
    else:
        scope = nullcontext()
    safe_url = strip_url_query(url)
    req_transport = transport or (lambda u, **opts: httpx_request("GET", u, stream=True, client=client, **opts))
    try:
        with scope:
            resp = provider_request(
                provider, "GET", url, operation=operation, transport=req_transport,
                headers=dict(headers) if headers else None, params=dict(params) if params else None, timeout=req_timeout,
            )
            try:
                body = read_bounded_response(resp, provider=provider, max_bytes=max_bytes)
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
    except SourceFetchError as exc:
        raise SourceFetchError(
            strip_url_query(f"{provider} request failed ({safe_url})"),
            reason_code=exc.reason_code, http_status=exc.http_status, attempts=exc.attempts,
        ) from None
    try:
        return loads_json_strict(body, max_bytes=max_bytes)
    except (UnicodeDecodeError, ValueError, TypeError):
        raise SourceFetchError(strip_url_query(f"{provider} JSON invalid ({safe_url})"), reason_code="invalid_response") from None


def _parse_text_float(value: Any, *, positive: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if (math.isfinite(num) and (not positive or num > 0.0)) else None


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except DecimalException:
        return None
    return dec if dec.is_finite() else None


def classify_cap_tier(market_cap: float | None) -> str:
    """Classify pre-session USD market cap into canonical tiers without imputing 0."""
    val = _parse_text_float(market_cap, positive=True)
    if val is None:
        return "etf_or_unknown"
    for cutoff, label in ((3e8, "micro"), (2e9, "small"), (1e10, "mid"), (2e11, "large")):
        if val < cutoff:
            return label
    return "mega"


@dataclass(frozen=True)
class SignalEvent:
    signal_id: str; session: str; strategy: str; ticker: str; direction: str; raw_direction: str
    event_key: str; score: float; raw_signal_score: float; confidence: float
    llm_conviction: float | None; journal_only: bool; sector: str
    market_cap: float | None; market_cap_source: str; cap_tier: str
    strategy_tags: tuple[str, ...]; risk_tags: tuple[str, ...]; metadata: dict[str, Any]


@dataclass(frozen=True)
class CommitteeRecord:
    cohort_id: str; horizon: str; size_profile: str; session: str
    epoch_id: str; policy_id: str; status: str
    recommendations: tuple[dict[str, Any], ...]; selected_signal_ids: frozenset[str]


@dataclass
class AuditCorpus:
    db_meta: list[dict[str, Any]]; signals: list[SignalEvent]; duplicate_signal_count: int
    closes: dict[str, dict[str, float]]; opens: dict[str, dict[str, float]]
    mark_adjusted: dict[str, dict[str, int]]; unadjusted_marks_count: int
    verified_splits: dict[tuple[str, str], float]; verified_dividends: dict[tuple[str, str], float]
    blocked_actions: set[tuple[str, str]]; actions_by_ticker: dict[str, tuple[str, ...]]
    regimes: dict[str, dict[str, Any]]; committee_records: list[CommitteeRecord]
    duplicate_committee_count: int; ticker_context_meta: dict[tuple[str, str], tuple[str, str]]
    _splits_dec: dict[tuple[str, str], Decimal] = field(default_factory=dict, repr=False)
    _divs_dec: dict[tuple[str, str], Decimal] = field(default_factory=dict, repr=False)


@dataclass
class ReturnGrid:
    calendar: tuple[str, ...]; sess_idx: dict[str, int]
    returns: dict[str, dict[str, float]]; blocked_steps: set[tuple[str, str]]
    unadjusted_marks_count: int; verified_splits_applied: int
    verified_dividends_applied: int; unadjusted_action_steps_skipped: int


def _is_xnys(cal: XNYSCalendar, session_str: str) -> bool:
    try:
        return cal.is_session(date.fromisoformat(session_str))
    except (ValueError, KeyError, IndexError):
        return False


def xnys_sessions_between(start_session: str | date, end_session: str | date, *, calendar: XNYSCalendar | None = None) -> tuple[str, ...]:
    """Return official XNYS trading sessions inclusive in ``[start_session, end_session]``."""
    cal = calendar or XNYSCalendar()
    s_d = start_session if isinstance(start_session, date) and not isinstance(start_session, datetime) else date.fromisoformat(str(start_session).strip())
    e_d = end_session if isinstance(end_session, date) and not isinstance(end_session, datetime) else date.fromisoformat(str(end_session).strip())
    if e_d < s_d:
        return ()
    cur = s_d if cal.is_session(s_d) else cal.next_session(s_d)
    out: list[str] = []
    while cur <= e_d:
        out.append(cur.isoformat())
        if cur == e_d:
            break
        cur = cal.next_session(cur)
    return tuple(out)


def _unpack_meta(context_json: str | None) -> tuple[dict[str, Any], dict[str, Any], float | None, str]:
    c_raw, j_raw = _unpack_signal_context(context_json)
    c_dict = c_raw if isinstance(c_raw, dict) else {}
    j_dict = j_raw if isinstance(j_raw, dict) else {}
    sig = dict(c_dict["signal"]) if isinstance(c_dict.get("signal"), dict) else dict(c_dict)
    boxes = (sig, sig.get("metadata") if isinstance(sig.get("metadata"), Mapping) else {}, j_dict, j_dict.get("metadata") if isinstance(j_dict.get("metadata"), Mapping) else {})
    mcap = next((v for b in boxes for k in ("pre_session_market_cap", "market_cap", "marketCap") if (v := _parse_text_float(b.get(k), positive=True)) is not None), None)
    sector = next((raw.strip().lower() for b in boxes if isinstance((raw := b.get("sector")), str) and raw.strip() and raw.strip().lower() != "unknown"), "unknown")
    return sig, j_dict, mcap, sector


def load_readonly_corpus(
    db_paths: Sequence[str | Path],
    *,
    historical_market_caps: Mapping[tuple[str, str], float] | None = None,
    external_prices: Mapping[str, Mapping[str, float]] | None = None,
    calendar: XNYSCalendar | None = None,
) -> AuditCorpus:
    """Load v2/v3 generation DBs read-only with atomic marks and fail-closed actions."""
    cal = calendar or XNYSCalendar()
    hist_mcap = historical_market_caps or {}
    db_meta: list[dict[str, Any]] = []
    signals_by_id: dict[str, SignalEvent] = {}
    closes: dict[str, dict[str, float]] = defaultdict(dict)
    opens: dict[str, dict[str, float]] = defaultdict(dict)
    mark_adj: dict[str, dict[str, int]] = defaultdict(dict)
    mark_keys: set[tuple[str, str]] = set()
    bench_best: dict[tuple[str, str], tuple[tuple[str, str, str], float]] = {}
    seen_actions: dict[str, tuple[Any, ...]] = {}
    splits_dec: dict[tuple[str, str], Decimal] = {}
    divs_dec: dict[tuple[str, str], Decimal] = {}
    blocked_actions: set[tuple[str, str]] = set()
    action_dates: dict[str, set[str]] = defaultdict(set)
    regimes: dict[str, dict[str, Any]] = {}
    committee_records: list[CommitteeRecord] = []
    seen_comm_sha: dict[tuple[str, str, str, str], str] = {}
    ticker_ctx_meta: dict[tuple[str, str], tuple[str, str]] = {}
    dup_signals = dup_comm = 0

    for raw_path in db_paths:
        path = Path(raw_path)
        with GenerationDB.open_readonly(path) as db:
            schema_ver = db.schema_version()
            with db.connect(readonly=True) as conn:
                sig_rows = conn.execute(
                    "SELECT s.signal_id, s.event_key, s.strategy, s.ticker, s.direction, s.reference_session, "
                    "c.payload_json AS context_json FROM signals s LEFT JOIN signal_candidate_contexts c "
                    "ON c.signal_id = s.signal_id ORDER BY s.reference_session, s.signal_id"
                ).fetchall()
                mark_rows = conn.execute("SELECT ticker, session, open, close, adjusted FROM marks ORDER BY ticker, session").fetchall()
                action_rows = conn.execute(
                    "SELECT action_id, ticker, session, action_type, ratio, cash_per_share, source, verified "
                    "FROM corporate_actions ORDER BY ticker, session, action_type, action_id"
                ).fetchall()
                bench_rows = conn.execute(
                    "SELECT epoch_id, symbol, session, close, observed_at, observation_id FROM benchmark_observations "
                    "WHERE valid = 1 AND return_basis = ? ORDER BY symbol, session, epoch_id, observed_at, observation_id",
                    (BENCHMARK_RETURN_BASIS,),
                ).fetchall()
                regime_rows = conn.execute("SELECT session, payload_json FROM regime_snapshots ORDER BY session").fetchall()
                comm_rows = conn.execute(
                    "SELECT cohort_id, session, epoch_id, policy_id, payload_json, payload_sha256 "
                    "FROM committee_decisions ORDER BY session, cohort_id, epoch_id, policy_id"
                ).fetchall()

        db_meta.append({
            "path": str(path), "schema_version": schema_ver, "signals": len(sig_rows),
            "marks": len(mark_rows), "corporate_actions": len(action_rows),
            "benchmark_observations": len(bench_rows), "committee_decisions": len(comm_rows),
        })

        for r in mark_rows:
            tkr, sess = str(r["ticker"]).strip().upper(), str(r["session"]).strip()
            if not tkr or not sess:
                continue
            c_val = _parse_text_float(r["close"], positive=True)
            if c_val is None:
                closes[tkr].pop(sess, None); opens[tkr].pop(sess, None); mark_adj[tkr].pop(sess, None)
                mark_keys.discard((tkr, sess))
                continue
            closes[tkr][sess], mark_adj[tkr][sess] = c_val, int(r["adjusted"])
            mark_keys.add((tkr, sess))
            o_val = _parse_text_float(r["open"], positive=True)
            if o_val is not None:
                opens[tkr][sess] = o_val
            else:
                opens[tkr].pop(sess, None)

        for r in action_rows:
            aid, tkr, sess = str(r["action_id"]), str(r["ticker"]).strip().upper(), str(r["session"]).strip()
            atype, source, verified = str(r["action_type"] or "").strip(), str(r["source"] or "").strip(), int(r["verified"])
            r_dec, c_dec = _parse_decimal(r["ratio"]), _parse_decimal(r["cash_per_share"])
            sig_tup = (tkr, sess, atype, r_dec if r_dec is not None else r["ratio"], c_dec if c_dec is not None else r["cash_per_share"], source, verified)
            if tkr and sess:
                action_dates[tkr].add(sess)
            if aid in seen_actions:
                prev = seen_actions[aid]
                if prev != sig_tup:
                    blocked_actions.update({(prev[0], prev[1]), (tkr, sess)})
                    if prev[0] and prev[1]:
                        action_dates[prev[0]].add(prev[1])
                continue
            seen_actions[aid] = sig_tup
            key = (tkr, sess)
            if verified != 1 or not source or not _is_xnys(cal, sess):
                blocked_actions.add(key)
            elif atype == "split":
                if r_dec is None or r_dec <= 0 or r["cash_per_share"] is not None or (key in splits_dec and splits_dec[key] != r_dec):
                    blocked_actions.add(key)
                else:
                    splits_dec[key] = r_dec
            elif atype == "cash_dividend":
                if key in divs_dec or c_dec is None or c_dec < 0 or r["ratio"] is not None:
                    blocked_actions.add(key)
                else:
                    divs_dec[key] = c_dec
            else:
                blocked_actions.add(key)

        for r in bench_rows:
            sym, sess, c_val = str(r["symbol"]).strip().upper(), str(r["session"]).strip(), _parse_text_float(r["close"], positive=True)
            if sym and sess and c_val is not None:
                tie = (str(r["epoch_id"]), str(r["observed_at"]), str(r["observation_id"]))
                prev_b = bench_best.get((sym, sess))
                if prev_b is None or tie >= prev_b[0]:
                    bench_best[(sym, sess)] = (tie, c_val)

        for r in regime_rows:
            sess = str(r["session"]).strip()
            if sess and r["payload_json"] and isinstance((parsed := loads_json_strict(str(r["payload_json"]))), dict):
                regimes[sess] = parsed

        for r in sig_rows:
            sig_id = str(r["signal_id"])
            if sig_id in signals_by_id:
                dup_signals += 1
                continue
            sb, jb, ctx_mcap, sector = _unpack_meta(r["context_json"])
            tkr, sess, direction = str(r["ticker"]).strip().upper(), str(r["reference_session"]).strip(), str(r["direction"]).strip().lower()
            meta = dict(sb["metadata"]) if isinstance(sb.get("metadata"), Mapping) else {}
            raw_dir = str(meta.get("raw_direction") or direction).strip().lower()
            raw_dir = raw_dir if raw_dir in {"long", "short"} else direction
            mcap, mcap_src = (ctx_mcap, "signal_context") if ctx_mcap is not None else ((hist_mcap[(tkr, sess)], "historical_mapping") if (tkr, sess) in hist_mcap else (None, "missing"))
            cap_tier = classify_cap_tier(mcap)
            prev_cap, prev_sec = ticker_ctx_meta.get((tkr, sess), ("etf_or_unknown", "unknown"))
            ticker_ctx_meta[(tkr, sess)] = (cap_tier if cap_tier != "etf_or_unknown" else prev_cap, sector if sector != "unknown" else prev_sec)
            sv = _parse_text_float(sb.get("score"))
            score = 0.0 if (sv := sv if sv is not None else _parse_text_float(jb.get("score"))) is None else sv
            raw_sv, conf_v, llm_c = _parse_text_float(sb.get("raw_signal_score")), _parse_text_float(sb.get("confidence")), _parse_text_float(sb.get("llm_conviction"))
            if llm_c is None and isinstance((la := meta.get("llm_analysis")), Mapping):
                llm_c = _parse_text_float(la.get("conviction") if la.get("conviction") is not None else la.get("score"))
            signals_by_id[sig_id] = SignalEvent(
                sig_id, sess, str(r["strategy"]).strip(), tkr, direction, raw_dir, str(r["event_key"] or ""),
                score, score if raw_sv is None else raw_sv, score if conf_v is None else conf_v,
                llm_c, bool(sb.get("journal_only", False)), sector, mcap, mcap_src, cap_tier,
                tuple(str(t) for t in sb.get("strategy_tags", ()) if isinstance(t, str) and t),
                tuple(str(t) for t in sb.get("risk_tags", ()) if isinstance(t, str) and t), meta,
            )

        for r in comm_rows:
            pj, sha = r["payload_json"], r["payload_sha256"]
            cid, sess, eid, pid = str(r["cohort_id"]), str(r["session"]).strip(), str(r["epoch_id"]), str(r["policy_id"])
            if not isinstance(pj, str) or not isinstance(sha, str) or not sha:
                raise ValueError(f"committee_decisions digest mismatch in {path} for {cid}/{sess}")
            actual_sha = hashlib.sha256(pj.encode("utf-8")).hexdigest()
            if actual_sha != sha:
                raise ValueError(f"committee_decisions digest mismatch in {path} for {cid}/{sess}")
            ckey = (cid, sess, eid, pid)
            if ckey in seen_comm_sha:
                if seen_comm_sha[ckey] != actual_sha:
                    raise ValueError(f"conflicting committee_decisions across DBs for {cid}/{sess}")
                dup_comm += 1
                continue
            seen_comm_sha[ckey] = actual_sha
            payload = loads_json_strict(pj)
            if not isinstance(payload, dict):
                continue
            sobj = payload.get("status") if isinstance(payload.get("status"), dict) else {}
            recs = tuple(x for x in payload["recommendations"] if isinstance(x, dict)) if isinstance(payload.get("recommendations"), list) else ()
            sel_ids = frozenset(str(x) for x in sobj["selected_signal_ids"]) if isinstance(sobj.get("selected_signal_ids"), list) else frozenset()
            m = _COHORT_RE.fullmatch(cid)
            committee_records.append(CommitteeRecord(
                cid, m.group(1) if m else str(sobj.get("horizon") or payload.get("horizon") or "unknown"),
                m.group(2) if m else str(sobj.get("size_profile") or payload.get("size_profile") or "unknown"),
                sess, eid, pid, str(sobj.get("status") or payload.get("status_label") or ""), recs, sel_ids,
            ))

    for (sym, sess), (_, c_val) in sorted(bench_best.items()):
        if (sym, sess) not in mark_keys:
            closes[sym][sess], mark_adj[sym][sess] = c_val, 1
    for rt, series in (external_prices or {}).items():
        tkr = str(rt).strip().upper()
        for rs, rp in series.items():
            sess, px = date.fromisoformat(str(rs).strip()).isoformat(), _parse_text_float(rp, positive=True)
            if tkr and px is not None and sess not in closes[tkr]:
                closes[tkr][sess], mark_adj[tkr][sess] = px, 1
    for bkey in blocked_actions:
        splits_dec.pop(bkey, None); divs_dec.pop(bkey, None)

    return AuditCorpus(
        db_meta, sorted(signals_by_id.values(), key=lambda e: (e.session, e.signal_id)), dup_signals,
        dict(closes), dict(opens), dict(mark_adj),
        sum(1 for sm in mark_adj.values() for f in sm.values() if f == 0),
        {k: float(v) for k, v in splits_dec.items()}, {k: float(v) for k, v in divs_dec.items()},
        blocked_actions, {t: tuple(sorted(ds)) for t, ds in action_dates.items()},
        regimes, committee_records, dup_comm, ticker_ctx_meta, splits_dec, divs_dec,
    )


def _eval_total_return(corpus: AuditCorpus, ticker: str, entry_s: str, exit_s: str, entry_px: float, exit_px: float) -> tuple[float | None, str | None, int, int]:
    if not (source_number(entry_px) and source_number(exit_px) and float(entry_px) > 0.0 and float(exit_px) > 0.0):
        return None, "invalid_mark", 0, 0
    if exit_s < entry_s:
        return None, "invalid_session_order", 0, 0
    adj_map = corpus.mark_adjusted.get(ticker, {})
    e_adj, x_adj = adj_map.get(entry_s, 1), adj_map.get(exit_s, 1)
    if e_adj != x_adj or any(flag != e_adj for s, flag in adj_map.items() if entry_s < s < exit_s):
        return None, "adjusted_flag_mismatch", 0, 0
    shares, dist, ns, nd = Decimal(1), Decimal(0), 0, 0
    try:
        if e_adj == 0 and exit_s > entry_s:
            dates = corpus.actions_by_ticker.get(ticker, ())
            pos = bisect_right(dates, entry_s)
            while pos < len(dates) and dates[pos] <= exit_s:
                key = (ticker, dates[pos])
                pos += 1
                if key in corpus.blocked_actions:
                    return None, "unadjusted_corporate_action", 0, 0
                if (sr := corpus._splits_dec.get(key)) is not None:
                    shares *= sr
                    ns += 1
                elif key in corpus.verified_splits:
                    shares *= Decimal(str(corpus.verified_splits[key]))
                    ns += 1
                if (dv := corpus._divs_dec.get(key)) is not None:
                    dist += shares * dv
                    nd += 1
                elif key in corpus.verified_dividends:
                    dist += shares * Decimal(str(corpus.verified_dividends[key]))
                    nd += 1
        e_dec, x_dec = Decimal(str(float(entry_px))), Decimal(str(float(exit_px)))
        ret = float((x_dec * shares + dist - e_dec) / e_dec)
    except (DecimalException, OverflowError):
        return None, "invalid_mark", 0, 0
    return (ret, None, ns, nd) if math.isfinite(ret) else (None, "invalid_mark", 0, 0)


def compute_total_return(
    corpus: AuditCorpus, ticker: str, entry_session: str, exit_session: str,
    *, entry_price: float | None = None, exit_price: float | None = None,
) -> tuple[float | None, str | None]:
    """Compute fail-closed total shareholder return over ``(entry_session, exit_session]``."""
    tkr = ticker.strip().upper()
    series = corpus.closes.get(tkr, {})
    e_px = series.get(entry_session) if entry_price is None else entry_price
    x_px = series.get(exit_session) if exit_price is None else exit_price
    if e_px is None or x_px is None:
        return None, "missing_mark"
    ret, reason, _, _ = _eval_total_return(corpus, tkr, entry_session, exit_session, e_px, x_px)
    return ret, reason


def build_return_grid(corpus: AuditCorpus, *, calendar: XNYSCalendar | None = None) -> ReturnGrid:
    """Build single-session total-return grid over official ``XNYSCalendar`` sessions."""
    cal = calendar or XNYSCalendar()
    all_sessions = [s for series in corpus.closes.values() for s in series]
    if not all_sessions:
        return ReturnGrid((), {}, {}, set(), corpus.unadjusted_marks_count, 0, 0, 0)
    cal_sessions = xnys_sessions_between(min(all_sessions), max(all_sessions), calendar=cal)
    sess_idx = {s: i for i, s in enumerate(cal_sessions)}
    returns: dict[str, dict[str, float]] = {}
    blocked_steps: set[tuple[str, str]] = set()
    splits_applied = divs_applied = skipped = 0

    for tkr, series in corpus.closes.items():
        ordered = sorted(s for s in series if s in sess_idx)
        tkr_ret: dict[str, float] = {}
        for prev_s, cur_s in zip(ordered, ordered[1:]):
            ret, reason, ns, nd = _eval_total_return(corpus, tkr, prev_s, cur_s, series[prev_s], series[cur_s])
            if reason is not None:
                blocked_steps.add((tkr, cur_s)); skipped += 1
            elif sess_idx[cur_s] - sess_idx[prev_s] == 1 and ret is not None:
                tkr_ret[cur_s] = ret; splits_applied += ns; divs_applied += nd
        if tkr_ret:
            returns[tkr] = tkr_ret

    if cal_sessions:
        first_s, last_s = cal_sessions[0], cal_sessions[-1]
        for tkr, ex_date in corpus.blocked_actions:
            adj_map = corpus.mark_adjusted.get(tkr, {})
            if not any(flag == 0 for flag in adj_map.values()):
                continue
            target_s = ex_date if ex_date in sess_idx else None
            if target_s is None and first_s < ex_date <= last_s:
                try:
                    mapped = cal.next_session(date.fromisoformat(ex_date)).isoformat()
                    target_s = mapped if mapped in sess_idx else None
                except (ValueError, KeyError, IndexError):
                    target_s = None
            if target_s is not None and adj_map.get(target_s, 0) == 0:
                blocked_steps.add((tkr, target_s))

    return ReturnGrid(cal_sessions, sess_idx, returns, blocked_steps, corpus.unadjusted_marks_count, splits_applied, divs_applied, skipped)


__all__ = [
    "AuditCorpus", "BENCHMARK_RETURN_BASIS", "CAP_TIERS", "CommitteeRecord", "FORBIDDEN_DB_BASENAMES",
    "ReturnGrid", "SQLITE_MAGIC", "SignalEvent", "TIER1_FORBIDDEN_TABLES", "assert_not_tier1_db",
    "build_return_grid", "classify_cap_tier", "compute_total_return", "fetch_strict_json", "fmt_num",
    "format_utc_iso", "from_epoch_us", "load_readonly_corpus", "loads_json_strict",
    "parse_epoch_ms_utc", "parse_utc_timestamp", "read_file_header", "require_finite_float",
    "to_epoch_us", "write_report_files", "xnys_sessions_between",
]
