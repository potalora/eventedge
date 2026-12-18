"""Zero-Yahoo profile enrichment source (static ETF map + Finnhub /stock/profile2).

Provides ``fetch_profile(ticker)`` / ``fetch_profiles(tickers)`` for sector caps
and market-cap metadata without any ``yfinance`` dependency.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from typing import Any

from .fetch_errors import SourceFetchError, source_fetch_error, source_number, source_text
from .request_policy import (
    current_provider_deadline,
    provider_budget,
    provider_request,
    provider_subbudget,
    read_bounded_response,
)

logger = logging.getLogger(__name__)

FINNHUB_PROFILE_URL = "https://api.finnhub.io/api/v1/stock/profile2"
_PROFILE_TIMEOUT = (5.0, 15.0)
_MAX_PROFILE_BYTES = 1024 * 1024

KNOWN_ETF_SYMBOLS: frozenset[str] = frozenset(
    {
        "SPY",
        "SHY",
        "TLT",
        "BIL",
        "VTI",
        "VT",
        "GLD",
        "SLV",
        "PDBC",
        "COPX",
        "XLE",
        "USO",
        "UNG",
        "MOO",
        "DBA",
        "CORN",
        "WEAT",
        "SOYB",
    }
)


def _etf_profile(symbol: str) -> dict[str, Any]:
    return {
        "name": symbol,
        "market_cap": None,
        "description": "",
        "asset_type": "ETF",
        "corporate_sector_status": "not_applicable",
        "lookthrough_sector_status": "unknown",
    }


class _ProfileNotFoundError(SourceFetchError):
    """Raised when Finnhub /stock/profile2 returns HTTP 200 empty dict ``{}``."""


def _normalize_profile(ticker: str, payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict) and not payload:
        raise _ProfileNotFoundError("Profile not found", reason_code="invalid_response")
    if not isinstance(payload, dict):
        raise SourceFetchError("Profile unavailable", reason_code="invalid_response")
    returned_symbol = payload.get("ticker")
    if returned_symbol is not None:
        ret_norm = str(returned_symbol).strip().upper()
        req_norm = ticker.strip().upper()
        if (
            ret_norm
            and ret_norm != req_norm
            and ret_norm.replace("-", ".") != req_norm.replace("-", ".")
        ):
            raise SourceFetchError("Mismatched profile symbol", reason_code="invalid_response")
    name = payload.get("name")
    if not source_text(name):
        raise SourceFetchError("Profile unavailable", reason_code="invalid_response")
    raw_industry = payload.get("finnhubIndustry")
    if source_text(raw_industry):
        clean_industry = str(raw_industry).strip()
        sector = clean_industry
    else:
        clean_industry = ""
        sector = "Unknown"
    raw_currency = payload.get("currency")
    currency_usd = raw_currency is None or (
        isinstance(raw_currency, str) and raw_currency.strip().upper() in {"", "USD"}
    )
    raw_cap = payload.get("marketCapitalization")
    market_cap: float | None = None
    if currency_usd and source_number(raw_cap, minimum=0):
        scaled = float(raw_cap) * 1_000_000.0
        if math.isfinite(scaled) and scaled > 0.0:
            market_cap = scaled
    return {
        "name": str(name).strip(),
        "sector": sector,
        "industry": clean_industry,
        "market_cap": market_cap,
        "description": "",
    }


class EnrichmentSource:
    """Zero-Yahoo profile enrichment source (static ETFs + Finnhub /stock/profile2)."""

    name: str = "enrichment"
    requires_api_key: bool = False

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key

    def _resolve_api_key(self) -> str:
        if self._api_key is not None and str(self._api_key).strip():
            return str(self._api_key).strip()
        return os.environ.get("FINNHUB_API_KEY", "").strip()

    def is_available(self) -> bool:
        return True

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
        symbol = ticker.strip().upper()
        if symbol in KNOWN_ETF_SYMBOLS:
            return _etf_profile(symbol)
        api_key = self._resolve_api_key()
        if not api_key:
            raise SourceFetchError("Finnhub API key unavailable", reason_code="provider_error")

        def _request() -> dict[str, Any]:
            body_chunks: list[bytes] = []

            def _read_body(resp: Any) -> None:
                body_chunks[:] = [
                    read_bounded_response(
                        resp, provider="finnhub", max_bytes=_MAX_PROFILE_BYTES
                    )
                ]

            response = provider_request(
                "finnhub",
                "GET",
                FINNHUB_PROFILE_URL,
                operation="stock_profile2",
                response_validator=_read_body,
                params={"symbol": symbol, "token": api_key},
                timeout=_PROFILE_TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
            try:
                raw = (
                    body_chunks[0]
                    if body_chunks
                    else read_bounded_response(
                        response, provider="finnhub", max_bytes=_MAX_PROFILE_BYTES
                    )
                )
            finally:
                response.close()
            try:
                payload = json.loads(raw)
            except ValueError:
                raise SourceFetchError("Profile unavailable", reason_code="invalid_response") from None
            return _normalize_profile(symbol, payload)

        finnhub_dl = current_provider_deadline("finnhub")
        enrichment_dl = current_provider_deadline("enrichment")
        if finnhub_dl is not None:
            abs_dl = min(finnhub_dl, enrichment_dl) if enrichment_dl is not None else finnhub_dl
            with provider_subbudget("finnhub", maximum_seconds=75.0, absolute_deadline=abs_dl):
                result = _request()
        else:
            default_dl = time.monotonic() + 75.0
            budget_dl = min(default_dl, enrichment_dl) if enrichment_dl is not None else default_dl
            with provider_budget("finnhub", budget_dl):
                result = _request()
        return result

    def fetch_profiles(self, tickers: list[str]) -> dict[str, dict]:
        ordered = list(dict.fromkeys(tickers))
        profiles: dict[str, dict] = {}
        errors: dict[str, dict] = {}
        for ticker in ordered:
            try:
                profiles[ticker] = self.fetch_profile(ticker)
            except _ProfileNotFoundError as exc:
                errors[ticker] = {
                    "status": "not_found",
                    "error": str(exc),
                    "reason_code": "not_found",
                }
            except Exception as exc:
                err = source_fetch_error("Profile enrichment failed", exc)
                errors[ticker] = {"error": str(err), "reason_code": err.reason_code}
        return {"profiles": profiles, "errors": errors}
