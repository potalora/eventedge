"""Live Interactive Brokers short-stock borrow-rate feed (anonymous FTP, stdlib-only).

Fetches ``ftp2.interactivebrokers.com/usa.txt`` (anonymous user ``shortstock``)
and parses annualized borrow fee rates and share availability with fail-closed
freshness, truncation (``#EOF|<count>``), byte-cap, and currency validation.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import ftplib
import math
import re
from typing import Any
from zoneinfo import ZoneInfo

from tradingagents.strategies._io import parse_utc_timestamp

from .fetch_errors import SourceFetchError
from .request_policy import provider_call, provider_timeout

_ET = ZoneInfo("America/New_York")
_STDLIB_FTP = ftplib.FTP
_BOF_RE = re.compile(r"^#BOF\|(\d{4})\.(\d{2})\.(\d{2})\|(\d{2}):(\d{2}):(\d{2})$", re.ASCII)
_EOF_RE = re.compile(r"^#EOF\|(\d{1,9})$", re.ASCII)
_SHARE_CLASS_RE = re.compile(r"^[A-Z0-9]+[ -][A-Z]$", re.ASCII)
_RATE_PCT_RE = re.compile(r"^-?\d{1,6}(?:\.\d{1,8})?$", re.ASCII)
_DIGITS_RE = re.compile(r"^\d{1,18}$", re.ASCII)
_REQUIRED_HEADER_COLS = ("#SYM", "CUR", "REBATERATE", "FEERATE", "AVAILABLE")
_HUNDRED = Decimal("100")
_ZERO = Decimal("0")
_MAX_FUTURE_SKEW = timedelta(minutes=15)
_QUIT_CAP_S = 1.0
_QUIT_MIN_REMAINING_S = 0.5

DEFAULT_HOST = "ftp2.interactivebrokers.com"
DEFAULT_PORT = 21
DEFAULT_USER = "shortstock"
DEFAULT_PASSWORD = ""
DEFAULT_FILENAME = "usa.txt"
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_MAX_SECONDS = 45.0
DEFAULT_MAX_AGE = timedelta(days=5)
MAX_BYTES = 16 * 1024 * 1024


class _IBKRTruncationError(ValueError):
    """Internal marker for retryable truncated FTP transfers (still a ``ValueError``)."""


def normalize_ibkr_symbol(symbol: str) -> str:
    """Normalize space- or hyphen-separated share classes (``BRK B`` / ``BRK-B`` -> ``BRK.B``)."""
    norm = str(symbol).strip().upper()
    if _SHARE_CLASS_RE.fullmatch(norm):
        return f"{norm[:-2]}.{norm[-1]}"
    return norm


def classify_borrow_failure(exc: Exception) -> str:
    """Return a safe, structured reason code for IBKR borrow fetch/parse failures."""
    if isinstance(exc, _IBKRTruncationError):
        return "truncated"
    if isinstance(exc, SourceFetchError):
        if "truncated" in str(exc).lower():
            return "truncated"
        return str(exc.reason_code or "provider_error")
    if isinstance(exc, ValueError):
        msg = str(exc).lower()
        if "stale" in msg:
            return "stale"
        if "future" in msg:
            return "future"
        if "truncat" in msg or "row count" in msg or "#eof" in msg:
            return "truncated"
        if "#bof" in msg or "#sym" in msg or "header" in msg or "framing" in msg:
            return "invalid_header"
        if "zero rows" in msg or "no valid usd" in msg or "empty" in msg:
            return "empty_snapshot"
        return "invalid_response"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, (OSError, *ftplib.all_errors)):
        return "transport_error"
    return "provider_error"


@dataclass(frozen=True)
class BorrowQuote:
    """One validated USD short-stock borrow observation from IBKR."""

    symbol: str
    fee_rate: Decimal | None
    available: int
    rebate_rate: Decimal | None
    observed_at: datetime


@dataclass(frozen=True)
class BorrowSnapshot:
    """Validated point-in-time IBKR US short-stock borrow snapshot."""

    quotes: dict[str, BorrowQuote]
    file_timestamp: datetime
    fetched_at: datetime
    source: str = "ibkr-shortstock-usa"


def _parse_rate_pct(raw: str, *, allow_negative: bool) -> tuple[bool, Decimal | None]:
    """Parse plain-decimal percentage points into an annual fraction; returns ``(valid, rate)``."""
    token = raw.strip()
    if not token or token.upper() == "NA":
        return True, None
    if not _RATE_PCT_RE.fullmatch(token):
        return False, None
    val = Decimal(token)
    if not val.is_finite() or (not allow_negative and val < 0):
        return False, None
    return True, _ZERO if val == 0 else val / _HUNDRED


def _parse_available(raw: str) -> tuple[bool, int]:
    """Parse IBKR AVAILABLE (``>10000000``, bounded integer, or ``NA``); returns ``(valid, qty)``."""
    token = raw.strip()
    if not token or token.upper() == "NA":
        return True, 0
    if token.startswith(">"):
        token = token[1:].strip()
    if not _DIGITS_RE.fullmatch(token):
        return False, 0
    return True, int(token)


def _resolve_et_timestamp(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    second: int,
    *,
    fetched_utc: datetime,
) -> datetime:
    """Resolve an Eastern ``#BOF`` timestamp to UTC, disambiguating DST fall-back ``fold``."""
    fold0 = datetime(year, month, day, hour, minute, second, tzinfo=_ET, fold=0).astimezone(timezone.utc)
    fold1 = datetime(year, month, day, hour, minute, second, tzinfo=_ET, fold=1).astimezone(timezone.utc)
    if fold0 == fold1:
        return fold0
    return fold1 if fold1 <= fetched_utc + _MAX_FUTURE_SKEW else fold0


def parse_ibkr_shortstock_usa(
    raw_text: str,
    *,
    fetched_at: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
) -> BorrowSnapshot:
    """Parse and validate IBKR ``usa.txt`` payload, failing closed on truncation, emptiness, or staleness."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("IBKR shortstock payload is empty")
    fetched_utc = parse_utc_timestamp(fetched_at, field_name="fetched_at")
    if not isinstance(max_age, timedelta) or max_age < timedelta(0):
        raise ValueError("max_age must be a non-negative timedelta")

    # Split strictly on ASCII CRLF/LF/CR (never str.splitlines Unicode separators).
    lines = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        raise ValueError("IBKR shortstock payload is empty")

    bof_match = _BOF_RE.fullmatch(lines[0].strip())
    if bof_match is None:
        raise ValueError("invalid IBKR shortstock #BOF header")
    year, month, day, hour, minute, second = (int(g) for g in bof_match.groups())
    file_timestamp = _resolve_et_timestamp(
        year, month, day, hour, minute, second, fetched_utc=fetched_utc
    )
    if fetched_utc - file_timestamp > max_age:
        raise ValueError(f"IBKR shortstock snapshot is stale ({file_timestamp.isoformat()})")
    if file_timestamp > fetched_utc + _MAX_FUTURE_SKEW:
        raise ValueError(f"IBKR shortstock snapshot timestamp is in the future ({file_timestamp.isoformat()})")

    if len(lines) < 2:
        raise _IBKRTruncationError("IBKR shortstock payload truncated before #SYM header")

    header_cols = [c.strip().upper() for c in lines[1].split("|")]
    if header_cols and header_cols[-1] == "":
        header_cols = header_cols[:-1]
    if (
        not header_cols
        or header_cols[0] != "#SYM"
        or len(set(header_cols)) != len(header_cols)
        or not set(_REQUIRED_HEADER_COLS).issubset(header_cols)
    ):
        raise ValueError("invalid IBKR shortstock #SYM header")

    if len(lines) < 3:
        raise _IBKRTruncationError("IBKR shortstock payload truncated before #EOF footer")

    col_idx = {col: idx for idx, col in enumerate(header_cols)}
    sym_i, cur_i = col_idx["#SYM"], col_idx["CUR"]
    reb_i, fee_i, avl_i = col_idx["REBATERATE"], col_idx["FEERATE"], col_idx["AVAILABLE"]
    min_fields = max(sym_i, cur_i, reb_i, fee_i, avl_i) + 1

    eof_match = _EOF_RE.fullmatch(lines[-1].strip())
    if eof_match is None:
        raise _IBKRTruncationError("invalid or missing IBKR shortstock #EOF footer")
    expected_rows = int(eof_match.group(1))
    data_lines = lines[2:-1]
    if len(data_lines) != expected_rows:
        raise _IBKRTruncationError(
            f"IBKR shortstock row count mismatch: expected {expected_rows}, got {len(data_lines)}"
        )
    if expected_rows == 0:
        raise ValueError("IBKR shortstock snapshot contains zero rows")

    quotes: dict[str, BorrowQuote] = {}
    seen_raw: set[str] = set()
    exact_keys: set[str] = set()
    for line in data_lines:
        if line.startswith(("#BOF|", "#EOF|", "#SYM|")):
            raise ValueError("unexpected framing line inside IBKR shortstock body")
        parts = line.split("|")
        if len(parts) < min_fields:
            continue
        raw_sym = parts[sym_i].strip().upper()
        if not raw_sym or parts[cur_i].strip().upper() != "USD":
            continue
        if raw_sym in seen_raw:
            continue
        seen_raw.add(raw_sym)

        fee_ok, fee_rate = _parse_rate_pct(parts[fee_i], allow_negative=False)
        reb_ok, rebate_rate = _parse_rate_pct(parts[reb_i], allow_negative=True)
        avl_ok, available = _parse_available(parts[avl_i])
        if not (fee_ok and reb_ok and avl_ok):
            continue

        is_alias = bool(_SHARE_CLASS_RE.fullmatch(raw_sym))
        norm_sym = f"{raw_sym[:-2]}.{raw_sym[-1]}" if is_alias else raw_sym
        quote = BorrowQuote(
            symbol=norm_sym,
            fee_rate=fee_rate,
            available=available,
            rebate_rate=rebate_rate,
            observed_at=file_timestamp,
        )
        if is_alias:
            if norm_sym not in quotes:
                quotes[norm_sym] = quote
        elif norm_sym not in exact_keys:
            quotes[norm_sym] = quote
            exact_keys.add(norm_sym)

    if not quotes:
        raise ValueError("IBKR shortstock snapshot contains no valid USD quotes")

    return BorrowSnapshot(
        quotes=quotes,
        file_timestamp=file_timestamp,
        fetched_at=fetched_utc,
        source="ibkr-shortstock-usa",
    )


def borrow_availability_from_snapshot(
    snapshot: BorrowSnapshot | None,
    tickers: Iterable[str],
    *,
    max_fee_rate: Decimal,
) -> dict[str, bool]:
    """Evaluate short-borrow availability per ticker against ``max_fee_rate``."""
    if not isinstance(max_fee_rate, Decimal) or not max_fee_rate.is_finite() or max_fee_rate < 0:
        raise ValueError("max_fee_rate must be a non-negative finite Decimal")
    out: dict[str, bool] = {}
    for raw in tickers:
        key = str(raw).strip().upper()
        if not key or key in out:
            continue
        if snapshot is None:
            out[key] = False
            continue
        q = snapshot.quotes.get(normalize_ibkr_symbol(key))
        out[key] = bool(
            q is not None
            and q.fee_rate is not None
            and q.fee_rate <= max_fee_rate
            and q.available > 0
        )
    return out


def _apply_ftp_timeout(ftp: Any, timeout_s: float) -> None:
    """Tighten both control-connection timeout attribute and underlying socket timeout."""
    if hasattr(ftp, "timeout"):
        try:
            ftp.timeout = timeout_s
        except Exception:
            pass
    sock = getattr(ftp, "sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(timeout_s)


class IBKRBorrowSource:
    """Stdlib-only anonymous FTP adapter for IBKR's US short-stock borrow feed."""

    name: str = "ibkr_borrow"
    requires_api_key: bool = False
    MAX_BYTES: int = MAX_BYTES

    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        user: str = DEFAULT_USER,
        password: str = DEFAULT_PASSWORD,
        filename: str = DEFAULT_FILENAME,
        timeout: float = DEFAULT_TIMEOUT_S,
        max_bytes: int = MAX_BYTES,
        max_age: timedelta = DEFAULT_MAX_AGE,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        ftp_factory: Callable[[], Any] | None = None,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or float(timeout) <= 0.0
        ):
            raise ValueError("timeout must be a positive finite number")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive int")
        if (
            isinstance(max_seconds, bool)
            or not isinstance(max_seconds, (int, float))
            or not math.isfinite(float(max_seconds))
            or float(max_seconds) <= 0.0
        ):
            raise ValueError("max_seconds must be a positive finite number")
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._filename = filename
        self._timeout = float(timeout)
        self._max_bytes = max_bytes
        self._max_age = max_age
        self._max_seconds = float(max_seconds)
        self._ftp_factory = ftp_factory

    def is_available(self) -> bool:
        return True

    def _download_raw(self) -> str:
        buf = bytearray()

        def _tighten() -> float:
            rem = provider_timeout("ibkr_borrow", maximum=self._timeout)
            _apply_ftp_timeout(ftp, rem)
            return rem

        def _on_chunk(chunk: bytes) -> None:
            provider_timeout("ibkr_borrow", maximum=self._timeout)
            if not isinstance(chunk, (bytes, bytearray)):
                raise SourceFetchError(
                    "IBKR borrow FTP chunk invalid",
                    reason_code="invalid_response",
                )
            if len(buf) + len(chunk) > self._max_bytes:
                raise SourceFetchError(
                    "IBKR borrow response exceeds byte limit",
                    reason_code="invalid_response",
                )
            buf.extend(chunk)

        eff_timeout = provider_timeout("ibkr_borrow", maximum=self._timeout)
        ftp = self._ftp_factory() if self._ftp_factory is not None else ftplib.FTP()
        clean = False
        try:
            ftp.connect(self._host, self._port, timeout=eff_timeout)
            _tighten()
            ftp.login(self._user, self._password)
            ftp.set_pasv(True)
            if isinstance(ftp, _STDLIB_FTP) and all(
                callable(getattr(ftp, m, None)) for m in ("voidcmd", "transfercmd", "voidresp")
            ):
                _tighten()
                ftp.voidcmd("TYPE I")
                _tighten()
                with ftp.transfercmd(f"RETR {self._filename}") as conn:
                    while True:
                        rem = provider_timeout("ibkr_borrow", maximum=self._timeout)
                        if hasattr(conn, "settimeout"):
                            conn.settimeout(rem)
                        chunk = conn.recv(8192)
                        if not chunk:
                            break
                        _on_chunk(chunk)
                _tighten()
                ftp.voidresp()
            else:
                _tighten()
                ftp.retrbinary(f"RETR {self._filename}", _on_chunk)
            clean = True
        except SourceFetchError:
            raise
        except (ftplib.error_temp, EOFError):
            raise SourceFetchError(
                "IBKR borrow FTP transient error",
                reason_code="transport_error",
            ) from None
        except ftplib.error_perm:
            raise SourceFetchError(
                "IBKR borrow FTP permanent error",
                reason_code="provider_error",
            ) from None
        except ftplib.Error:
            raise SourceFetchError(
                "IBKR borrow FTP protocol error",
                reason_code="invalid_response",
            ) from None
        finally:
            if clean:
                try:
                    quit_rem = provider_timeout(
                        "ibkr_borrow",
                        maximum=min(_QUIT_CAP_S, self._timeout),
                    )
                    if quit_rem >= _QUIT_MIN_REMAINING_S:
                        _apply_ftp_timeout(ftp, quit_rem)
                        ftp.quit()
                except Exception:
                    pass
            try:
                ftp.close()
            except Exception:
                pass
        return bytes(buf).decode("utf-8", errors="replace")

    def fetch_snapshot(self, now: datetime | None = None) -> BorrowSnapshot:
        explicit_now = None if now is None else parse_utc_timestamp(now, field_name="now")
        validation_errors: list[ValueError] = []

        def _fetch_and_parse() -> BorrowSnapshot:
            validation_errors.clear()
            raw_text = self._download_raw()
            fetched_at = explicit_now if explicit_now is not None else datetime.now(timezone.utc)
            try:
                return parse_ibkr_shortstock_usa(
                    raw_text, fetched_at=fetched_at, max_age=self._max_age
                )
            except _IBKRTruncationError as exc:
                raise SourceFetchError(
                    f"IBKR shortstock transfer truncated: {exc}",
                    reason_code="transport_error",
                ) from None
            except ValueError as exc:
                validation_errors.append(exc)
                raise SourceFetchError(
                    "IBKR shortstock payload validation failed",
                    reason_code="invalid_response",
                ) from None

        try:
            return provider_call(
                "ibkr_borrow",
                "shortstock_usa",
                _fetch_and_parse,
                maximum_seconds=self._max_seconds,
            )
        except SourceFetchError:
            if validation_errors:
                raise validation_errors[-1] from None
            raise

    def get_borrow_rates(
        self,
        tickers: Sequence[str],
        *,
        snapshot: BorrowSnapshot | None = None,
        now: datetime | None = None,
    ) -> dict[str, Decimal | None]:
        cleaned = [key for raw in tickers if (key := str(raw).strip().upper())]
        if not cleaned:
            return {}
        snap = snapshot if snapshot is not None else self.fetch_snapshot(now=now)
        out: dict[str, Decimal | None] = {}
        for key in cleaned:
            if key in out:
                continue
            q = snap.quotes.get(normalize_ibkr_symbol(key))
            out[key] = q.fee_rate if q is not None else None
        return out

    def get_borrow_availability(
        self,
        tickers: Sequence[str],
        *,
        max_fee_rate: Decimal,
        snapshot: BorrowSnapshot | None = None,
        now: datetime | None = None,
    ) -> dict[str, bool]:
        if not isinstance(max_fee_rate, Decimal) or not max_fee_rate.is_finite() or max_fee_rate < 0:
            raise ValueError("max_fee_rate must be a non-negative finite Decimal")
        cleaned = [key for raw in tickers if (key := str(raw).strip().upper())]
        if not cleaned:
            return {}
        snap = snapshot if snapshot is not None else self.fetch_snapshot(now=now)
        return borrow_availability_from_snapshot(snap, cleaned, max_fee_rate=max_fee_rate)


__all__ = [
    "BorrowQuote",
    "BorrowSnapshot",
    "DEFAULT_FILENAME",
    "DEFAULT_HOST",
    "DEFAULT_MAX_AGE",
    "DEFAULT_MAX_SECONDS",
    "DEFAULT_PASSWORD",
    "DEFAULT_PORT",
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_USER",
    "IBKRBorrowSource",
    "MAX_BYTES",
    "borrow_availability_from_snapshot",
    "classify_borrow_failure",
    "normalize_ibkr_symbol",
    "parse_ibkr_shortstock_usa",
]
