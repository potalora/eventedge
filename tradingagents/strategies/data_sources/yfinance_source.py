from __future__ import annotations

import logging
import os
from pathlib import Path
import tempfile
import time
from datetime import datetime
from typing import Any

import pandas as pd

from .request_policy import provider_call, provider_timeout
from .fetch_errors import SourceFetchError, source_fetch_error, source_number

logger = logging.getLogger(__name__)


def ensure_yfinance_tz_cache() -> Path:
    """Configure yfinance's tz cache to a process-safe writable subdir."""
    import yfinance as yf

    base = Path(os.environ.get("EVENTEDGE_YFINANCE_CACHE_DIR") or tempfile.gettempdir())
    cache_dir = base / f"eventedge-py-yfinance-{os.getpid()}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    yf.set_tz_cache_location(str(cache_dir))
    return cache_dir


def normalize_ticker(ticker: str) -> str:
    """Normalize ticker for yfinance compatibility (e.g. BRK/B → BRK-B)."""
    return ticker.replace("/", "-")


def normalize_tickers(tickers: list[str]) -> list[str]:
    """Normalize a list of tickers for yfinance compatibility."""
    return [normalize_ticker(t) for t in tickers]


class YFinanceSource:
    """Offline historical data source backed by the yfinance library.

    Retained strictly for offline ``scripts/run_historical_source_acceptance.py``
    replay. Live execution, corporate actions, benchmarks, and Tier-2 equity
    history use authenticated Alpaca SIP / Alpaca Corporate Actions v1 / FRED.
    """

    name: str = "yfinance"
    requires_api_key: bool = False

    def __init__(self) -> None:
        pass

    # ------------------------------------------------------------------
    # Protocol methods
    # ------------------------------------------------------------------

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Generic dispatcher.

        Supported params["method"] values:
            prices, vix
        """
        method = params.get("method", "prices")
        dispatch = {
            "prices": self._dispatch_prices,
            "vix": self._dispatch_vix,
        }
        handler = dispatch.get(method)
        if handler is None:
            return {"error": f"Unknown method '{method}'"}
        try:
            return handler(params)
        except SourceFetchError as exc:
            return {**exc.partial_data, "error": str(exc)}
        except Exception:
            logger.error("YFinanceSource.fetch(%s) failed", method)
            return {"error": f"{method} fetch failed"}

    def is_available(self) -> bool:
        """yfinance is always available (no API key required)."""
        try:
            import yfinance  # noqa: F401
            return True
        except ImportError:
            return False

    # ------------------------------------------------------------------
    # Public data methods
    # ------------------------------------------------------------------

    def fetch_prices(
        self,
        tickers: list[str],
        start: str,
        end: str,
    ) -> pd.DataFrame:
        """Bulk-download OHLCV data for *tickers* between *start* and *end*.

        Args:
            tickers: List of ticker symbols.
            start: Start date string (YYYY-MM-DD).
            end: End date string (YYYY-MM-DD).

        Returns:
            DataFrame with MultiIndex columns (Price, Ticker) or single-level
            columns for a single ticker. Failures retain usable partial history.
        """
        import yfinance as yf
        ensure_yfinance_tz_cache()

        try:
            yf_tickers = normalize_tickers(tickers)

            def _download_prices() -> pd.DataFrame:
                frame = yf.download(
                    yf_tickers,
                    start=start,
                    end=end,
                    auto_adjust=False,
                    progress=False,
                    timeout=provider_timeout("yfinance", 30),
                )
                if not isinstance(frame, pd.DataFrame) or frame.empty:
                    # yfinance swallows HTTP 429 into an empty frame; retry inside provider_call.
                    raise SourceFetchError(
                        "Yahoo research history unavailable",
                        reason_code="provider_maintenance",
                    )
                return frame

            df = provider_call("yfinance", "history", _download_prices)

            # Remap normalized ticker names back to original names so callers
            # can continue using original ticker symbols (e.g. BRK/B).
            if isinstance(df.columns, pd.MultiIndex):
                reverse_map = dict(zip(yf_tickers, tickers))
                new_cols = pd.MultiIndex.from_tuples(
                    [(price_col, reverse_map.get(tk, tk)) for price_col, tk in df.columns],
                    names=df.columns.names,
                )
                df.columns = new_cols
            elif len(tickers) == 1:
                df.columns = pd.MultiIndex.from_product([df.columns, tickers])

            partial_frames, failures = [], {}
            for ticker in tickers:
                try:
                    close = df[("Close", ticker)]
                    usable = close.map(lambda value: source_number(value, minimum=0) and value > 0)
                    if usable.any():
                        partial_frames.append(df.loc[usable, df.columns.get_level_values(1) == ticker])
                    if not usable.any() or (close.notna() & ~usable).any() or not usable.iloc[-1]:
                        raise ValueError("unusable Close")
                except (KeyError, ValueError, TypeError):
                    failures[ticker] = "invalid_response"
            if failures:
                partial = pd.concat(partial_frames, axis=1) if partial_frames else pd.DataFrame()
                raise SourceFetchError("Yahoo symbol history incomplete", reason_code="invalid_response",
                                       failed_operations=failures, partial_data={"prices": partial})
            return df
        except Exception as exc:
            raise source_fetch_error("Yahoo research history failed", exc) from None

    def fetch_vix(self, start: str, end: str) -> pd.DataFrame:
        """Get ^VIX history between *start* and *end*.

        Returns:
            DataFrame with validated VIX closes; failures remain explicit.
        """
        import yfinance as yf
        ensure_yfinance_tz_cache()

        try:
            def _download_vix() -> pd.DataFrame:
                frame = yf.download(
                    "^VIX",
                    start=start,
                    end=end,
                    auto_adjust=False,
                    progress=False,
                    timeout=provider_timeout("yfinance", 30),
                )
                if not isinstance(frame, pd.DataFrame) or frame.empty:
                    raise SourceFetchError(
                        "Yahoo VIX history unavailable",
                        reason_code="provider_maintenance",
                    )
                return frame

            df = provider_call("yfinance", "history", _download_vix)
            # Flatten MultiIndex if present (single ticker)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if "Close" not in df:
                raise SourceFetchError("Yahoo VIX observations invalid", reason_code="invalid_response")
            usable = df["Close"].map(lambda value: source_number(value, minimum=0) and value > 0)
            if not usable.any() or (df["Close"].notna() & ~usable).any() or not usable.iloc[-1]:
                raise SourceFetchError("Yahoo VIX observations invalid", reason_code="invalid_response",
                                       partial_data={"vix": df.loc[usable]})
            return df
        except Exception as exc:
            raise source_fetch_error("Yahoo VIX history failed", exc) from None

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def clear_cache(self) -> None:
        """No-op; per-session caching lives solely in SessionDataStore."""

    # ------------------------------------------------------------------
    # Internal dispatch helpers
    # ------------------------------------------------------------------

    def _dispatch_prices(self, params: dict[str, Any]) -> dict[str, Any]:
        tickers = params.get("tickers", [])
        start = params.get("start", "")
        end = params.get("end", "")
        df = self.fetch_prices(tickers, start, end)
        return {"data": df.to_dict() if not df.empty else {}}

    def _dispatch_vix(self, params: dict[str, Any]) -> dict[str, Any]:
        start = params.get("start", "")
        end = params.get("end", "")
        df = self.fetch_vix(start, end)
        return {"data": df.to_dict() if not df.empty else {}}
