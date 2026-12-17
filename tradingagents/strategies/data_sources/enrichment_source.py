"""Lean optional profile enrichment source without OpenBB SDK dependencies.

Provides ``fetch_profile(ticker)`` / ``fetch_profiles(tickers)`` via direct
``yfinance`` for sector caps and market-cap metadata.
"""
from __future__ import annotations

import logging
from typing import Any

from .fetch_errors import SourceFetchError, source_fetch_error, source_number, source_text
from .request_policy import provider_call
from .yfinance_source import ensure_yfinance_tz_cache, normalize_ticker

logger = logging.getLogger(__name__)


def _normalize_profile(ticker: str, info: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(info, dict) or not info:
        raise SourceFetchError("Profile unavailable", reason_code="invalid_response")
    returned_symbol = info.get("symbol")
    if returned_symbol is not None and returned_symbol != normalize_ticker(ticker) and returned_symbol != ticker:
        raise SourceFetchError("Mismatched profile symbol", reason_code="invalid_response")
    quote_type = str(info.get("quoteType") or "").upper()
    is_etf = quote_type == "ETF"
    name = info.get("shortName") or info.get("longName") or info.get("name")
    sector = info.get("sector") or ""
    market_cap = info.get("marketCap")
    if market_cap is None:
        market_cap = info.get("totalAssets")
    if not source_text(name):
        raise SourceFetchError("Profile name unavailable", reason_code="invalid_response")
    if not is_etf and not source_text(sector):
        raise SourceFetchError("Profile sector unavailable", reason_code="invalid_response")
    if market_cap is not None and not source_number(market_cap, minimum=0):
        raise SourceFetchError("Profile market cap invalid", reason_code="invalid_response")
    result: dict[str, Any] = {
        "market_cap": float(market_cap) if market_cap is not None else None,
        "name": str(name).strip(),
        "description": str(info.get("longBusinessSummary") or info.get("description") or "")[:500],
    }
    if is_etf:
        result.update(
            asset_type="ETF",
            corporate_sector_status="not_applicable",
            lookthrough_sector_status="unknown",
        )
    else:
        result.update(
            sector=str(sector).strip(),
            industry=str(info.get("industry") or info.get("industryDisp") or "").strip(),
        )
    return result


class EnrichmentSource:
    """Direct optional enrichment source (yfinance profile)."""

    name: str = "enrichment"
    requires_api_key: bool = False

    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}

    def is_available(self) -> bool:
        return True

    def clear_cache(self) -> None:
        self._cache.clear()

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        method = params.get("method", "")
        if method == "equity_profile":
            ticker = params.get("ticker") or params.get("symbol") or ""
            if not ticker:
                return {"error": "equity_profile requires 'ticker'", "reason_code": "invalid_response"}
            try:
                return self.fetch_profile(ticker)
            except Exception as exc:
                err = source_fetch_error("Profile enrichment failed", exc)
                return {"error": str(err), "reason_code": err.reason_code}
        return {"error": f"Unknown method '{method}'", "reason_code": "invalid_response"}

    def fetch_profile(self, ticker: str) -> dict[str, Any]:
        if not isinstance(ticker, str) or not ticker.strip() or "," in ticker:
            raise SourceFetchError("Invalid profile symbol", reason_code="invalid_response")
        ckey = f"equity_profile|{ticker}"
        if ckey in self._cache:
            return self._cache[ckey]
        import yfinance as yf

        ensure_yfinance_tz_cache()

        def lookup() -> dict[str, Any]:
            tk = yf.Ticker(normalize_ticker(ticker))
            info = tk.get_info() if hasattr(tk, "get_info") else tk.info
            return _normalize_profile(ticker, info)

        result = provider_call("enrichment", "equity_profile", lookup, maximum_seconds=20)
        self._cache[ckey] = result
        return result

    def fetch_profiles(self, tickers: list[str]) -> dict[str, dict]:
        ordered = list(dict.fromkeys(tickers))
        profiles: dict[str, dict] = {}
        errors: dict[str, dict] = {}
        for ticker in ordered:
            try:
                profiles[ticker] = self.fetch_profile(ticker)
            except Exception as exc:
                err = source_fetch_error("Profile enrichment failed", exc)
                errors[ticker] = {"error": str(err), "reason_code": err.reason_code}
        return {"profiles": profiles, "errors": errors}
