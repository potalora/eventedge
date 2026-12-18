"""CFTC Commitments of Traders data source.

Fetches official public CFTC Disaggregated Futures Only COT records via the
CFTC Public Reporting Environment Socrata Open Data API with bounded
status-aware transport and strict JSON validation. No API key, ZIP download,
or HTML scraping needed.
"""

from __future__ import annotations

from datetime import date, datetime, time as daytime, timedelta
import json
import logging
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from .evidence import current_session_date, require_current_vintage, acquisition_time
from .request_policy import (
    current_provider_deadline,
    provider_budget,
    provider_request,
    provider_timeout,
    read_bounded_response,
)
from .fetch_errors import SourceFetchError, source_date, source_number, source_text

logger = logging.getLogger(__name__)

CFTC_OPEN_DATA_BASE_URL = "https://publicreporting.cftc.gov/resource"
REPORT_DATASETS: dict[str, str] = {
    "disaggregated_futures": "72hh-3qpy",
}
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_ROWS = 2000
MAX_COT_AGE_DAYS = 14

_SOCRATA_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:T00:00:00(?:\.000)?Z?)?$")
_SOCRATA_FIELDS: tuple[str, ...] = (
    "market_and_exchange_names",
    "report_date_as_yyyy_mm_dd",
    "m_money_positions_long_all",
    "m_money_positions_short_all",
)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


def _normalize_socrata_date(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    match = _SOCRATA_DATE_RE.match(raw.strip())
    if match is None:
        return None
    day = match.group(1)
    return day if source_date(day) else None


def _parse_non_negative_position(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text or "_" in text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    elif isinstance(raw, (int, float)):
        value = float(raw)
    else:
        return None
    return value if source_number(value, minimum=0) else None


def _soql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _parse_iso_dt(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    return datetime.fromisoformat(text)


def _report_freshness_scope(as_of: str, assessed_at: str) -> dict[str, Any]:
    """Derive expected COT Tuesday cutoff & freshness window without HTML scraping."""
    assessed = _parse_iso_dt(assessed_at)
    eastern = ZoneInfo("America/New_York")
    if assessed.utcoffset() is None:
        raise SourceFetchError("CFTC acquisition clock invalid", reason_code="invalid_response")
    cutoff = min(assessed, datetime.combine(date.fromisoformat(as_of), daytime.max, eastern))
    cutoff_et = cutoff.astimezone(eastern)
    cutoff_day = cutoff_et.date()
    days_since_friday = (cutoff_day.weekday() - 4) % 7
    last_friday = cutoff_day - timedelta(days=days_since_friday)
    release_at = datetime.combine(last_friday, daytime(15, 30), eastern)
    if cutoff_et < release_at:
        last_friday -= timedelta(days=7)
        release_at = datetime.combine(last_friday, daytime(15, 30), eastern)
    expected_tuesday = last_friday - timedelta(days=3)
    return {
        "mode": "report_date_freshness",
        "expected_observation_date": expected_tuesday.isoformat(),
        "expected_release_at": release_at.isoformat(),
        "max_age_days": MAX_COT_AGE_DAYS,
        "cutoff_date": cutoff_day.isoformat(),
        "publication_cutoff": cutoff.isoformat(),
        "publication_assessed_at": assessed_at,
    }


def _fetch_open_data_rows(
    dataset_id: str,
    *,
    start: date,
    end: date,
    markets: tuple[str, ...],
) -> list[dict[str, Any]]:
    in_clause = ", ".join(_soql_quote(name) for name in markets)
    params = {
        "$select": ",".join(_SOCRATA_FIELDS),
        "$where": (
            f"market_and_exchange_names in ({in_clause}) "
            f"AND report_date_as_yyyy_mm_dd >= '{start.isoformat()}T00:00:00.000' "
            f"AND report_date_as_yyyy_mm_dd <= '{end.isoformat()}T23:59:59.999'"
        ),
        "$order": "report_date_as_yyyy_mm_dd ASC, market_and_exchange_names ASC",
        "$limit": str(MAX_ROWS),
    }
    body_chunks: list[bytes] = []

    def _read_body(resp: Any) -> None:
        body_chunks[:] = [
            read_bounded_response(resp, provider="cftc", max_bytes=MAX_RESPONSE_BYTES)
        ]

    response = provider_request(
        "cftc",
        "GET",
        f"{CFTC_OPEN_DATA_BASE_URL}/{dataset_id}.json",
        params=params,
        headers={"Accept": "application/json"},
        operation="cot_report",
        response_validator=_read_body,
        stream=True,
    )
    try:
        raw = (
            body_chunks[0]
            if body_chunks
            else read_bounded_response(response, provider="cftc", max_bytes=MAX_RESPONSE_BYTES)
        )
        provider_timeout("cftc")
        payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except SourceFetchError:
        raise
    except (UnicodeDecodeError, ValueError, TypeError):
        raise SourceFetchError("CFTC Open Data JSON invalid", reason_code="invalid_response") from None
    finally:
        response.close()

    if not isinstance(payload, list) or not payload:
        raise SourceFetchError("CFTC report empty or invalid", reason_code="invalid_response")
    if len(payload) >= MAX_ROWS:
        raise SourceFetchError("CFTC report response truncated", reason_code="invalid_response")
    required = set(_SOCRATA_FIELDS)
    for row in payload:
        if not isinstance(row, dict) or not required.issubset(row.keys()):
            raise SourceFetchError("CFTC report invalid", reason_code="invalid_response")
    provider_timeout("cftc")
    return payload

# Column names in the cot_reports library output (disaggregated report)
COL_MARKET = "Market_and_Exchange_Names"
COL_DATE = "Report_Date_as_YYYY-MM-DD"
COL_MM_LONG = "M_Money_Positions_Long_All"
COL_MM_SHORT = "M_Money_Positions_Short_All"

# Contract name strings from CFTC disaggregated reports.
# Validated against live data in test_commodity_macro_live.py.
COMMODITY_CODES = {
    "gold": "GOLD - COMMODITY EXCHANGE INC.",
    "silver": "SILVER - COMMODITY EXCHANGE INC.",
    "crude_oil": "WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE",
    "nat_gas": "HENRY HUB - NEW YORK MERCANTILE EXCHANGE",
    "copper": "COPPER- #1 - COMMODITY EXCHANGE INC.",
}


class CFTCSource:
    """Data source backed by CFTC Commitments of Traders reports."""

    name: str = "cftc"
    requires_api_key: bool = False

    def __init__(self) -> None:
        pass

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        method = params.get("method", "cot_positioning")
        dispatch = {
            "cot_report": self._dispatch_cot_report,
            "cot_positioning": self._dispatch_cot_positioning,
        }
        handler = dispatch.get(method)
        if handler is None:
            return {"error": f"Unknown method '{method}'"}
        try:
            return handler(params)
        except SourceFetchError as exc:
            return {
                **exc.partial_data,
                "error": str(exc),
                "reason_code": exc.reason_code,
                **({"http_status": exc.http_status} if exc.http_status is not None else {}),
                **({"attempts": exc.attempts} if exc.attempts is not None else {}),
            }
        except Exception:
            logger.error("CFTCSource.fetch(%s) failed", method)
            return {"error": f"{method} fetch failed"}

    def is_available(self) -> bool:
        return True

    def _fetch_raw_report(
        self, report_type: str = "disaggregated_futures", *, lookback_weeks: int = 52, as_of: str | None = None,
        vintage_as_of: str | None = None,
    ) -> pd.DataFrame:
        """Fetch raw COT report."""
        if current_provider_deadline("cftc") is None:
            with provider_budget("cftc", time.monotonic() + 60):
                return self._fetch_raw_report(report_type, lookback_weeks=lookback_weeks, as_of=as_of,
                                              vintage_as_of=vintage_as_of)
        as_of = as_of or current_session_date()
        require_current_vintage(as_of, vintage_as_of, today=current_session_date())
        if type(lookback_weeks) is not int or not 4 <= lookback_weeks <= 104:
            raise SourceFetchError("CFTC lookback invalid", reason_code="invalid_response")

        dataset_id = REPORT_DATASETS.get(report_type)
        if dataset_id is None:
            raise ValueError(f"Unknown report type: {report_type}")

        end = date.fromisoformat(as_of)
        # Extra weeks cover late acquisition near year boundaries without inventing release Fridays.
        start = end - timedelta(weeks=lookback_weeks + 2)
        provider_timeout("cftc")
        rows = _fetch_open_data_rows(
            dataset_id,
            start=start,
            end=end,
            markets=tuple(COMMODITY_CODES.values()),
        )
        acquired_at = acquisition_time()
        valid_records: list[dict[str, Any]] = []
        has_invalid = False
        for row in rows:
            market = row["market_and_exchange_names"]
            day = _normalize_socrata_date(row["report_date_as_yyyy_mm_dd"])
            long_val = _parse_non_negative_position(row["m_money_positions_long_all"])
            short_val = _parse_non_negative_position(row["m_money_positions_short_all"])
            if source_text(market) and day is not None and long_val is not None and short_val is not None:
                valid_records.append(
                    {
                        COL_MARKET: market,
                        COL_DATE: day,
                        COL_MM_LONG: long_val,
                        COL_MM_SHORT: short_val,
                    }
                )
            else:
                has_invalid = True

        columns = [COL_MARKET, COL_DATE, COL_MM_LONG, COL_MM_SHORT]
        df = pd.DataFrame(valid_records, columns=columns)
        if not df.empty:
            identity = [COL_MARKET, COL_DATE]
            conflicts = df.groupby(identity, dropna=False)[[COL_MM_LONG, COL_MM_SHORT]].nunique(dropna=False)
            if (conflicts > 1).any().any():
                raise SourceFetchError("CFTC duplicate report terms conflict", reason_code="invalid_response")
            df = df.drop_duplicates(identity).reset_index(drop=True)
        df = df[df[COL_DATE] <= as_of].copy()
        df.attrs["acquired_at"] = acquired_at
        if has_invalid:
            raise SourceFetchError(
                "CFTC report records invalid",
                reason_code="invalid_response",
                partial_data={"raw_report": df},
            )

        provider_timeout("cftc")
        return df

    def _dispatch_cot_report(self, params: dict[str, Any]) -> dict[str, Any]:
        report_type = params.get("report_type", "disaggregated_futures")
        options = {'vintage_as_of': params['vintage_as_of']} if params.get('vintage_as_of') is not None else {}
        df = self._fetch_raw_report(report_type, lookback_weeks=params.get("lookback_weeks",52), as_of=params.get("as_of"), **options)
        return {"data": df.to_dict(orient="records")[:100],
                "acquired_at":df.attrs["acquired_at"], "available_at":df.attrs["acquired_at"],
                "coverage":{"mode":"bounded_sample", "complete":len(df)<=100,
                    "limit":100, "returned":min(len(df),100), "provider_total":len(df)}}

    def _dispatch_cot_positioning(self, params: dict[str, Any]) -> dict[str, Any]:
        if current_provider_deadline('cftc') is None:
            with provider_budget('cftc', time.monotonic() + 60):
                return self._dispatch_cot_positioning(params)
        commodities = params.get("commodities", list(COMMODITY_CODES.keys()))
        lookback_weeks = params.get("lookback_weeks", 52)

        require_current_vintage(params.get("as_of") or current_session_date(), params.get('vintage_as_of'),
                                today=current_session_date())
        results: dict[str, dict[str, Any]] = {}
        failures = {}
        try:
            options = {'vintage_as_of': params['vintage_as_of']} if params.get('vintage_as_of') is not None else {}
            df = self._fetch_raw_report("disaggregated_futures", lookback_weeks=lookback_weeks, as_of=params.get("as_of"), **options)
        except SourceFetchError as exc:
            df = exc.partial_data.get("raw_report")
            if not isinstance(df, pd.DataFrame):
                raise
            failures["cot_report"] = exc.reason_code
        now_iso = acquisition_time()
        acquired_at = df.attrs.get("acquired_at") or now_iso
        provider_timeout('cftc')
        # Validate freshness directly from the report observation dates.
        coverage = _report_freshness_scope(params.get('as_of') or current_session_date(), now_iso)
        coverage['archive_acquired_at'] = acquired_at
        expected_date = coverage['expected_observation_date']
        expected_tuesday = date.fromisoformat(expected_date)
        max_report_date = expected_tuesday + timedelta(days=1)
        max_report_date_iso = max_report_date.isoformat()
        cutoff_day = date.fromisoformat(coverage['cutoff_date'])
        release_at = _parse_iso_dt(coverage['expected_release_at'])
        acquired_dt = _parse_iso_dt(acquired_at)
        for commodity in commodities:
            provider_timeout('cftc')
            code = COMMODITY_CODES.get(commodity)
            if code is None:
                failures[commodity] = "invalid_response"
                continue

            mask = df[COL_MARKET].eq(code)
            commodity_df = df[mask].copy()

            if commodity_df.empty:
                failures[commodity] = "invalid_response"
                continue

            commodity_df["date"] = pd.to_datetime(commodity_df[COL_DATE])
            commodity_df = commodity_df[commodity_df[COL_DATE].astype(str).str[:10] <= max_report_date_iso]
            commodity_df = commodity_df.sort_values("date")
            commodity_df = commodity_df.tail(lookback_weeks)
            provider_timeout('cftc')

            if len(commodity_df) < lookback_weeks:
                failures[commodity] = "invalid_response"
                continue
            latest_obs_date = commodity_df.iloc[-1]['date'].date()
            if (cutoff_day - latest_obs_date).days > MAX_COT_AGE_DAYS:
                failures[commodity] = "invalid_response"
                continue
            if acquired_dt < release_at and latest_obs_date not in {expected_tuesday, max_report_date}:
                failures[commodity] = "invalid_response"
                continue

            commodity_df["net_spec"] = commodity_df[COL_MM_LONG].astype(
                float
            ) - commodity_df[COL_MM_SHORT].astype(float)

            latest = commodity_df.iloc[-1]
            net_position = float(latest["net_spec"])
            report_date = latest["date"].date().isoformat()

            all_nets = commodity_df["net_spec"].values
            percentile = float((all_nets < net_position).sum() / len(all_nets))

            if len(commodity_df) >= 2:
                prior = float(commodity_df.iloc[-2]["net_spec"])
                wow_change = net_position - prior
            else:
                wow_change = 0.0

            if percentile >= 0.85:
                direction_signal = "short"
            elif percentile <= 0.15:
                direction_signal = "long"
            else:
                direction_signal = "neutral"

            results[commodity] = {
                "net_position": net_position,
                "percentile": round(percentile, 4),
                "wow_change": wow_change,
                "direction_signal": direction_signal,
                "report_id": f"CFTC:{code}:{report_date}",
                "window_end": report_date,
                "observation_date": report_date,
                "lookback_observations": len(commodity_df),
                "acquired_at": acquired_at,
                "available_at": acquisition_time(),
                "availability_basis": "forward_publication_validation_time",
            }

        results['coverage'] = {**coverage, 'complete': not failures}
        provider_timeout('cftc')
        if failures:
            raise SourceFetchError("CFTC commodity coverage incomplete", reason_code="batch_failure",
                                   failed_operations=failures, partial_data=results)
        return results
