"""Bounded two-hop Tier B pull search with strict causal anti-lookahead guards.

Tools without a built-in live fetcher (``get_company_profile``, ``get_prediction_market``,
``get_short_interest``, ``get_company_news``) are tagged ``snapshot_only=True`` and
require caller snapshots or explicit handler overrides; ``get_company_profile`` and
``get_prediction_market`` are non-point-in-time (``point_in_time=False`` / ``non_pit=True``).
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterator, Mapping, Sequence
from zoneinfo import ZoneInfo

from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.execution.ids import canonical_json_value, sha256_canonical
from tradingagents.strategies.experiments._common import (
    AuditCorpus, _is_xnys, compute_total_return, fetch_strict_json, format_utc_iso,
    load_readonly_corpus, parse_utc_timestamp, require_finite_float, xnys_sessions_between,
)
from tradingagents.strategies.http_client import strip_url_query
from tradingagents.strategies.orchestration._io import atomic_write_text, load_json_strict
from tradingagents.strategies.orchestration.trading_calendar import (
    XNYSCalendar, exchange_date, latest_completed_session, session_close,
)
from tradingagents.strategies.runtime_deadline import ModelDeadlineExceeded, current_model_deadline, model_timeout
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.state.ledger.book import _unpack_signal_context

MAX_HOPS, MIN_CALLS, DEFAULT_MAX_CALLS, MAX_CALLS_HARD_CAP = 2, 3, 6, 6
MAX_CALL_OUTPUT_BYTES, DEFAULT_SEC_MAX_BYTES = 8 * 1024, 4 * 1024 * 1024
_MAX_CACHE_ENTRY_BYTES = DEFAULT_SEC_MAX_BYTES + 64 * 1024
_MAX_CAUSAL_DEPTH = 32
_MAX_ARG_DEPTH = 64
SEC_USER_AGENT_ENV = "EVENTEDGE_SEC_USER_AGENT"
SEC_SUBMISSIONS_URL_TEMPLATE = "https://data.sec.gov/submissions/CIK{cik}.json"
EASTERN_TZ = ZoneInfo("America/New_York")
TOOL_POINT_IN_TIME: dict[str, bool] = {
    "get_company_profile": False, "get_short_interest": True, "get_trailing_returns": True,
    "get_company_news": True, "get_sec_submissions": True, "get_prediction_market": False,
    "get_prior_journal": True,
}
SNAPSHOT_ONLY_TOOLS: frozenset[str] = frozenset({
    "get_company_profile", "get_prediction_market", "get_short_interest", "get_company_news",
})
ALLOWLISTED_TOOLS: frozenset[str] = frozenset(TOOL_POINT_IN_TIME)

_DATE_ONLY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_ASCII_DIGITS_RE = re.compile(r"^[0-9]{1,10}$")
_INDEX_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_CALL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_ZERO_OFFSET_RE = re.compile(r"(?:[Zz]|[+-]00(?::?00)?)$")
_DATETIME_KEYS = ("available_at", "observed_at", "published_at", "timestamp", "recorded_at", "captured_at")
_ENV_TS_KEYS = ("recorded_at", "observed_at", "available_at", "captured_at", "published_at", "timestamp")
_DATE_FALLBACK_KEYS = ("date", "session", "settlement_date")
_ALL_TS_KEYS = _DATETIME_KEYS + _DATE_FALLBACK_KEYS
_SEC_TS_KEYS = ("acceptanceDateTime", "acceptance_datetime")
_ENVELOPE_LIST_KEYS = ("items", "filings", "articles", "news", "markets", "returns", "entries", "records")
_SEC_FILING_COLS = ("accessionNumber", "form", "filingDate", "acceptanceDateTime", "primaryDocument", "primaryDocDescription")
_SEC_LIVE_META_KEYS = ("name", "tickers", "sic", "sicDescription")
_SEC_SAFE_META_KEYS = frozenset({"cik", "has_archived_filings", "archived_file_count"})
_SEC_STR_META_KEYS = frozenset({"cik", "name", "sic", "sicDescription"})
_VALID_DIRECTIONS = frozenset({"long", "short", "neutral"})
_THESIS_KEYS = ("thesis", "rationale", "reasoning", "summary", "evidence_claim", "headline")


class InvalidRefError(ValueError):
    """Raised when a ``prev:<call_id>.<path>`` reference violates safety rules."""


@dataclass(frozen=True)
class PullExecutionContext:
    as_of_session: str; as_of_cutoff_utc: datetime; now_utc: datetime
    is_historical: bool; deadline_monotonic: float | None = None


PullToolHandler = Callable[[dict[str, Any], PullExecutionContext], Any]
SnapshotLookup = Callable[[str, dict[str, Any], str], Mapping[str, Any] | None]


@dataclass(frozen=True)
class PullToolSpec:
    name: str; handler: PullToolHandler | None; point_in_time: bool
    is_snapshot_backed: bool = False; snapshot_only: bool = False

    @property
    def non_pit(self) -> bool:
        return not self.point_in_time


@dataclass(frozen=True)
class PullCallSpec:
    call_id: str; tool: str; args: dict[str, Any] = field(default_factory=dict); hop: int = 1


@dataclass(frozen=True)
class PullCallReceipt:
    """Immutable audit receipt for one pull-search tool call."""

    call_id: str; hop: int; tool: str; args: dict[str, Any]
    resolved_args: dict[str, Any] | None; cache_key: str | None; cache_hit: bool
    status: str; truncated: bool; raw_bytes: int; output_bytes: int
    payload_sha256: str | None; dropped_future_items: int; dropped_undated_items: int
    recorded_at: str; error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PullSearchBundle:
    """Deterministic result bundle across all calls in a pull-search execution."""

    as_of_session: str; as_of_cutoff: str; is_historical: bool
    max_hops: int; max_calls: int; max_output_bytes: int
    executed_calls: int; cache_hits: int; cache_misses: int
    dropped_future_items: int; dropped_undated_items: int
    receipts: tuple[PullCallReceipt, ...]; outputs: dict[str, Any]; bundle_sha256: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["receipts"] = list(data["receipts"])
        return data


def _utf8_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            canonical_json_value(value),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except RecursionError as exc:
        raise ValueError("payload exceeds maximum nesting depth") from exc


def normalize_utc(value: datetime | str, *, name: str = "timestamp") -> datetime:
    """Parse/validate a timezone-aware datetime or ISO-8601 string into UTC."""
    return parse_utc_timestamp(value, field_name=name)


def _safe_utc(value: Any, name: str) -> datetime | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return parse_utc_timestamp(value, field_name=name)
    except ValueError:
        return None


def _parse_session_date(session: str | date) -> date:
    if isinstance(session, datetime):
        raise ValueError("as_of_session must be a YYYY-MM-DD date string or date, not datetime")
    if isinstance(session, date):
        return session
    if type(session) is str and _DATE_ONLY_RE.fullmatch(session.strip()):
        return date.fromisoformat(session.strip())
    raise ValueError(f"as_of_session must be YYYY-MM-DD, got {session!r}")


def session_close_cutoff_utc(session: str | date) -> datetime:
    """Return the official XNYS closing instant (including half-days) in UTC."""
    return session_close(_parse_session_date(session)).astimezone(timezone.utc)


def compute_cache_key(
    tool: str,
    args: Mapping[str, Any],
    as_of_session: str | date,
    as_of_cutoff: datetime | str | None = None,
) -> str:
    """Compute deterministic ``sha256(tool, canonical_args, as_of_session, as_of_cutoff)``."""
    sd = _parse_session_date(as_of_session)
    cutoff_dt = session_close_cutoff_utc(sd) if as_of_cutoff is None else parse_utc_timestamp(as_of_cutoff, field_name="as_of_cutoff")
    try:
        return sha256_canonical({
            "tool": tool,
            "args": dict(args),
            "as_of_session": sd.isoformat(),
            "as_of_cutoff": format_utc_iso(cutoff_dt),
        })[1]
    except RecursionError as exc:
        raise ValueError("cache key args exceed maximum nesting depth") from exc


def _normalize_cik(raw_cik: Any) -> str:
    if isinstance(raw_cik, bool) or not isinstance(raw_cik, (int, str)):
        raise ValueError(f"cik must be 1-10 ASCII decimal digits, got {raw_cik!r}")
    if isinstance(raw_cik, int):
        if raw_cik < 0 or raw_cik > 9_999_999_999:
            disp = f"<int:{raw_cik.bit_length()}b>" if raw_cik.bit_length() > 64 else repr(raw_cik)
            raise ValueError(f"cik must be 1-10 ASCII decimal digits, got {disp}")
        return f"{raw_cik:010d}"
    digits = raw_cik.strip()
    digits = digits[3:].strip() if digits.upper().startswith("CIK") else digits
    if not _ASCII_DIGITS_RE.fullmatch(digits):
        raise ValueError(f"cik must be 1-10 ASCII decimal digits, got {raw_cik!r}")
    return f"{int(digits):010d}"


def normalize_sec_submissions(raw: Mapping[str, Any], *, is_historical: bool = False) -> dict[str, Any]:
    """Flatten ``data.sec.gov/submissions`` JSON; omit live issuer metadata when historical."""
    filings = raw.get("filings")
    if isinstance(filings, Mapping) and isinstance(filings.get("recent"), Mapping):
        recent, files = filings["recent"], filings.get("files")
        count = max((len(recent[c]) for c in _SEC_FILING_COLS if isinstance(recent.get(c), list)), default=0)
        archived = len(files) if isinstance(files, list) else 0
        out: dict[str, Any] = {
            "items": [{c: recent[c][i] for c in _SEC_FILING_COLS if isinstance(recent.get(c), list) and i < len(recent[c])} for i in range(count)],
            "has_archived_filings": archived > 0, "archived_file_count": archived,
        }
        if raw.get("cik") is not None:
            out["cik"] = raw["cik"]
        if not is_historical:
            out.update({k: raw[k] for k in ("name", "sic", "sicDescription") if raw.get(k) is not None})
            if isinstance(raw.get("tickers"), list):
                out["tickers"] = list(raw["tickers"][:8])
        return out
    return {k: v for k, v in raw.items() if not (is_historical and k in _SEC_LIVE_META_KEYS)}


def fetch_sec_submissions(
    cik: str | int, *, user_agent: str | None = None, timeout: float = 15.0,
    max_bytes: int = DEFAULT_SEC_MAX_BYTES, deadline: float | None = None,
    client: Any = None, transport: Any = None,
) -> dict[str, Any]:
    """Fetch bounded SEC EDGAR submissions JSON via rate-limited ``provider_request``."""
    ua = (user_agent if user_agent is not None else os.environ.get(SEC_USER_AGENT_ENV, "")).strip()
    if not ua:
        raise SourceFetchError(f"{SEC_USER_AGENT_ENV} is required for SEC EDGAR requests", reason_code="provider_error")
    eff_timeout = require_finite_float(timeout, "timeout")
    assert eff_timeout is not None
    if eff_timeout <= 0.0:
        raise ValueError(f"timeout must be positive, got {timeout!r}")
    url = SEC_SUBMISSIONS_URL_TEMPLATE.format(cik=_normalize_cik(cik))
    if deadline is not None:
        dl = require_finite_float(deadline, "deadline")
        assert dl is not None
        if (rem := dl - time.monotonic()) <= 0.0:
            raise SourceFetchError("SEC submissions acquisition deadline exhausted", reason_code="timeout")
        eff_timeout = min(eff_timeout, rem)
    if current_model_deadline() is not None:
        eff_timeout = min(eff_timeout, model_timeout(eff_timeout))
    payload = fetch_strict_json(
        "sec_edgar", url, headers={"User-Agent": ua, "Accept": "application/json"},
        timeout=eff_timeout, max_bytes=max_bytes, transport=transport, operation="submissions", client=client,
    )
    if not isinstance(payload, dict):
        raise SourceFetchError("SEC submissions response must be a JSON object", reason_code="invalid_response")
    return normalize_sec_submissions(payload)


def _require_ticker(args: Mapping[str, Any], tool: str) -> str:
    raw = args.get("ticker")
    if not isinstance(raw, str):
        disp = f"<int:{raw.bit_length()}b>" if isinstance(raw, int) and not isinstance(raw, bool) and raw.bit_length() > 64 else repr(raw)
        raise ValueError(f"ticker must be a non-empty string for {tool}, got {disp}")
    tkr = raw.strip().upper()
    if not tkr:
        raise ValueError(f"ticker is required for {tool}")
    return tkr


def _build_local_db_handlers(db_file: Path, *, corpus: AuditCorpus | None = None) -> dict[str, PullToolHandler]:
    cal = XNYSCalendar()
    corpus_box: list[AuditCorpus] = [corpus] if corpus is not None else []

    def _opt_num(val: Any) -> float | None:
        try:
            return require_finite_float(val, "v", allow_none=True)
        except ValueError:
            return None

    def _prior_journal(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        ticker, lim = _require_ticker(args, "get_prior_journal"), args.get("limit", 10)
        if type(lim) is not int or not 1 <= lim <= 25:
            raise ValueError(f"limit must be an int in [1, 25], got {lim!r}")
        open_path = db_file.resolve() if db_file.exists() else db_file
        with GenerationDB.open_readonly(open_path, immutable=True) as db, db.connect(readonly=True) as conn:
            rows = conn.execute(
                "SELECT s.signal_id, s.strategy, s.direction, s.observed_at, s.reference_session, "
                "s.decision_at, c.payload_json AS context_json FROM signals s "
                "LEFT JOIN signal_candidate_contexts c ON c.signal_id = s.signal_id "
                "WHERE UPPER(s.ticker) = ? AND s.reference_session < ? "
                "ORDER BY s.reference_session DESC, s.signal_id DESC LIMIT ?",
                (ticker, ctx.as_of_session, lim * 4),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            obs_ts = _safe_utc(r["observed_at"], "observed_at")
            dec_raw = r["decision_at"]
            dec_ts = _safe_utc(dec_raw, "decision_at") if dec_raw and str(dec_raw).strip() else obs_ts
            if obs_ts is None or dec_ts is None or obs_ts > ctx.as_of_cutoff_utc or dec_ts > ctx.as_of_cutoff_utc:
                continue
            c_raw, j_raw = _unpack_signal_context(r["context_json"])
            cd, jd = (c_raw if isinstance(c_raw, dict) else {}), (j_raw if isinstance(j_raw, dict) else {})
            sb = cd["signal"] if isinstance(cd.get("signal"), dict) else cd
            meta = sb.get("metadata") if isinstance(sb.get("metadata"), Mapping) else {}
            la = meta.get("llm_analysis") if isinstance(meta.get("llm_analysis"), Mapping) else {}
            sv = _opt_num(sb.get("score"))
            score = 0.0 if (sv := sv if sv is not None else _opt_num(jd.get("score"))) is None else sv
            conv = _opt_num(sb.get("llm_conviction"))
            if conv is None:
                conv = _opt_num(la.get("conviction") if la.get("conviction") is not None else la.get("score"))
            entry: dict[str, Any] = {
                "signal_id": str(r["signal_id"]), "session": str(r["reference_session"]),
                "strategy": str(r["strategy"]), "ticker": ticker, "direction": str(r["direction"]).strip().lower(),
                "score": score, "llm_conviction": conv, "available_at": format_utc_iso(max(obs_ts, dec_ts)),
            }
            for raw_cik in (sb.get("cik"), meta.get("cik"), meta.get("issuer_cik")):
                if raw_cik is not None:
                    try:
                        entry["cik"] = _normalize_cik(raw_cik); break
                    except ValueError:
                        pass
            if (thesis := next((t.strip()[:200] for src in (la, meta) for k in _THESIS_KEYS if isinstance((t := src.get(k)), str) and t.strip()), None)):
                entry["summary"] = thesis
            items.append(entry)
            if len(items) >= lim:
                break
        return {"ticker": ticker, "recorded_at": format_utc_iso(ctx.as_of_cutoff_utc), "items": items}

    def _trailing_returns(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
        ticker, raw_win = _require_ticker(args, "get_trailing_returns"), args.get("windows", (5, 20, 60))
        if not isinstance(raw_win, (list, tuple)) or not 1 <= len(raw_win) <= 6 or any(type(w) is not int or not 1 <= w <= 252 for w in raw_win):
            raise ValueError(f"windows must be 1-6 ints in [1, 252], got {raw_win!r}")
        if not corpus_box:
            corpus_box.append(load_readonly_corpus([db_file], calendar=cal))
        corpus: AuditCorpus = corpus_box[0]
        sd = _parse_session_date(ctx.as_of_session)
        if ctx.as_of_cutoff_utc >= session_close_cutoff_utc(sd):
            max_s = ctx.as_of_session
        else:
            try:
                max_s = min(sd, latest_completed_session(ctx.as_of_cutoff_utc)).isoformat()
            except (ValueError, KeyError, IndexError):
                return {"ticker": ticker, "recorded_at": format_utc_iso(ctx.as_of_cutoff_utc), "items": []}
        tkr_s = sorted(s for s in corpus.closes.get(ticker, {}) if _DATE_ONLY_RE.fullmatch(s) and s <= max_s and _is_xnys(cal, s))
        if not tkr_s:
            return {"ticker": ticker, "recorded_at": format_utc_iso(ctx.as_of_cutoff_utc), "items": []}
        end_s, avail_iso = tkr_s[-1], format_utc_iso(session_close_cutoff_utc(tkr_s[-1]))
        full_cal = xnys_sessions_between(tkr_s[0], end_s, calendar=cal)
        items = []
        for w in raw_win:
            if len(full_cal) - 1 < w:
                continue
            start_s = full_cal[len(full_cal) - 1 - w]
            ret, reason = compute_total_return(corpus, ticker, start_s, end_s)
            items.append({"window_sessions": w, "start_session": start_s, "end_session": end_s, "total_return": round(ret, 6) if ret is not None else None, "skip_reason": reason, "available_at": avail_iso})
        return {"ticker": ticker, "recorded_at": format_utc_iso(ctx.as_of_cutoff_utc), "items": items}

    return {"get_prior_journal": _prior_journal, "get_trailing_returns": _trailing_returns}


def _make_registry(wired: Mapping[str, PullToolHandler | None], overridden: set[str], snap_set: set[str]) -> dict[str, PullToolSpec]:
    if set(overridden) - ALLOWLISTED_TOOLS:
        raise ValueError(f"un-allowlisted pull tool(s): {sorted(set(overridden) - ALLOWLISTED_TOOLS)}")
    if snap_set - ALLOWLISTED_TOOLS:
        raise ValueError(f"un-allowlisted snapshot-backed tool(s): {sorted(snap_set - ALLOWLISTED_TOOLS)}")
    return {
        name: PullToolSpec(name, wired.get(name), pit, name in snap_set, name in SNAPSHOT_ONLY_TOOLS and (not pit or name not in overridden))
        for name, pit in TOOL_POINT_IN_TIME.items()
    }


def _sec_default(args: dict[str, Any], ctx: PullExecutionContext) -> dict[str, Any]:
    return fetch_sec_submissions(args.get("cik", ""), deadline=ctx.deadline_monotonic)


def build_default_tool_registry(
    handlers: Mapping[str, PullToolHandler] | None = None, *, snapshot_backed_tools: Sequence[str] = (),
) -> dict[str, PullToolSpec]:
    """Build the allowlisted read-only tool registry with optional handler overrides."""
    overrides = dict(handlers or {})
    wired: dict[str, PullToolHandler | None] = {"get_sec_submissions": _sec_default, **overrides}
    return _make_registry(wired, set(overrides), set(snapshot_backed_tools))


def build_local_db_tool_registry(
    db_path: Path | str | None = None, *, include_sec: bool = True,
    extra_handlers: Mapping[str, PullToolHandler] | None = None,
    corpus: AuditCorpus | None = None,
) -> dict[str, PullToolSpec]:
    """Build allowlisted registry wired to read-only local SQLite DB handlers."""
    extras = dict(extra_handlers or {})
    wired: dict[str, PullToolHandler | None] = _build_local_db_handlers(Path(db_path), corpus=corpus) if db_path is not None else {}
    if include_sec:
        wired["get_sec_submissions"] = _sec_default
    wired.update(extras)
    return _make_registry(wired, set(extras), set())


def _parse_sec_acceptance_utc(raw: Any) -> datetime | None:
    ts_utc = _safe_utc(raw, "acceptanceDateTime")
    if ts_utc is None or not (isinstance(raw, str) and _ZERO_OFFSET_RE.search(raw.strip())):
        return ts_utc
    naive = ts_utc.replace(tzinfo=None)
    try:
        return max(
            ts_utc,
            naive.replace(tzinfo=EASTERN_TZ, fold=0).astimezone(timezone.utc),
            naive.replace(tzinfo=EASTERN_TZ, fold=1).astimezone(timezone.utc),
        )
    except OverflowError:
        return None


def _check_sec_timestamps(item: Mapping[str, Any], *, cutoff: datetime) -> tuple[bool, str]:
    seen = undated = False
    for key in _SEC_TS_KEYS:
        if item.get(key) is None:
            continue
        seen = True
        ts = _parse_sec_acceptance_utc(item[key])
        if ts is None:
            undated = True
        elif ts > cutoff:
            return True, "future"
    return seen, ("undated" if undated else "keep")


def _check_date_fallback_keys(item: Mapping[str, Any], *, cutoff: datetime, cutoff_ex_date: date) -> tuple[bool, str]:
    seen_date = date_undated = False
    for key in _DATE_FALLBACK_KEYS:
        val = item.get(key)
        if val is None:
            continue
        seen_date = True
        if isinstance(val, date) and not isinstance(val, datetime):
            if val >= cutoff_ex_date:
                return True, "future"
            continue
        if isinstance(val, str) and _DATE_ONLY_RE.fullmatch(val.strip()):
            try:
                if date.fromisoformat(val.strip()) >= cutoff_ex_date:
                    return True, "future"
            except ValueError:
                date_undated = True
            continue
        ts = _safe_utc(val, key)
        if ts is None:
            date_undated = True
        elif ts > cutoff:
            return True, "future"
    return seen_date, ("undated" if date_undated else "keep")


def _check_envelope_timestamps(mapping: Mapping[str, Any], *, cutoff: datetime) -> tuple[bool, str]:
    has_ts = saw_undated = False
    for ek in _ENV_TS_KEYS:
        if mapping.get(ek) is not None:
            has_ts = True
            ets = _safe_utc(mapping[ek], ek)
            if ets is None:
                saw_undated = True
            elif ets > cutoff:
                return True, "future"
    return has_ts, ("undated" if saw_undated else "keep")


def _item_causality(item: Mapping[str, Any], *, tool: str, cutoff: datetime, cutoff_ex_date: date) -> str:
    if tool == "get_sec_submissions":
        seen_sec, sec_v = _check_sec_timestamps(item, cutoff=cutoff)
        has_dt, dt_v = _check_envelope_timestamps(item, cutoff=cutoff)
        has_date, date_v = _check_date_fallback_keys(item, cutoff=cutoff, cutoff_ex_date=cutoff_ex_date)
        if sec_v == "future" or (has_dt and dt_v == "future") or (has_date and date_v == "future"):
            return "future"
        if not seen_sec or sec_v == "undated" or (has_dt and dt_v == "undated") or (has_date and date_v == "undated"):
            return "undated"
        return "keep"
    seen_dt, dt_v = _check_envelope_timestamps(item, cutoff=cutoff)
    if seen_dt:
        return dt_v
    seen_date, date_v = _check_date_fallback_keys(item, cutoff=cutoff, cutoff_ex_date=cutoff_ex_date)
    return date_v if seen_date else "undated"


def _has_explicit_ts_key(item: Mapping[str, Any], *, tool: str) -> bool:
    if tool == "get_sec_submissions" and any(item.get(k) is not None for k in _SEC_TS_KEYS):
        return True
    return any(item.get(k) is not None for k in _ALL_TS_KEYS)


def filter_causal_payload(
    payload: Any, *, tool: str, as_of_cutoff_utc: datetime, as_of_session: str,
    is_historical: bool | None = None, now_utc: datetime | str | None = None,
) -> tuple[Any, int, int]:
    """Filter future and undated items fail-closed; return ``(filtered, future, undated)``."""
    cutoff = parse_utc_timestamp(as_of_cutoff_utc, field_name="as_of_cutoff_utc")
    if is_historical is None:
        ref = datetime.now(timezone.utc) if now_utc is None else parse_utc_timestamp(now_utc, field_name="now_utc")
        is_historical = cutoff < ref
    if tool == "get_sec_submissions":
        cutoff = min(cutoff, session_close_cutoff_utc(as_of_session))
        if isinstance(payload, Mapping):
            payload = normalize_sec_submissions(payload, is_historical=is_historical)
    cutoff_ex_date = exchange_date(cutoff)

    def _filter_children(mapping: Mapping[str, Any], depth: int) -> tuple[dict[str, Any], int, int]:
        out: dict[str, Any] = {}
        fut = und = 0
        for key, val in mapping.items():
            if isinstance(val, (list, tuple)):
                if depth >= _MAX_CAUSAL_DEPTH:
                    und += max(1, len(val))
                    continue
                kept, f, u = _filter_seq(val, depth + 1)
                out[key] = kept; fut += f; und += u
            elif isinstance(val, Mapping):
                if depth >= _MAX_CAUSAL_DEPTH:
                    und += 1
                    continue
                kept_m, f, u = _filter_nested_mapping(val, depth + 1)
                fut += f; und += u
                if kept_m is not None:
                    out[key] = kept_m
            else:
                out[key] = val
        return out, fut, und

    def _filter_nested_mapping(mapping: Mapping[str, Any], depth: int) -> tuple[dict[str, Any] | None, int, int]:
        sub_raw = sum(len(v) for v in mapping.values() if isinstance(v, (list, tuple)))
        has_ets, ets_verdict = _check_envelope_timestamps(mapping, cutoff=cutoff)
        verdict = _item_causality(mapping, tool=tool, cutoff=cutoff, cutoff_ex_date=cutoff_ex_date) if _has_explicit_ts_key(mapping, tool=tool) else "keep"
        if (has_ets and ets_verdict == "future") or verdict == "future":
            return None, max(1, sub_raw), 0
        if (has_ets and ets_verdict == "undated") or verdict != "keep":
            return None, 0, max(1, sub_raw)
        return _filter_children(mapping, depth)

    def _filter_seq(seq: Sequence[Any], depth: int) -> tuple[list[Any], int, int]:
        kept, fut, und = [], 0, 0
        for elem in seq:
            if isinstance(elem, Mapping):
                if depth >= _MAX_CAUSAL_DEPTH:
                    und += 1
                    continue
                has_ets, ets_v = _check_envelope_timestamps(elem, cutoff=cutoff)
                v = _item_causality(elem, tool=tool, cutoff=cutoff, cutoff_ex_date=cutoff_ex_date)
                if (has_ets and ets_v == "future") or v == "future":
                    fut += 1
                elif (has_ets and ets_v == "undated") or v != "keep":
                    und += 1
                else:
                    cleaned, f, u = _filter_children(elem, depth)
                    kept.append(cleaned); fut += f; und += u
            elif isinstance(elem, (list, tuple)) and depth < _MAX_CAUSAL_DEPTH:
                sub_kept, f, u = _filter_seq(elem, depth + 1)
                fut += f; und += u
                if sub_kept:
                    kept.append(sub_kept)
                elif f == 0 and u == 0:
                    und += 1
            else:
                und += 1
        return kept, fut, und

    if isinstance(payload, (list, tuple)):
        return _filter_seq(payload, 0)
    if not isinstance(payload, Mapping):
        return None, 0, 1
    list_keys = [k for k in _ENVELOPE_LIST_KEYS if isinstance(payload.get(k), (list, tuple))]
    total_raw = sum(len(v) for v in payload.values() if isinstance(v, (list, tuple)))
    has_env_ts, env_verdict = _check_envelope_timestamps(payload, cutoff=cutoff)
    if has_env_ts:
        verdict = _item_causality(payload, tool=tool, cutoff=cutoff, cutoff_ex_date=cutoff_ex_date)
        if env_verdict == "future" or verdict == "future":
            return {}, max(1, total_raw), 0
        if env_verdict == "undated" or verdict != "keep":
            return {}, 0, max(1, total_raw)
        return _filter_children(payload, 0)
    if list_keys:
        if tool == "get_sec_submissions":
            seen_sec, sec_v = _check_sec_timestamps(payload, cutoff=cutoff)
            if seen_sec and sec_v != "keep":
                return {}, (max(1, total_raw) if sec_v == "future" else 0), (max(1, total_raw) if sec_v == "undated" else 0)
        allowed = (
            _SEC_SAFE_META_KEYS | (frozenset() if is_historical else frozenset(_SEC_LIVE_META_KEYS))
            if tool == "get_sec_submissions" else frozenset()
        )
        def _mapping_has_future_ts(m: Mapping[str, Any]) -> bool:
            return "future" in (
                _check_envelope_timestamps(m, cutoff=cutoff)[1],
                _check_sec_timestamps(m, cutoff=cutoff)[1],
                _check_date_fallback_keys(m, cutoff=cutoff, cutoff_ex_date=cutoff_ex_date)[1],
            )

        out: dict[str, Any] = {}
        total_fut = 0
        total_und = 0
        for k, val in payload.items():
            if k in list_keys:
                continue
            if k not in allowed:
                total_und += 1
                continue
            if k in _SEC_STR_META_KEYS and type(val) is str:
                out[k] = val
            elif k == "has_archived_filings" and type(val) is bool:
                out[k] = val
            elif k == "archived_file_count" and type(val) is int:
                out[k] = val
            elif k == "tickers" and isinstance(val, list) and all(type(t) is str for t in val):
                out[k] = list(val)
            elif isinstance(val, Mapping) and _mapping_has_future_ts(val):
                total_fut += 1
            elif isinstance(val, (list, tuple)) and any(isinstance(el, Mapping) and _mapping_has_future_ts(el) for el in val):
                total_fut += 1
            else:
                total_und += 1
        for key in list_keys:
            kept, fut, und = _filter_seq(payload[key], 1)
            out[key] = kept; total_fut += fut; total_und += und
        return out, total_fut, total_und
    v = _item_causality(payload, tool=tool, cutoff=cutoff, cutoff_ex_date=cutoff_ex_date)
    if v == "keep":
        return _filter_children(payload, 0)
    return ({}, 1, 0) if v == "future" else ({}, 0, 1)


def truncate_payload_to_bytes(payload: Any, *, max_bytes: int = MAX_CALL_OUTPUT_BYTES) -> tuple[Any, bool, int, int]:
    """Deterministically bound canonical UTF-8 JSON payload to ``<= max_bytes`` bytes."""
    raw = _utf8_bytes(payload)
    if (raw_len := len(raw)) <= max_bytes:
        return payload, False, raw_len, raw_len

    def _bsearch(hi: int, build: Callable[[int], Any]) -> Any | None:
        lo, best = 0, None
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = build(mid)
            if len(_utf8_bytes(cand)) <= max_bytes:
                best, lo = cand, mid + 1
            else:
                hi = mid - 1
        return best

    fitted: Any | None = None
    if isinstance(payload, list):
        fitted = _bsearch(len(payload), lambda k: list(payload[:k]))
    elif isinstance(payload, Mapping) and (lk := next((k for k in _ENVELOPE_LIST_KEYS if isinstance(payload.get(k), list)), None)):
        fitted = _bsearch(len(payload[lk]), lambda k: {**payload, lk: list(payload[lk][:k]), "truncated": True})
    if fitted is None:
        fitted = _bsearch(min(raw_len, max_bytes), lambda n: {"truncated": True, "preview": raw[:n].decode("utf-8", errors="ignore")})
    if fitted is None:
        fitted = {"truncated": True} if len(_utf8_bytes({"truncated": True})) <= max_bytes else {}
    return fitted, True, raw_len, len(_utf8_bytes(fitted))


def _parse_prev_ref(expr: str) -> tuple[str, tuple[str, ...]]:
    parts = expr[5:].split(".") if expr[5:] else []
    if not parts or any(not seg for seg in parts):
        raise InvalidRefError(f"malformed reference: {expr!r}")
    if any(seg.startswith("_") for seg in parts):
        raise InvalidRefError(f"private/dunder segment forbidden: {expr!r}")
    return parts[0], tuple(parts[1:])


def _find_cyclic_call_ids(calls: Sequence[PullCallSpec]) -> set[str]:
    def _refs(root: Any) -> list[str]:
        found: list[str] = []
        stack: list[Any] = [root]
        seen: set[int] = set()
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                if v.startswith("prev:"):
                    found.append(v)
            elif isinstance(v, Mapping):
                if (vid := id(v)) not in seen:
                    seen.add(vid)
                    stack.extend(v.values())
            elif isinstance(v, (list, tuple)):
                if (vid := id(v)) not in seen:
                    seen.add(vid)
                    stack.extend(v)
        return found

    edges: dict[str, set[str]] = {c.call_id: set() for c in calls}
    for c in calls:
        for expr in _refs(c.args):
            try:
                tgt, _ = _parse_prev_ref(expr)
                if tgt in edges:
                    edges[c.call_id].add(tgt)
            except InvalidRefError:
                pass
    cyclic: set[str] = set()
    next_index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    scc_stack: list[str] = []
    for start in edges:
        if start in indices:
            continue
        indices[start] = lowlink[start] = next_index
        next_index += 1
        scc_stack.append(start)
        on_stack.add(start)
        frames: list[tuple[str, Iterator[str]]] = [(start, iter(sorted(edges[start])))]
        while frames:
            node, it = frames[-1]
            nxt = next(it, None)
            if nxt is None:
                frames.pop()
                if lowlink[node] == indices[node]:
                    scc: list[str] = []
                    while True:
                        member = scc_stack.pop()
                        on_stack.remove(member)
                        scc.append(member)
                        if member == node:
                            break
                    if len(scc) > 1 or node in edges[node]:
                        cyclic.update(scc)
                if frames:
                    parent = frames[-1][0]
                    if lowlink[node] < lowlink[parent]:
                        lowlink[parent] = lowlink[node]
                continue
            if nxt not in indices:
                indices[nxt] = lowlink[nxt] = next_index
                next_index += 1
                scc_stack.append(nxt)
                on_stack.add(nxt)
                frames.append((nxt, iter(sorted(edges[nxt]))))
            elif nxt in on_stack and indices[nxt] < lowlink[node]:
                lowlink[node] = indices[nxt]
    return cyclic


def resolve_prev_args(
    args: Mapping[str, Any], *, current_call_id: str, current_hop: int,
    known_hops: Mapping[str, int], completed_outputs: Mapping[str, Any], cyclic_ids: set[str],
) -> dict[str, Any]:
    """Resolve ``prev:<call_id>.<path>`` single-pass with strict prior-hop check."""
    if current_call_id in cyclic_ids:
        raise InvalidRefError(f"cyclic reference involving {current_call_id!r}")

    def _one(expr: str) -> Any:
        tgt, segs = _parse_prev_ref(expr)
        if tgt == current_call_id:
            raise InvalidRefError(f"self reference forbidden: {expr!r}")
        if tgt not in known_hops:
            raise InvalidRefError(f"unknown call_id {tgt!r}")
        if known_hops[tgt] >= current_hop or tgt not in completed_outputs:
            raise InvalidRefError(f"forward, same-hop, or unavailable reference {tgt!r}")
        node = completed_outputs[tgt]
        for seg in segs:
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
        return copy.deepcopy(node)

    def _walk(v: Any, depth: int) -> Any:
        if depth > _MAX_ARG_DEPTH:
            raise ValueError("pull call args exceed maximum nesting depth")
        if isinstance(v, str) and v.startswith("prev:"):
            return _one(v)
        if isinstance(v, Mapping):
            return {str(k): _walk(x, depth + 1) for k, x in v.items()}
        return [_walk(x, depth + 1) for x in v] if isinstance(v, (list, tuple)) else copy.deepcopy(v)

    try:
        return {str(k): _walk(v, 1) for k, v in args.items()}
    except RecursionError as exc:
        raise ValueError("pull call args exceed maximum nesting depth") from exc


def _bound_resolved_args(resolved: Mapping[str, Any], *, max_bytes: int) -> dict[str, Any]:
    """Keep ``receipt.resolved_args`` strictly bounded to ``<= max_bytes`` UTF-8 bytes."""
    raw = _utf8_bytes(resolved)
    if len(raw) <= max_bytes:
        return copy.deepcopy(dict(resolved))
    digest = sha256_canonical(resolved)[1][:16]
    raw_tkr = resolved.get("ticker")
    candidates: list[dict[str, Any]] = []
    if isinstance(raw_tkr, str) and 1 <= len(raw_tkr.strip()) <= 16:
        candidates.append({"ticker": raw_tkr.strip(), "truncated": True, "raw_bytes": len(raw), "resolved_args_sha256": digest})
    candidates.extend([
        {"truncated": True, "raw_bytes": len(raw), "resolved_args_sha256": digest},
        {"truncated": True, "args_sha256": digest},
        {"truncated": True},
    ])
    for cand in candidates:
        if len(_utf8_bytes(cand)) <= max_bytes:
            return cand
    return {}


def _no_symlink(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError(f"refusing symlink cache path: {path}")
    return path


def _read_cache_entry(
    cache_dir: Path, cache_key: str, *, tool: str, as_of_session: str, as_of_cutoff: str,
) -> tuple[datetime, Any] | None:
    entry = _no_symlink(_no_symlink(cache_dir) / f"{cache_key}.json")
    if not entry.exists():
        return None
    try:
        raw = load_json_strict(entry, max_bytes=_MAX_CACHE_ENTRY_BYTES, reject_symlinks=True)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if (
        not isinstance(raw, dict)
        or raw.get("cache_key") != cache_key
        or raw.get("tool") != tool
        or raw.get("as_of_session") != as_of_session
        or raw.get("as_of_cutoff") != as_of_cutoff
        or "payload" not in raw
    ):
        return None
    ts = _safe_utc(raw.get("recorded_at"), "cache.recorded_at")
    return (ts, raw["payload"]) if ts is not None else None


def _extract_snapshot_entry(raw: Mapping[str, Any]) -> tuple[datetime, Any] | None:
    is_wrapped = "payload" in raw and "recorded_at" in raw
    if is_wrapped and raw["recorded_at"] is None:
        return None
    parsed_ts: list[datetime] = []
    for k in _ENV_TS_KEYS:
        if raw.get(k) is not None:
            ts = _safe_utc(raw[k], f"snapshot.{k}")
            if ts is None:
                return None
            parsed_ts.append(ts)
    if not parsed_ts:
        return None
    return max(parsed_ts), (raw["payload"] if is_wrapped else dict(raw))


def _validate_bounds(max_hops: int, max_calls: int, max_output_bytes: int) -> None:
    if type(max_hops) is not int or not 1 <= max_hops <= MAX_HOPS:
        raise ValueError(f"max_hops must be an int in [1, {MAX_HOPS}], got {max_hops!r}")
    if type(max_calls) is not int or not MIN_CALLS <= max_calls <= MAX_CALLS_HARD_CAP:
        raise ValueError(f"max_calls must be an int in [{MIN_CALLS}, {MAX_CALLS_HARD_CAP}], got {max_calls!r}")
    if type(max_output_bytes) is not int or not 64 <= max_output_bytes <= MAX_CALL_OUTPUT_BYTES:
        raise ValueError(f"max_output_bytes must be an int in [64, {MAX_CALL_OUTPUT_BYTES}], got {max_output_bytes!r}")


def _safe_copy_args(args: Mapping[str, Any]) -> dict[str, Any]:
    def _copy(v: Any, depth: int) -> Any:
        if depth > _MAX_ARG_DEPTH:
            raise RecursionError("args exceed maximum nesting depth")
        if isinstance(v, Mapping):
            return {k: _copy(x, depth + 1) for k, x in v.items()}
        if isinstance(v, list):
            return [_copy(x, depth + 1) for x in v]
        if isinstance(v, tuple):
            return tuple(_copy(x, depth + 1) for x in v)
        return copy.deepcopy(v)

    try:
        return {k: _copy(v, 1) for k, v in args.items()}
    except RecursionError:
        return {"_truncated_args": True, "error": "args exceed maximum nesting depth"}


def _err_receipt(call: PullCallSpec, status: str, error: str, recorded_at: str, resolved: dict[str, Any] | None = None, cache_key: str | None = None) -> PullCallReceipt:
    return PullCallReceipt(call.call_id, call.hop, call.tool, _safe_copy_args(call.args), resolved, cache_key, False, status, False, 0, 0, None, 0, 0, recorded_at, error)


def _fetch_or_load_payload(
    call: PullCallSpec, spec: PullToolSpec, resolved: dict[str, Any], receipt_resolved: dict[str, Any], cache_key: str, *,
    ctx: PullExecutionContext, cutoff_iso: str, now_iso: str,
    cache_path: Path | None, snapshots: Mapping[str, Any] | SnapshotLookup | None,
) -> tuple[Any, str, bool, PullCallReceipt | None]:
    cached_post = False
    cached = _read_cache_entry(cache_path, cache_key, tool=call.tool, as_of_session=ctx.as_of_session, as_of_cutoff=cutoff_iso) if cache_path else None
    if cached is not None:
        if ctx.is_historical and not spec.point_in_time and cached[0] > ctx.as_of_cutoff_utc:
            cached_post = True
        else:
            return cached[1], format_utc_iso(cached[0]), True, None

    raw_snap = (
        snapshots(call.tool, copy.deepcopy(resolved), ctx.as_of_session) if callable(snapshots)
        else (snapshots.get(cache_key) or snapshots.get(f"{call.tool}:{ctx.as_of_session}:{_utf8_bytes(resolved).decode()}") or snapshots.get(f"{call.tool}:{_utf8_bytes(resolved).decode()}"))
        if snapshots is not None else None
    )
    snap = _extract_snapshot_entry(raw_snap) if isinstance(raw_snap, Mapping) else None
    if snap is not None:
        if ctx.is_historical and not spec.point_in_time and snap[0] > ctx.as_of_cutoff_utc:
            return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", "non-PIT snapshot recorded after as_of_cutoff", now_iso, receipt_resolved, cache_key)
        rec_iso, raw_payload = format_utc_iso(snap[0]), snap[1]
    elif cached_post:
        return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", "cached non-PIT snapshot recorded after as_of_cutoff", now_iso, receipt_resolved, cache_key)
    elif ctx.is_historical and not spec.point_in_time and not spec.is_snapshot_backed:
        return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", f"live non-point-in-time tool {call.tool!r} blocked on historical replay", now_iso, receipt_resolved, cache_key)
    elif spec.handler is None:
        return None, now_iso, False, _err_receipt(call, "unconfigured_tool", f"no handler configured for tool {call.tool!r}", now_iso, receipt_resolved, cache_key)
    else:
        try:
            raw_payload = spec.handler(copy.deepcopy(resolved), ctx)
        except ModelDeadlineExceeded:
            return None, now_iso, False, _err_receipt(call, "deadline_exceeded", "wall-clock deadline exhausted during tool call", now_iso, receipt_resolved, cache_key)
        except SourceFetchError as exc:
            return None, now_iso, False, _err_receipt(call, "timeout" if exc.reason_code == "timeout" else "source_error", strip_url_query(str(exc)), now_iso, receipt_resolved, cache_key)
        except ValueError as exc:
            return None, now_iso, False, _err_receipt(call, "source_error", strip_url_query(str(exc)), now_iso, receipt_resolved, cache_key)
        rec_iso = now_iso
        if ctx.is_historical and not spec.point_in_time:
            parsed = _extract_snapshot_entry(raw_payload) if isinstance(raw_payload, Mapping) else None
            if parsed is None or parsed[0] > ctx.as_of_cutoff_utc:
                return None, now_iso, False, _err_receipt(call, "non_pit_endpoint_blocked", "snapshot-backed non-PIT payload missing or post-cutoff timestamp", now_iso, receipt_resolved, cache_key)
            rec_iso, raw_payload = format_utc_iso(parsed[0]), parsed[1]

    if cache_path is not None:
        try:
            entry = _no_symlink(_no_symlink(cache_path) / f"{cache_key}.json")
            serialized = json.dumps(
                canonical_json_value({
                    "cache_key": cache_key,
                    "tool": call.tool,
                    "as_of_session": ctx.as_of_session,
                    "as_of_cutoff": cutoff_iso,
                    "recorded_at": rec_iso,
                    "payload": raw_payload,
                }),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ) + "\n"
            if len(serialized.encode("utf-8")) <= _MAX_CACHE_ENTRY_BYTES:
                atomic_write_text(entry, serialized)
        except (TypeError, ValueError, RecursionError) as exc:
            return None, now_iso, False, _err_receipt(call, "invalid_payload", str(exc), now_iso, receipt_resolved, cache_key)
    return raw_payload, rec_iso, False, None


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
    sd = _parse_session_date(as_of_session)
    session_str, session_cutoff = sd.isoformat(), session_close_cutoff_utc(sd)
    cutoff_utc = session_cutoff if as_of_cutoff is None else parse_utc_timestamp(as_of_cutoff, field_name="as_of_cutoff")
    now_dt = datetime.now(timezone.utc) if now_utc is None else parse_utc_timestamp(now_utc, field_name="now_utc")
    is_historical = cutoff_utc < now_dt
    cutoff_iso, now_iso = format_utc_iso(cutoff_utc), format_utc_iso(now_dt)
    dl = require_finite_float(deadline_monotonic, "deadline_monotonic", allow_none=True)
    ts_lim = require_finite_float(timeout_seconds, "timeout_seconds", allow_none=True)
    if ts_lim is not None and ts_lim <= 0.0:
        raise ValueError("timeout_seconds must be a positive finite float")
    explicit_dl = dl if ts_lim is None else (time.monotonic() + ts_lim if dl is None else min(dl, time.monotonic() + ts_lim))
    tool_reg = dict(registry) if registry is not None else build_default_tool_registry(handlers)
    cache_path = _no_symlink(Path(cache_dir)) if cache_dir is not None else None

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
    res_outputs: dict[str, Any] = {}
    hits = misses = future = undated = 0
    for idx, call in enumerate(calls):
        if idx >= max_calls:
            receipts.append(_err_receipt(call, "call_limit_exceeded", f"exceeded max_calls={max_calls}", now_iso)); continue
        if not 1 <= call.hop <= max_hops:
            receipts.append(_err_receipt(call, "hop_limit_exceeded", f"hop {call.hop} outside [1, {max_hops}]", now_iso)); continue
        spec = tool_reg.get(call.tool)
        if spec is None or call.tool not in ALLOWLISTED_TOOLS:
            receipts.append(_err_receipt(call, "tool_not_allowed", f"tool {call.tool!r} is not allowlisted", now_iso)); continue
        try:
            now_mono = time.monotonic()
            cands = []
            if explicit_dl is not None:
                if explicit_dl <= now_mono:
                    raise ModelDeadlineExceeded("pull_search_deadline_exhausted")
                cands.append(explicit_dl)
            if current_model_deadline() is not None:
                cands.append(now_mono + model_timeout())
            call_dl = min(cands) if cands else None
        except ModelDeadlineExceeded:
            receipts.append(_err_receipt(call, "deadline_exceeded", "wall-clock deadline exhausted", now_iso)); continue
        try:
            resolved = resolve_prev_args(call.args, current_call_id=call.call_id, current_hop=call.hop, known_hops=known_hops, completed_outputs=res_outputs, cyclic_ids=cyclic_ids)
            ckey = compute_cache_key(call.tool, resolved, session_str, cutoff_utc)
            receipt_resolved = _bound_resolved_args(resolved, max_bytes=max_output_bytes)
        except InvalidRefError as exc:
            receipts.append(_err_receipt(call, "invalid_ref", str(exc), now_iso)); continue
        except (TypeError, ValueError, RecursionError) as exc:
            receipts.append(_err_receipt(call, "invalid_payload", str(exc), now_iso)); continue
        ctx = PullExecutionContext(session_str, cutoff_utc, now_dt, is_historical, call_dl)
        raw_p, rec_iso, hit, err = _fetch_or_load_payload(call, spec, resolved, receipt_resolved, ckey, ctx=ctx, cutoff_iso=cutoff_iso, now_iso=now_iso, cache_path=cache_path, snapshots=snapshots)
        if err is not None:
            receipts.append(err); continue
        try:
            filtered, nf, nu = filter_causal_payload(raw_p, tool=call.tool, as_of_cutoff_utc=cutoff_utc, as_of_session=session_str, is_historical=is_historical)
            bounded, trunc, raw_len, out_len = truncate_payload_to_bytes(filtered, max_bytes=max_output_bytes)
            psha = sha256_canonical(bounded)[1]
            safe_out = copy.deepcopy(bounded)
        except (TypeError, ValueError, RecursionError) as exc:
            receipts.append(_err_receipt(call, "invalid_payload", str(exc), rec_iso, receipt_resolved, ckey)); continue
        receipts.append(PullCallReceipt(call.call_id, call.hop, call.tool, _safe_copy_args(call.args), receipt_resolved, ckey, hit, "ok", trunc, raw_len, out_len, psha, nf, nu, rec_iso, None))
        outputs[call.call_id] = safe_out
        res_outputs[call.call_id] = filtered
        hits += int(hit); misses += int(not hit); future += nf; undated += nu

    rtup = tuple(receipts)
    stable = [{"call_id": r.call_id, "hop": r.hop, "tool": r.tool, "resolved_args": r.resolved_args, "status": r.status, "truncated": r.truncated, "output_bytes": r.output_bytes, "payload_sha256": r.payload_sha256, "dropped_future_items": r.dropped_future_items, "dropped_undated_items": r.dropped_undated_items} for r in rtup]
    bsha = sha256_canonical({"as_of_session": session_str, "as_of_cutoff": cutoff_iso, "receipts": stable, "outputs": outputs})[1]
    return PullSearchBundle(session_str, cutoff_iso, is_historical, max_hops, max_calls, max_output_bytes, len(outputs), hits, misses, future, undated, rtup, outputs, bsha)


def build_pull_signal_metadata(
    bundle: PullSearchBundle, *, pull_llm_conviction: float | None = None,
    pull_score: float | None = None, pull_direction: str | None = None,
) -> dict[str, Any]:
    """Build canonical per-signal metadata (``signal["metadata"]["pull_evidence"]``) from a ``PullSearchBundle``.

    For top-level committee enrichment (``enrichment["pull_evidence"]`` or ``pull_evidence=``),
    wrap per-ticker entries under ``{"by_ticker": {ticker: [entry, ...]}}``.
    """
    conv = require_finite_float(pull_llm_conviction, "pull_llm_conviction", allow_none=True)
    score = require_finite_float(pull_score, "pull_score", allow_none=True)
    for name, fv in (("pull_llm_conviction", conv), ("pull_score", score)):
        if fv is not None and not 0.0 <= fv <= 1.0:
            raise ValueError(f"{name} must be a finite float in [0, 1] or None, got {fv!r}")
    if pull_direction is not None and pull_direction not in _VALID_DIRECTIONS:
        raise ValueError(f"pull_direction must be one of {sorted(_VALID_DIRECTIONS)} or None, got {pull_direction!r}")
    return {
        "pull_llm_conviction": conv, "pull_score": score, "pull_direction": pull_direction,
        "pull_evidence": {
            "as_of_session": bundle.as_of_session, "as_of_cutoff": bundle.as_of_cutoff,
            "bundle_sha256": bundle.bundle_sha256, "executed_calls": bundle.executed_calls,
            "cache_hits": bundle.cache_hits, "dropped_future_items": bundle.dropped_future_items,
            "dropped_undated_items": bundle.dropped_undated_items,
            "items": [{"call_id": r.call_id, "hop": r.hop, "tool": r.tool, "status": r.status, "truncated": r.truncated, "output": bundle.outputs.get(r.call_id)} for r in bundle.receipts if r.status == "ok"],
        },
    }


__all__ = [
    "ALLOWLISTED_TOOLS", "DEFAULT_MAX_CALLS", "DEFAULT_SEC_MAX_BYTES", "EASTERN_TZ", "InvalidRefError",
    "MAX_CALLS_HARD_CAP", "MAX_CALL_OUTPUT_BYTES", "MAX_HOPS", "MIN_CALLS", "PullCallReceipt",
    "PullCallSpec", "PullExecutionContext", "PullSearchBundle", "PullToolSpec",
    "SEC_SUBMISSIONS_URL_TEMPLATE", "SEC_USER_AGENT_ENV", "SNAPSHOT_ONLY_TOOLS", "TOOL_POINT_IN_TIME",
    "build_default_tool_registry", "build_local_db_tool_registry", "build_pull_signal_metadata",
    "compute_cache_key", "fetch_sec_submissions", "filter_causal_payload", "format_utc_iso",
    "normalize_sec_submissions", "normalize_utc", "resolve_prev_args", "run_pull_search",
    "session_close_cutoff_utc", "truncate_payload_to_bytes",
]
