"""Bounded two-hop Tier B pull search with strict causal anti-lookahead guards.

Enforces read-only tool allowlisting, hop/call/byte/deadline budgets, strict
non-eval ``prev:<call_id>.<path>`` chaining, fail-closed filtering of future
and undated items, 16:00 ET SEC ``acceptanceDateTime`` cutoffs, historical-replay
blocking of live non-point-in-time endpoints, and file-backed timestamp caching.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time as dt_time, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.request_policy import PROVIDER_LIMITS, provider_budget
from tradingagents.strategies.http_client import stream_bounded_bytes, strip_url_query
from tradingagents.strategies.orchestration._io import atomic_write_text
from tradingagents.strategies.runtime_deadline import (
    ModelDeadlineExceeded,
    current_model_deadline,
    model_timeout,
)

MAX_HOPS, MIN_CALLS, DEFAULT_MAX_CALLS, MAX_CALLS_HARD_CAP = 2, 3, 6, 6
MAX_CALL_OUTPUT_BYTES = 8 * 1024
DEFAULT_SEC_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_SEC_RATE_LIMITS: tuple[tuple[int, float], ...] = ((8, 1),)
SEC_USER_AGENT_ENV = "EVENTEDGE_SEC_USER_AGENT"
SEC_SUBMISSIONS_URL_TEMPLATE = "https://data.sec.gov/submissions/CIK{cik}.json"
EASTERN_TZ = ZoneInfo("America/New_York")
SESSION_CLOSE_ET = dt_time(16, 0)

TOOL_POINT_IN_TIME: dict[str, bool] = {
    "get_company_profile": False,
    "get_short_interest": True,
    "get_trailing_returns": True,
    "get_company_news": True,
    "get_sec_submissions": True,
    "get_prediction_market": False,
    "get_prior_journal": True,
}
ALLOWLISTED_TOOLS: frozenset[str] = frozenset(TOOL_POINT_IN_TIME)

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INDEX_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_TZ_COMPACT_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_FRAC_RE = re.compile(r"\.(\d+)")
_CALL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_DATETIME_KEYS = ("available_at", "observed_at", "published_at", "timestamp", "recorded_at", "captured_at")
_ENV_TS_KEYS = ("recorded_at", "observed_at", "available_at", "captured_at")
_DATE_FALLBACK_KEYS = ("date", "session", "settlement_date")
_ENVELOPE_LIST_KEYS = ("items", "filings", "articles", "news", "markets", "returns", "entries", "records")
_SEC_FILING_COLS = ("accessionNumber", "form", "filingDate", "acceptanceDateTime", "primaryDocument", "primaryDocDescription")
_VALID_DIRECTIONS = frozenset({"long", "short", "neutral"})


class InvalidRefError(ValueError):
    """Raised when a ``prev:<call_id>.<path>`` reference violates safety rules."""


@dataclass(frozen=True)
class PullExecutionContext:
    as_of_session: str
    as_of_cutoff_utc: datetime
    now_utc: datetime
    is_historical: bool
    deadline_monotonic: float | None = None


PullToolHandler = Callable[[dict[str, Any], PullExecutionContext], Any]
SnapshotLookup = Callable[[str, dict[str, Any], str], Mapping[str, Any] | None]


@dataclass(frozen=True)
class PullToolSpec:
    name: str
    handler: PullToolHandler | None
    point_in_time: bool
    is_snapshot_backed: bool = False


@dataclass(frozen=True)
class PullCallSpec:
    call_id: str
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    hop: int = 1


@dataclass(frozen=True)
class PullCallReceipt:
    """Immutable audit receipt for one pull-search tool call."""

    call_id: str
    hop: int
    tool: str
    args: dict[str, Any]
    resolved_args: dict[str, Any] | None
    cache_key: str | None
    cache_hit: bool
    status: str
    truncated: bool
    raw_bytes: int
    output_bytes: int
    payload_sha256: str | None
    dropped_future_items: int
    dropped_undated_items: int
    recorded_at: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PullSearchBundle:
    """Deterministic result bundle across all calls in a pull-search execution."""

    as_of_session: str
    as_of_cutoff: str
    is_historical: bool
    max_hops: int
    max_calls: int
    max_output_bytes: int
    executed_calls: int
    cache_hits: int
    cache_misses: int
    dropped_future_items: int
    dropped_undated_items: int
    receipts: tuple[PullCallReceipt, ...]
    outputs: dict[str, Any]
    bundle_sha256: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["receipts"] = list(data["receipts"])
        return data


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_utc(value: datetime | str, *, name: str = "timestamp") -> datetime:
    """Parse/validate a timezone-aware datetime or ISO-8601 string and return UTC."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware (naive datetime rejected)")
        return value.astimezone(timezone.utc)
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty timezone-aware ISO-8601 string")
    text = value.strip()
    if _DATE_ONLY_RE.fullmatch(text):
        raise ValueError(f"{name} must include time and timezone (date-only rejected): {text!r}")
    text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else _TZ_COMPACT_RE.sub(r"\1:\2", text)
    # Python 3.10 fromisoformat requires 0, 3, or 6 fractional digits.
    text = _FRAC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{name} is not a valid ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware (naive datetime rejected): {value!r}")
    return parsed.astimezone(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    utc_dt = normalize_utc(dt, name="dt")
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if utc_dt.microsecond else "%Y-%m-%dT%H:%M:%SZ"
    return utc_dt.strftime(fmt)


def session_close_cutoff_utc(session: str | date) -> datetime:
    """Return the 16:00 America/New_York session close cutoff normalized to UTC."""
    if isinstance(session, datetime):
        raise ValueError("as_of_session must be a YYYY-MM-DD date string or date, not datetime")
    if isinstance(session, date):
        session_date = session
    elif type(session) is str and _DATE_ONLY_RE.fullmatch(session.strip()):
        session_date = date.fromisoformat(session.strip())
    else:
        raise ValueError(f"as_of_session must be YYYY-MM-DD, got {session!r}")
    return datetime.combine(session_date, SESSION_CLOSE_ET, tzinfo=EASTERN_TZ).astimezone(timezone.utc)


def compute_cache_key(tool: str, args: Mapping[str, Any], as_of_session: str) -> str:
    """Compute deterministic ``sha256(tool, canonical_args, as_of_session)``."""
    return _sha256_hex(_canonical_json_bytes({"tool": tool, "args": dict(args), "as_of_session": as_of_session}))


def _normalize_cik(raw_cik: Any) -> str:
    if isinstance(raw_cik, bool) or not isinstance(raw_cik, (int, str)):
        raise ValueError(f"cik must be 1-10 decimal digits, got {raw_cik!r}")
    digits = str(raw_cik).strip()
    if digits.upper().startswith("CIK"):
        digits = digits[3:].strip()
    if not digits.isdigit() or not 1 <= len(digits) <= 10:
        raise ValueError(f"cik must be 1-10 decimal digits, got {raw_cik!r}")
    return f"{int(digits):010d}"


def normalize_sec_submissions(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Convert raw ``data.sec.gov/submissions`` columnar JSON into flat filing dicts."""
    filings = raw.get("filings")
    if not (isinstance(filings, Mapping) and isinstance(filings.get("recent"), Mapping)):
        return dict(raw)
    recent = filings["recent"]
    count = max((len(recent[c]) for c in _SEC_FILING_COLS if isinstance(recent.get(c), list)), default=0)
    items = [
        {c: recent[c][i] for c in _SEC_FILING_COLS if isinstance(recent.get(c), list) and i < len(recent[c])}
        for i in range(count)
    ]
    out: dict[str, Any] = {"items": items}
    for key in ("cik", "name", "sic", "sicDescription"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    if isinstance(raw.get("tickers"), list):
        out["tickers"] = [str(t) for t in raw["tickers"][:8]]
    return out


def fetch_sec_submissions(
    cik: str | int, *, user_agent: str | None = None, timeout: float = 15.0,
    max_bytes: int = DEFAULT_SEC_MAX_BYTES, deadline: float | None = None, client: Any = None,
) -> dict[str, Any]:
    """Fetch bounded SEC EDGAR submissions JSON; fail closed without User-Agent."""
    ua = (user_agent if user_agent is not None else os.environ.get(SEC_USER_AGENT_ENV, "")).strip()
    if not ua:
        raise SourceFetchError(f"{SEC_USER_AGENT_ENV} is required for SEC EDGAR requests", reason_code="provider_error")
    url = SEC_SUBMISSIONS_URL_TEMPLATE.format(cik=_normalize_cik(cik))
    now_mono = time.monotonic()
    eff_deadline = deadline if deadline is not None else now_mono + timeout
    if current_model_deadline() is not None:
        eff_deadline = min(eff_deadline, now_mono + model_timeout(timeout))
    limits = PROVIDER_LIMITS.get("sec_edgar", DEFAULT_SEC_RATE_LIMITS)
    with provider_budget("sec_edgar", eff_deadline, limits=limits):
        try:
            status, _, body = stream_bounded_bytes(
                url, headers={"User-Agent": ua, "Accept": "application/json"},
                timeout=timeout, max_bytes=max_bytes, deadline=eff_deadline, provider="sec_edgar", client=client,
            )
        except SourceFetchError:
            raise
        except Exception as exc:
            raise SourceFetchError(f"SEC submissions fetch failed: {strip_url_query(str(exc))}", reason_code="transport_error") from None
    if status != 200:
        raise SourceFetchError(f"SEC submissions request failed (HTTP {status})", reason_code="http_error", http_status=status)
    try:
        payload = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError):
        raise SourceFetchError("SEC submissions response is not valid strict JSON", reason_code="invalid_response") from None
    if not isinstance(payload, dict):
        raise SourceFetchError("SEC submissions response must be a JSON object", reason_code="invalid_response")
    return normalize_sec_submissions(payload)


def build_default_tool_registry(
    handlers: Mapping[str, PullToolHandler] | None = None,
    *, snapshot_backed_tools: Sequence[str] = (),
) -> dict[str, PullToolSpec]:
    """Build the allowlisted read-only tool registry with optional handler overrides."""
    overrides, snap_set = dict(handlers or {}), set(snapshot_backed_tools)
    if set(overrides) - ALLOWLISTED_TOOLS:
        raise ValueError(f"un-allowlisted pull tool(s): {sorted(set(overrides) - ALLOWLISTED_TOOLS)}")
    if snap_set - ALLOWLISTED_TOOLS:
        raise ValueError(f"un-allowlisted snapshot-backed tool(s): {sorted(snap_set - ALLOWLISTED_TOOLS)}")

    def _sec_default(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        return fetch_sec_submissions(args.get("cik", ""), deadline=ctx.deadline_monotonic)

    return {
        name: PullToolSpec(
            name=name,
            handler=overrides.get(name) if name in overrides else (_sec_default if name == "get_sec_submissions" else None),
            point_in_time=pit,
            is_snapshot_backed=name in snap_set,
        )
        for name, pit in TOOL_POINT_IN_TIME.items()
    }


def _safe_utc(value: Any, name: str) -> datetime | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return normalize_utc(value, name=name)
    except ValueError:
        return None


def _extract_item_timestamp(item: Mapping[str, Any], *, tool: str) -> datetime | None:
    if tool == "get_sec_submissions":
        raw = item.get("acceptanceDateTime")
        return _safe_utc(item.get("acceptance_datetime") if raw is None else raw, "acceptanceDateTime")
    for key in _DATETIME_KEYS:
        if item.get(key) is not None:
            return _safe_utc(item[key], key)
    for key in _DATE_FALLBACK_KEYS:
        val = item.get(key)
        if val is None:
            continue
        if (isinstance(val, str) and _DATE_ONLY_RE.fullmatch(val.strip())) or (isinstance(val, date) and not isinstance(val, datetime)):
            try:
                return session_close_cutoff_utc(val.strip() if isinstance(val, str) else val)
            except ValueError:
                return None
        return _safe_utc(val, key)
    return None


def filter_causal_payload(
    payload: Any, *, tool: str, as_of_cutoff_utc: datetime, as_of_session: str,
) -> tuple[Any, int, int]:
    """Filter future and undated items fail-closed; return ``(filtered, future, undated)``."""
    cutoff = normalize_utc(as_of_cutoff_utc, name="as_of_cutoff_utc")
    if tool == "get_sec_submissions":
        cutoff = min(cutoff, session_close_cutoff_utc(as_of_session))
        if isinstance(payload, Mapping):
            payload = normalize_sec_submissions(payload)

    def _filter_seq(seq: Sequence[Any]) -> tuple[list[Any], int, int]:
        kept, future, undated = [], 0, 0
        for elem in seq:
            if not isinstance(elem, Mapping):
                undated += 1
                continue
            ts = _extract_item_timestamp(elem, tool=tool)
            if ts is None:
                undated += 1
            elif ts > cutoff:
                future += 1
            else:
                kept.append(dict(elem))
        return kept, future, undated

    if isinstance(payload, (list, tuple)):
        return _filter_seq(payload)
    if not isinstance(payload, Mapping):
        return None, 0, 1
    list_keys = [k for k in _ENVELOPE_LIST_KEYS if isinstance(payload.get(k), (list, tuple))]
    if list_keys:
        total_raw = sum(len(payload[k]) for k in list_keys)
        for env_key in _ENV_TS_KEYS:
            if payload.get(env_key) is not None:
                env_ts = _safe_utc(payload[env_key], env_key)
                if env_ts is None:
                    return {**payload, **{k: [] for k in list_keys}}, 0, max(1, total_raw)
                if env_ts > cutoff:
                    return {**payload, **{k: [] for k in list_keys}}, max(1, total_raw), 0
                break
        out = dict(payload)
        total_future = total_undated = 0
        for key in list_keys:
            kept, future, undated = _filter_seq(payload[key])
            out[key] = kept
            total_future += future
            total_undated += undated
        return out, total_future, total_undated
    ts = _extract_item_timestamp(payload, tool=tool)
    if ts is None:
        return {}, 0, 1
    return ({}, 1, 0) if ts > cutoff else (dict(payload), 0, 0)


def truncate_payload_to_bytes(payload: Any, *, max_bytes: int = MAX_CALL_OUTPUT_BYTES) -> tuple[Any, bool, int, int]:
    """Deterministically bound canonical JSON payload to ``<= max_bytes`` UTF-8 bytes."""
    raw = _canonical_json_bytes(payload)
    raw_len = len(raw)
    if raw_len <= max_bytes:
        return payload, False, raw_len, raw_len

    def _bsearch(hi: int, build: Callable[[int], Any]) -> Any | None:
        lo, best = 0, None
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = build(mid)
            if len(_canonical_json_bytes(cand)) <= max_bytes:
                best, lo = cand, mid + 1
            else:
                hi = mid - 1
        return best

    fitted: Any | None = None
    if isinstance(payload, list):
        fitted = _bsearch(len(payload), lambda k: list(payload[:k]))
    elif isinstance(payload, Mapping):
        lk = next((k for k in _ENVELOPE_LIST_KEYS if isinstance(payload.get(k), list)), None)
        if lk is not None:
            fitted = _bsearch(len(payload[lk]), lambda k: {**payload, lk: list(payload[lk][:k]), "truncated": True})
    if fitted is not None:
        return fitted, True, raw_len, len(_canonical_json_bytes(fitted))

    fallback = _bsearch(
        min(raw_len, max_bytes),
        lambda n: {"truncated": True, "preview": raw[:n].decode("utf-8", errors="ignore")},
    )
    if fallback is None:
        fallback = {"truncated": True} if len(_canonical_json_bytes({"truncated": True})) <= max_bytes else {}
    return fallback, True, raw_len, len(_canonical_json_bytes(fallback))


def _iter_prev_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.startswith("prev:") else []
    if isinstance(value, Mapping):
        return [s for v in value.values() for s in _iter_prev_strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _iter_prev_strings(v)]
    return []


def _parse_prev_ref(expr: str) -> tuple[str, tuple[str, ...]]:
    body = expr[5:]
    parts = body.split(".") if body else []
    if not parts or any(not seg for seg in parts):
        raise InvalidRefError(f"malformed reference: {expr!r}")
    if any(seg.startswith("_") for seg in parts):
        raise InvalidRefError(f"private/dunder segment forbidden: {expr!r}")
    return parts[0], tuple(parts[1:])


def _find_cyclic_call_ids(calls: Sequence[PullCallSpec]) -> set[str]:
    edges: dict[str, set[str]] = {c.call_id: set() for c in calls}
    for call in calls:
        for expr in _iter_prev_strings(call.args):
            try:
                target, _ = _parse_prev_ref(expr)
            except InvalidRefError:
                continue
            if target in edges:
                edges[call.call_id].add(target)
    cyclic: set[str] = set()
    state: dict[str, int] = {}
    stack: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(edges[node]):
            if nxt == node:
                cyclic.add(node)
            elif state.get(nxt, 0) == 1:
                cyclic.update(stack[stack.index(nxt) :])
            elif state.get(nxt, 0) == 0:
                _dfs(nxt)
        stack.pop()
        state[node] = 2

    for cid in edges:
        if state.get(cid, 0) == 0:
            _dfs(cid)
    return cyclic


def resolve_prev_args(
    args: Mapping[str, Any], *, current_call_id: str, current_hop: int,
    known_hops: Mapping[str, int], completed_outputs: Mapping[str, Any], cyclic_ids: set[str],
) -> dict[str, Any]:
    """Resolve ``prev:<call_id>.<path>`` single-pass with zero ``eval``/``getattr``."""
    if current_call_id in cyclic_ids:
        raise InvalidRefError(f"cyclic reference involving {current_call_id!r}")

    def _resolve_one(expr: str) -> Any:
        target_id, segments = _parse_prev_ref(expr)
        if target_id == current_call_id:
            raise InvalidRefError(f"self reference forbidden: {expr!r}")
        if target_id not in known_hops:
            raise InvalidRefError(f"unknown call_id {target_id!r}")
        if known_hops[target_id] > current_hop or target_id not in completed_outputs:
            raise InvalidRefError(f"forward or unavailable reference {target_id!r}")
        node = completed_outputs[target_id]
        for seg in segments:
            if isinstance(node, Mapping):
                if seg not in node:
                    raise InvalidRefError(f"missing key {seg!r} in {expr!r}")
                node = node[seg]
            elif isinstance(node, (list, tuple)):
                if not _INDEX_RE.fullmatch(seg) or int(seg) >= len(node):
                    raise InvalidRefError(f"invalid or out-of-bounds index {seg!r} in {expr!r}")
                node = node[int(seg)]
            else:
                raise InvalidRefError(f"cannot traverse scalar at {seg!r} in {expr!r}")
        return node

    def _walk(val: Any) -> Any:
        if isinstance(val, str) and val.startswith("prev:"):
            return _resolve_one(val)
        if isinstance(val, Mapping):
            return {str(k): _walk(v) for k, v in val.items()}
        if isinstance(val, (list, tuple)):
            return [_walk(v) for v in val]
        return val

    return {str(k): _walk(v) for k, v in args.items()}


def _assert_no_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink cache path: {path}")


def _read_cache_entry(cache_dir: Path, cache_key: str, *, tool: str, as_of_session: str) -> tuple[datetime, Any] | None:
    _assert_no_symlink(cache_dir)
    entry_path = cache_dir / f"{cache_key}.json"
    _assert_no_symlink(entry_path)
    if not entry_path.exists():
        return None
    try:
        raw = json.loads(entry_path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if (
        not isinstance(raw, dict) or raw.get("cache_key") != cache_key
        or raw.get("tool") != tool or raw.get("as_of_session") != as_of_session or "payload" not in raw
    ):
        return None
    ts = _safe_utc(raw.get("recorded_at"), "cache.recorded_at")
    return (ts, raw["payload"]) if ts is not None else None


def _write_cache_entry(
    cache_dir: Path, cache_key: str, *, tool: str, as_of_session: str,
    as_of_cutoff_iso: str, recorded_at_iso: str, payload: Any,
) -> None:
    _assert_no_symlink(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    entry_path = cache_dir / f"{cache_key}.json"
    _assert_no_symlink(entry_path)
    envelope = {
        "cache_key": cache_key, "tool": tool, "as_of_session": as_of_session,
        "as_of_cutoff": as_of_cutoff_iso, "recorded_at": recorded_at_iso, "payload": payload,
    }
    atomic_write_text(entry_path, json.dumps(envelope, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")


def _extract_snapshot_entry(raw: Mapping[str, Any]) -> tuple[datetime, Any] | None:
    if "payload" in raw and "recorded_at" in raw:
        ts = _safe_utc(raw["recorded_at"], "snapshot.recorded_at")
        return (ts, raw["payload"]) if ts is not None else None
    for key in _ENV_TS_KEYS:
        if raw.get(key) is not None:
            ts = _safe_utc(raw[key], f"snapshot.{key}")
            return (ts, dict(raw)) if ts is not None else None
    return None


def _lookup_snapshot(
    snapshots: Mapping[str, Any] | SnapshotLookup | None, *, cache_key: str,
    tool: str, resolved_args: dict[str, Any], as_of_session: str,
) -> tuple[datetime, Any] | None:
    if snapshots is None:
        return None
    if callable(snapshots):
        entry = snapshots(tool, resolved_args, as_of_session)
    else:
        sig = _canonical_json_bytes(resolved_args).decode("utf-8")
        entry = snapshots.get(cache_key) or snapshots.get(f"{tool}:{as_of_session}:{sig}") or snapshots.get(f"{tool}:{sig}")
    return _extract_snapshot_entry(entry) if isinstance(entry, Mapping) else None


def _validate_bounds(max_hops: int, max_calls: int, max_output_bytes: int) -> None:
    if type(max_hops) is not int or not 1 <= max_hops <= MAX_HOPS:
        raise ValueError(f"max_hops must be an int in [1, {MAX_HOPS}], got {max_hops!r}")
    if type(max_calls) is not int or not MIN_CALLS <= max_calls <= MAX_CALLS_HARD_CAP:
        raise ValueError(f"max_calls must be an int in [{MIN_CALLS}, {MAX_CALLS_HARD_CAP}], got {max_calls!r}")
    if type(max_output_bytes) is not int or not 64 <= max_output_bytes <= MAX_CALL_OUTPUT_BYTES:
        raise ValueError(f"max_output_bytes must be an int in [64, {MAX_CALL_OUTPUT_BYTES}], got {max_output_bytes!r}")


def _resolve_deadline(deadline_monotonic: float | None, timeout_seconds: float | None) -> float | None:
    if deadline_monotonic is not None and (
        isinstance(deadline_monotonic, bool) or not isinstance(deadline_monotonic, (int, float)) or not math.isfinite(deadline_monotonic)
    ):
        raise ValueError("deadline_monotonic must be a finite float")
    if timeout_seconds is not None and (
        isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be a positive finite float")
    if timeout_seconds is None:
        return deadline_monotonic
    t_dl = time.monotonic() + float(timeout_seconds)
    return t_dl if deadline_monotonic is None else min(deadline_monotonic, t_dl)


def _remaining_deadline(explicit_deadline: float | None) -> float | None:
    now_mono = time.monotonic()
    cands: list[float] = []
    if explicit_deadline is not None:
        if explicit_deadline <= now_mono:
            raise ModelDeadlineExceeded("pull_search_deadline_exhausted")
        cands.append(explicit_deadline)
    if current_model_deadline() is not None:
        cands.append(now_mono + model_timeout())
    return min(cands) if cands else None


def _err_receipt(
    call: PullCallSpec, status: str, error: str, recorded_at: str,
    resolved_args: dict[str, Any] | None = None, cache_key: str | None = None,
) -> PullCallReceipt:
    return PullCallReceipt(
        call.call_id, call.hop, call.tool, dict(call.args), resolved_args, cache_key,
        False, status, False, 0, 0, None, 0, 0, recorded_at, error,
    )


def _fetch_or_load_payload(
    call: PullCallSpec, spec: PullToolSpec, resolved_args: dict[str, Any], cache_key: str, *,
    ctx: PullExecutionContext, cutoff_iso: str, now_iso: str,
    cache_path: Path | None, snapshots: Mapping[str, Any] | SnapshotLookup | None,
) -> tuple[Any, str, bool, PullCallReceipt | None]:
    cached = _read_cache_entry(cache_path, cache_key, tool=call.tool, as_of_session=ctx.as_of_session) if cache_path else None
    if cached is not None:
        cached_ts, cached_payload = cached
        if ctx.is_historical and not spec.point_in_time and cached_ts > ctx.as_of_cutoff_utc:
            return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", "cached non-PIT snapshot recorded after as_of_cutoff", now_iso, resolved_args, cache_key)
        return cached_payload, format_utc_iso(cached_ts), True, None

    snap = _lookup_snapshot(snapshots, cache_key=cache_key, tool=call.tool, resolved_args=resolved_args, as_of_session=ctx.as_of_session)
    if snap is not None:
        snap_ts, raw_payload = snap
        if ctx.is_historical and not spec.point_in_time and snap_ts > ctx.as_of_cutoff_utc:
            return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", "non-PIT snapshot recorded after as_of_cutoff", now_iso, resolved_args, cache_key)
        rec_iso = format_utc_iso(snap_ts)
    elif ctx.is_historical and not spec.point_in_time and not spec.is_snapshot_backed:
        return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", f"live non-point-in-time tool {call.tool!r} blocked on historical replay", now_iso, resolved_args, cache_key)
    elif spec.handler is None:
        return None, now_iso, False, _err_receipt(call, "source_error", f"no handler configured for tool {call.tool!r}", now_iso, resolved_args, cache_key)
    else:
        try:
            raw_payload = spec.handler(dict(resolved_args), ctx)
        except ModelDeadlineExceeded:
            return None, now_iso, False, _err_receipt(call, "deadline_exceeded", "wall-clock deadline exhausted during tool call", now_iso, resolved_args, cache_key)
        except (SourceFetchError, ValueError) as exc:
            return None, now_iso, False, _err_receipt(call, "source_error", strip_url_query(str(exc)), now_iso, resolved_args, cache_key)
        rec_iso = now_iso
        if ctx.is_historical and not spec.point_in_time:
            parsed = _extract_snapshot_entry(raw_payload) if isinstance(raw_payload, Mapping) else None
            if parsed is None or parsed[0] > ctx.as_of_cutoff_utc:
                return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", "snapshot-backed non-PIT payload missing or post-cutoff timestamp", now_iso, resolved_args, cache_key)
            rec_iso, raw_payload = format_utc_iso(parsed[0]), parsed[1]

    if cache_path is not None:
        try:
            _canonical_json_bytes(raw_payload)
        except (TypeError, ValueError) as exc:
            return None, now_iso, False, _err_receipt(call, "invalid_payload", str(exc), now_iso, resolved_args, cache_key)
        _write_cache_entry(cache_path, cache_key, tool=call.tool, as_of_session=ctx.as_of_session, as_of_cutoff_iso=cutoff_iso, recorded_at_iso=rec_iso, payload=raw_payload)
    return raw_payload, rec_iso, False, None


def _execute_single_call(
    idx: int, call: PullCallSpec, *, max_calls: int, max_hops: int, max_output_bytes: int,
    registry: Mapping[str, PullToolSpec], explicit_deadline: float | None,
    known_hops: Mapping[str, int], outputs: Mapping[str, Any], cyclic_ids: set[str],
    session_str: str, cutoff_utc: datetime, cutoff_iso: str, now_dt: datetime, now_iso: str,
    is_historical: bool, cache_path: Path | None, snapshots: Mapping[str, Any] | SnapshotLookup | None,
) -> tuple[PullCallReceipt, Any, bool]:
    if idx >= max_calls:
        return _err_receipt(call, "call_limit_exceeded", f"exceeded max_calls={max_calls}", now_iso), None, False
    if not 1 <= call.hop <= max_hops:
        return _err_receipt(call, "hop_limit_exceeded", f"hop {call.hop} outside [1, {max_hops}]", now_iso), None, False
    spec = registry.get(call.tool)
    if spec is None or call.tool not in ALLOWLISTED_TOOLS:
        return _err_receipt(call, "tool_not_allowed", f"tool {call.tool!r} is not allowlisted", now_iso), None, False
    try:
        call_deadline = _remaining_deadline(explicit_deadline)
    except ModelDeadlineExceeded:
        return _err_receipt(call, "deadline_exceeded", "wall-clock deadline exhausted", now_iso), None, False
    try:
        resolved = resolve_prev_args(call.args, current_call_id=call.call_id, current_hop=call.hop, known_hops=known_hops, completed_outputs=outputs, cyclic_ids=cyclic_ids)
        cache_key = compute_cache_key(call.tool, resolved, session_str)
    except InvalidRefError as exc:
        return _err_receipt(call, "invalid_ref", str(exc), now_iso), None, False
    except (TypeError, ValueError) as exc:
        return _err_receipt(call, "invalid_payload", str(exc), now_iso), None, False

    ctx = PullExecutionContext(session_str, cutoff_utc, now_dt, is_historical, call_deadline)
    raw_payload, rec_iso, cache_hit, err = _fetch_or_load_payload(
        call, spec, resolved, cache_key, ctx=ctx, cutoff_iso=cutoff_iso, now_iso=now_iso,
        cache_path=cache_path, snapshots=snapshots,
    )
    if err is not None:
        return err, None, False
    filtered, n_future, n_undated = filter_causal_payload(raw_payload, tool=call.tool, as_of_cutoff_utc=cutoff_utc, as_of_session=session_str)
    try:
        bounded, truncated, raw_len, out_len = truncate_payload_to_bytes(filtered, max_bytes=max_output_bytes)
        payload_sha = _sha256_hex(_canonical_json_bytes(bounded))
    except (TypeError, ValueError) as exc:
        return _err_receipt(call, "invalid_payload", str(exc), rec_iso, resolved, cache_key), None, False
    receipt = PullCallReceipt(
        call.call_id, call.hop, call.tool, dict(call.args), resolved, cache_key, cache_hit,
        "ok", truncated, raw_len, out_len, payload_sha, n_future, n_undated, rec_iso, None,
    )
    return receipt, bounded, True


def _compute_bundle_sha256(session_str: str, cutoff_iso: str, receipts: Sequence[PullCallReceipt], outputs: Mapping[str, Any]) -> str:
    stable = [
        {
            "call_id": r.call_id, "hop": r.hop, "tool": r.tool, "resolved_args": r.resolved_args,
            "status": r.status, "truncated": r.truncated, "output_bytes": r.output_bytes,
            "payload_sha256": r.payload_sha256, "dropped_future_items": r.dropped_future_items,
            "dropped_undated_items": r.dropped_undated_items,
        }
        for r in receipts
    ]
    return _sha256_hex(_canonical_json_bytes({"as_of_session": session_str, "as_of_cutoff": cutoff_iso, "receipts": stable, "outputs": dict(outputs)}))


def run_pull_search(
    calls: Sequence[PullCallSpec], *, as_of_session: str | date,
    as_of_cutoff: datetime | str | None = None, now_utc: datetime | str | None = None,
    registry: Mapping[str, PullToolSpec] | None = None, handlers: Mapping[str, PullToolHandler] | None = None,
    snapshots: Mapping[str, Any] | SnapshotLookup | None = None, cache_dir: str | Path | None = None,
    max_hops: int = MAX_HOPS, max_calls: int = DEFAULT_MAX_CALLS, max_output_bytes: int = MAX_CALL_OUTPUT_BYTES,
    deadline_monotonic: float | None = None, timeout_seconds: float | None = None,
) -> PullSearchBundle:
    """Execute a bounded two-hop read-only pull-search plan with causal filtering."""
    _validate_bounds(max_hops, max_calls, max_output_bytes)
    session_cutoff = session_close_cutoff_utc(as_of_session)
    session_str = as_of_session.isoformat() if isinstance(as_of_session, date) else as_of_session.strip()
    cutoff_utc = session_cutoff if as_of_cutoff is None else normalize_utc(as_of_cutoff, name="as_of_cutoff")
    now_dt = datetime.now(timezone.utc) if now_utc is None else normalize_utc(now_utc, name="now_utc")
    is_historical = cutoff_utc < now_dt
    cutoff_iso, now_iso = format_utc_iso(cutoff_utc), format_utc_iso(now_dt)
    explicit_deadline = _resolve_deadline(deadline_monotonic, timeout_seconds)
    tool_registry = dict(registry) if registry is not None else build_default_tool_registry(handlers)
    cache_path = Path(cache_dir) if cache_dir is not None else None
    if cache_path is not None:
        _assert_no_symlink(cache_path)

    known_hops: dict[str, int] = {}
    for call in calls:
        if type(call.call_id) is not str or not _CALL_ID_RE.fullmatch(call.call_id):
            raise ValueError(f"invalid call_id: {call.call_id!r}")
        if call.call_id in known_hops:
            raise ValueError(f"duplicate call_id in pull plan: {call.call_id!r}")
        if type(call.hop) is not int or not isinstance(call.args, Mapping):
            raise ValueError(f"invalid pull call spec for {call.call_id!r}")
        known_hops[call.call_id] = call.hop
    cyclic_ids = _find_cyclic_call_ids(calls)

    receipts: list[PullCallReceipt] = []
    outputs: dict[str, Any] = {}
    hits = misses = future = undated = 0
    for idx, call in enumerate(calls):
        rec, bounded, ok = _execute_single_call(
            idx, call, max_calls=max_calls, max_hops=max_hops, max_output_bytes=max_output_bytes,
            registry=tool_registry, explicit_deadline=explicit_deadline, known_hops=known_hops,
            outputs=outputs, cyclic_ids=cyclic_ids, session_str=session_str, cutoff_utc=cutoff_utc,
            cutoff_iso=cutoff_iso, now_dt=now_dt, now_iso=now_iso, is_historical=is_historical,
            cache_path=cache_path, snapshots=snapshots,
        )
        receipts.append(rec)
        if ok:
            outputs[call.call_id] = bounded
            hits += int(rec.cache_hit)
            misses += int(not rec.cache_hit)
            future += rec.dropped_future_items
            undated += rec.dropped_undated_items

    receipt_tuple = tuple(receipts)
    return PullSearchBundle(
        as_of_session=session_str, as_of_cutoff=cutoff_iso, is_historical=is_historical,
        max_hops=max_hops, max_calls=max_calls, max_output_bytes=max_output_bytes,
        executed_calls=len(outputs), cache_hits=hits, cache_misses=misses,
        dropped_future_items=future, dropped_undated_items=undated,
        receipts=receipt_tuple, outputs=outputs,
        bundle_sha256=_compute_bundle_sha256(session_str, cutoff_iso, receipt_tuple, outputs),
    )


def _validate_unit_score(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
        raise ValueError(f"{name} must be a finite float in [0, 1] or None, got {value!r}")
    return float(value)


def build_pull_signal_metadata(
    bundle: PullSearchBundle, *, pull_llm_conviction: float | None = None,
    pull_score: float | None = None, pull_direction: str | None = None,
) -> dict[str, Any]:
    """Build metadata keys compatible with S1's ``iso_pull_formula`` projection seam."""
    conv = _validate_unit_score(pull_llm_conviction, "pull_llm_conviction")
    score = _validate_unit_score(pull_score, "pull_score")
    if pull_direction is not None and pull_direction not in _VALID_DIRECTIONS:
        raise ValueError(f"pull_direction must be one of {sorted(_VALID_DIRECTIONS)} or None, got {pull_direction!r}")
    return {
        "pull_llm_conviction": conv,
        "pull_score": score,
        "pull_direction": pull_direction,
        "pull_evidence": {
            "as_of_session": bundle.as_of_session,
            "as_of_cutoff": bundle.as_of_cutoff,
            "bundle_sha256": bundle.bundle_sha256,
            "executed_calls": bundle.executed_calls,
            "cache_hits": bundle.cache_hits,
            "dropped_future_items": bundle.dropped_future_items,
            "dropped_undated_items": bundle.dropped_undated_items,
            "items": [
                {"call_id": r.call_id, "hop": r.hop, "tool": r.tool, "status": r.status, "truncated": r.truncated, "output": bundle.outputs.get(r.call_id)}
                for r in bundle.receipts if r.status == "ok"
            ],
        },
    }


__all__ = [
    "ALLOWLISTED_TOOLS", "DEFAULT_MAX_CALLS", "DEFAULT_SEC_RATE_LIMITS", "EASTERN_TZ",
    "InvalidRefError", "MAX_CALLS_HARD_CAP", "MAX_CALL_OUTPUT_BYTES", "MAX_HOPS",
    "MIN_CALLS", "PullCallReceipt", "PullCallSpec", "PullExecutionContext",
    "PullSearchBundle", "PullToolSpec", "SEC_SUBMISSIONS_URL_TEMPLATE", "SEC_USER_AGENT_ENV",
    "TOOL_POINT_IN_TIME", "build_default_tool_registry", "build_pull_signal_metadata",
    "compute_cache_key", "fetch_sec_submissions", "filter_causal_payload", "format_utc_iso",
    "normalize_sec_submissions", "normalize_utc", "resolve_prev_args", "run_pull_search",
    "session_close_cutoff_utc", "truncate_payload_to_bytes",
]
