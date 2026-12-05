"""Source-native event identities for configured paper research strategies."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any

from tradingagents.strategies.execution import stable_id


ACTIVE_STRATEGY_NAMES = frozenset(
    {
        "earnings_call",
        "supply_chain",
        "govt_contracts",
        "weather_ag",
        "commodity_macro",
    }
)

_AVAILABILITY_FIELDS: dict[str, tuple[tuple[str, bool], ...]] = {
    "earnings_call": (("published_at", False),),
    "supply_chain": (("published_at", False),),
    "govt_contracts": (
        ("published_at", False),
        ("last_modified_date", True),
        ("observation_date", True),
    ),
    "weather_ag": (("available_at", False), ("window_end", True)),
    "commodity_macro": (("available_at", False), ("window_end", True)),
}


def _availability_timestamp(value: object, *, date_only: bool, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        if not date_only:
            raise ValueError(f"candidate timestamp {field} requires an aware datetime")
        return datetime.combine(value, time.max, tzinfo=timezone.utc)
    elif isinstance(value, str):
        if date_only:
            try:
                parsed_date = date.fromisoformat(value)
            except ValueError:
                parsed_date = None
            if parsed_date is not None and value == parsed_date.isoformat():
                return datetime.combine(parsed_date, time.max, tzinfo=timezone.utc)
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError(f"invalid candidate timestamp {field}") from error
    else:
        raise ValueError(f"invalid candidate timestamp {field}")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"candidate timestamp {field} requires timezone awareness")
    return parsed.astimezone(timezone.utc)


def earnings_calendar_observed_at(report_date: object, hour: object = None) -> datetime:
    """Resolve a causal UTC observation timestamp for an earnings calendar release.

    - ``"bmo"``: XNYS session open on ``report_date`` (or 09:30 ET on non-sessions).
    - ``"amc"`` / ``"dmh"`` / unknown: conservative XNYS session close on
      ``report_date`` (or 16:00 ET on non-sessions), never backdating release.
    """
    from tradingagents.strategies.orchestration.trading_calendar import (
        _ET,
        is_session,
        session_close,
        session_open,
    )

    if isinstance(report_date, date) and not isinstance(report_date, datetime):
        day = report_date
    elif isinstance(report_date, str):
        stripped = report_date.strip()
        day = date.fromisoformat(stripped)
        if stripped != day.isoformat():
            raise ValueError("invalid earnings report_date")
    else:
        raise ValueError("invalid earnings report_date")

    code = str(hour or "").strip().lower()
    if is_session(day):
        if code == "bmo":
            return session_open(day).astimezone(timezone.utc)
        return session_close(day).astimezone(timezone.utc)
    local_time = time(9, 30) if code == "bmo" else time(16, 0)
    return datetime.combine(day, local_time, tzinfo=_ET).astimezone(timezone.utc)


def canonical_observation_time(strategy: str, metadata: dict[str, Any]) -> datetime:
    """Resolve when source evidence became available without using economic dates."""
    values: list[datetime] = []
    if metadata.get("observed_at") not in (None, ""):
        values.append(
            _availability_timestamp(
                metadata["observed_at"], date_only=False, field="observed_at"
            )
        )
    for field, date_only in _AVAILABILITY_FIELDS.get(strategy, ()):
        if metadata.get(field) not in (None, ""):
            values.append(
                _availability_timestamp(
                    metadata[field], date_only=date_only, field=field
                )
            )
    if strategy == "earnings_call" and metadata.get("report_date") not in (None, ""):
        values.append(
            earnings_calendar_observed_at(metadata["report_date"], metadata.get("hour"))
        )
    if not values:
        raise ValueError(f"{strategy} candidate lacks recognized observation time")
    return max(values)


def _present(value: object) -> bool:
    return value not in (None, "", [], {})


def _required(metadata: dict[str, Any], key: str, strategy: str) -> object:
    value = metadata.get(key)
    if not _present(value):
        raise ValueError(f"{strategy} candidate lacks source identity field {key}")
    return value


def canonical_event_key(
    strategy: str,
    ticker: str,
    metadata: dict[str, Any],
    reference_session: date,
) -> str:
    """Build an immutable source-family key; never use score, LLM, or screen date."""
    if not strategy or not ticker or not isinstance(reference_session, date):
        raise ValueError("candidate source identity context is incomplete")
    family: str
    payload: object

    if strategy == "earnings_call":
        family = "fiscal_period"
        payload = {
            "year": _required(metadata, "year", strategy),
            "quarter": _required(metadata, "quarter", strategy),
        }
    elif strategy == "supply_chain":
        family = "news_article"
        locator = metadata.get("article_id") or metadata.get("url")
        if not _present(locator):
            locator = {
                "source": _required(metadata, "source", strategy),
                "headline": _required(metadata, "headline", strategy),
                "published_at": _required(metadata, "published_at", strategy),
            }
        payload = locator
    elif strategy == "govt_contracts":
        source = _required(metadata, "source", strategy)
        if source == "usaspending":
            family = "federal_award"
            payload = metadata.get("award_key") or _required(metadata, "award_id", strategy)
        elif source == "momentum_fallback":
            family = "daily_contract_proxy_state"
            payload = {
                "observation_date": _required(metadata, "observation_date", strategy),
                "contractor": _required(metadata, "contractor", strategy),
            }
        else:
            raise ValueError("govt_contracts candidate lacks source identity")
    elif strategy == "weather_ag":
        family = "weather_observation_window"
        payload = {
            "source_observation_ids": sorted(
                str(item)
                for item in _required(metadata, "source_observation_ids", strategy)
            ),
            "window_end": _required(metadata, "window_end", strategy),
            "commodity": _required(metadata, "commodity", strategy),
        }
    elif strategy == "commodity_macro":
        family = "commodity_report_state"
        payload = {
            "report_id": _required(metadata, "report_id", strategy),
            "window_end": _required(metadata, "window_end", strategy),
            "commodity": _required(metadata, "commodity", strategy),
        }
    else:
        raise ValueError(f"{strategy} candidate lacks a source identity family")

    return stable_id("event_key", strategy, family, ticker, payload)
