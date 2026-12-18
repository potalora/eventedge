"""USDA NASS QuickStats data source.

Provides weekly crop condition ratings (Excellent/Good/Fair/Poor/Very Poor)
for corn, soybeans, and wheat across key agricultural states.

API docs: https://quickstats.nass.usda.gov/api/
Rate limits: 50,000 records per request. No explicit throttle.
"""
from __future__ import annotations

from contextlib import nullcontext
import json
import logging
import os
import time
from datetime import date as calendar_date
from typing import Any

from .evidence import current_session_date, require_current_vintage, acquisition_time
from .request_policy import (
    current_provider_deadline,
    provider_budget,
    provider_request,
    read_bounded_response,
)
from .fetch_errors import SourceFetchError, source_text, source_date

logger = logging.getLogger(__name__)

BASE_URL = "https://quickstats.nass.usda.gov/api/api_GET/"

# Key agricultural states (Corn Belt + Plains)
AG_STATES = "IA,IL,KS,NE,MN,IN,OH,SD,ND,MO"

# Declared strategy comparison universes, anchored to NASS selected-state
# condition tables. These conservative common reporting intervals are strategy
# policy, not a promise of exact first/last publication dates by NASS.
WHEAT_CLASS_STATES = {
    "WINTER": ["IL", "IN", "KS", "MO", "ND", "NE", "OH", "SD"],
    "SPRING, (EXCL DURUM)": ["MN", "ND", "SD"],
    "SPRING, DURUM": ["ND"],
}
MAX_CONDITION_LAG_DAYS = 14


class ConditionObservations(list):
    """List-compatible observations with explicit serializable survey scope."""
    def __init__(self, rows, coverage):
        super().__init__(rows)
        self.coverage = coverage


def condition_scope(commodity: str, as_of: str) -> dict:
    """Return the class/state comparison scope and appropriate reporting year.

    Winter wheat's November observations belong to the following harvest year.
    We deliberately compare only common survey periods, avoiding pretending
    harvested crops' last summer condition is a current weekly observation.
    """
    commodity = commodity.upper()
    day = calendar_date.fromisoformat(as_of)
    month_day = (day.month, day.day)
    wheat = commodity == "WHEAT"
    classes = WHEAT_CLASS_STATES if wheat else {"ALL CLASSES":AG_STATES.split(",")}
    active = []
    for crop_class in classes:
        if crop_class == "WINTER":
            in_season = (4,15) <= month_day <= (6,30) or (11,15) <= month_day <= (11,30)
        elif crop_class.startswith("SPRING"):
            in_season = (6,15) <= month_day <= (8,15)
        else:
            in_season = (6,15) <= month_day <= (10,15)
        if in_season:
            active.append(crop_class)
    return {"commodity":commodity, "reporting_year":day.year + int(wheat and day.month >= 11),
            "class_states":{key:list(value) for key,value in classes.items()},
            "active_classes":active, "as_of":as_of,
            "season_policy":"conservative_common_comparison_periods_v1",
            "inactive_reason":"outside_declared_comparison_season" if not active else None,
            "max_observation_lag_days":MAX_CONDITION_LAG_DAYS}


# Condition rating categories in NASS data
CONDITION_CATEGORIES = {
    "PCT EXCELLENT": "excellent_pct",
    "PCT GOOD": "good_pct",
    "PCT FAIR": "fair_pct",
    "PCT POOR": "poor_pct",
    "PCT VERY POOR": "very_poor_pct",
}


def validated_condition_observations(weeks: Any) -> tuple[Any, dict]:
    """Return newest observed week and region/class G+E values (None if invalid).

    Shared by the screen and LLM prompt so neither can impute zero or substitute
    an older week when the newest observation is invalid.
    """
    from datetime import date

    observations = {}
    if not isinstance(weeks, list):
        return None, observations
    for row in weeks:
        try:
            week = date.fromisoformat(row["week_ending"])
            state = row["state"]
            crop_class = row.get("crop_class", "ALL CLASSES")
            if not all(isinstance(value, str) and value.strip() for value in (state, crop_class)):
                continue
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        key = (week, state, crop_class)
        value = None
        try:
            good = float(row["good_pct"])
            excellent = float(row["excellent_pct"])
            if row.get("condition_valid") is not False and (
                0 <= good <= 100 and 0 <= excellent <= 100
                and good + excellent <= 100
            ):
                value = good + excellent
        except (KeyError, TypeError, ValueError):
            pass
        if key in observations and observations[key] != value:
            value = None
        observations[key] = value
    latest = max((key[0] for key in observations), default=None)
    return latest, observations


class USDASource:
    """Data source backed by USDA NASS QuickStats API."""

    name: str = "usda"
    requires_api_key: bool = True

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key or os.environ.get("USDA_NASS_API_KEY", "")

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        method = params.get("method", "crop_progress")
        dispatch = {
            "crop_progress": self._dispatch_crop_progress,
        }
        handler = dispatch.get(method)
        if handler is None:
            return {"error": f"Unknown method '{method}'"}
        try:
            return handler(params)
        except SourceFetchError as exc:
            return {**exc.partial_data, "error": str(exc)}
        except Exception:
            logger.error("USDASource.fetch(%s) failed", method)
            return {"error": f"{method} fetch failed"}

    def is_available(self) -> bool:
        return bool(self._api_key)

    def fetch_crop_progress(
        self,
        commodity: str,
        year: int,
        states: str | None = None,
        *, as_of: str | None = None, vintage_as_of: str | None = None,
    ) -> list[dict]:
        """Fetch weekly crop condition ratings from NASS.

        Args:
            commodity: CORN, SOYBEANS, or WHEAT.
            year: NASS reporting year (winter wheat can begin in the prior year).
            states: Comma-separated state alpha codes (default: AG_STATES).

        Returns:
            List of weekly snapshots with condition percentages per state.
            Each dict has: week_ending, commodity, state, excellent_pct,
            good_pct, fair_pct, poor_pct, very_poor_pct.
        """
        as_of = as_of or current_session_date()
        require_current_vintage(as_of, vintage_as_of, today=current_session_date())
        if not self._api_key:
            raise SourceFetchError("USDA access missing", reason_code="provider_error")

        scope = condition_scope(commodity, as_of)
        default_states = ",".join(sorted({state for values in scope["class_states"].values() for state in values}))
        requested_states = sorted({
            state.strip().upper()
            for state in (states or default_states).split(",") if state.strip()
        })

        params = {
            "key": self._api_key,
            "commodity_desc": commodity.upper(),
            "statisticcat_desc": "CONDITION",
            "agg_level_desc": "STATE",
            "freq_desc": "WEEKLY",
            "year": str(year),
            "state_alpha": requested_states,
            "format": "JSON",
        }

        budget_ctx = (
            provider_budget("usda", time.monotonic() + 60)
            if current_provider_deadline("usda") is None
            else nullcontext()
        )
        with budget_ctx:
            body_chunks: list[bytes] = []

            def _read_body(resp: Any) -> None:
                body_chunks[:] = [
                    read_bounded_response(resp, provider="usda", max_bytes=8 * 1024 * 1024)
                ]

            response = provider_request(
                "usda", "GET", BASE_URL, operation="crop_condition",
                response_validator=_read_body,
                params=params, timeout=15, stream=True,
            )
            try:
                raw = (
                    body_chunks[0]
                    if body_chunks
                    else read_bounded_response(response, provider="usda", max_bytes=8 * 1024 * 1024)
                )
                data = json.loads(raw)
                if not isinstance(data, dict) or not isinstance(data.get("data"), list) or not all(isinstance(row, dict) for row in data["data"]):
                    raise ValueError("invalid crop schema")
            except SourceFetchError:
                raise
            except Exception:
                raise SourceFetchError("USDA crop response invalid", reason_code="invalid_response") from None
            finally:
                response.close()

        # Keep wheat classes separate while pivoting condition categories.
        grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
        invalid_groups: set[tuple[str, str, str]] = set()
        invalid_records = False
        acquired_at = acquisition_time()
        for record in data.get("data", []):
            if not isinstance(record, dict):
                continue
            week = record.get("week_ending", "")
            state = record.get("state_alpha", "")
            crop_class = record.get("class_desc", "ALL CLASSES")
            unit = record.get("unit_desc", "")
            # NASS labels fall winter-wheat observations with the following
            # reporting year. Keep their actual dates and crop classes intact.
            reporting_year = record.get("year")
            year_matches = (
                (type(reporting_year) is int and reporting_year == year)
                or (isinstance(reporting_year, str) and reporting_year == str(year))
            ) if "year" in record else (isinstance(week, str) and week.startswith(f"{year}-"))
            observation_year_matches = isinstance(week, str) and (
                week.startswith(f"{year}-")
                or (commodity.upper() == "WHEAT" and crop_class == "WINTER"
                    and "year" in record and year_matches
                    and week.startswith(f"{year - 1}-"))
            )
            if (not source_date(week) or not all(source_text(value) for value in (state, crop_class, unit))
                    or state not in requested_states or not year_matches or not observation_year_matches):
                invalid_records = True
                continue
            if week[:10] > as_of:
                continue
            field = CONDITION_CATEGORIES.get(unit)
            if not field:
                invalid_records = True
                continue
            key = (week, state, crop_class)
            if key not in grouped:
                grouped[key] = {
                    "week_ending": week,
                    "commodity": commodity.upper(),
                    "crop_class": crop_class,
                    "state": state,
                    "observation_date": week,
                    "acquired_at": acquired_at,
                    "available_at": acquired_at,
                    "availability_basis": "current_acquisition_no_historical_vintage",
                }
            try:
                value = int(record.get("Value", "").strip())
                if not 0 <= value <= 100:
                    raise ValueError("condition percentage outside range")
            except (ValueError, AttributeError):
                invalid_groups.add(key)
                continue
            if field in grouped[key] and grouped[key][field] != value:
                invalid_groups.add(key)
            grouped[key][field] = value

        # Preserve invalid dates without numerical values: dropping the newest
        # week would let downstream consumers silently reuse an older decline.
        observations = []
        for key, row in grouped.items():
            if (
                key in invalid_groups
                or "good_pct" not in row or "excellent_pct" not in row
                or row["good_pct"] + row["excellent_pct"] > 100
            ):
                row = {
                    field: row[field]
                    for field in ("week_ending", "commodity", "crop_class", "state")
                }
                row["condition_valid"] = False
                invalid_records = True
            observations.append(row)
        weeks = sorted(
            observations,
            key=lambda row: (row["week_ending"], row["state"], row["crop_class"]),
        )
        # Explicit custom state queries remain available for research. Defaults
        # bind native wheat classes to their distinct declared reporting states.
        class_states = scope["class_states"] if states is None else {
            crop_class:requested_states for crop_class in sorted({row["crop_class"] for row in weeks})
        }
        active_classes = scope["active_classes"] if year == scope["reporting_year"] else []
        coverage = {**scope, "active_classes":active_classes, "classes":{}, "complete":True,
                    "requested_states":requested_states, "scope_mode":"declared_survey" if states is None else "explicit_states",
                    "requested_reporting_year":year}
        for crop_class, required in class_states.items():
            latest = {state:max((row["week_ending"] for row in weeks if row["state"]==state and row["crop_class"]==crop_class), default=None)
                      for state in required}
            active = crop_class in active_classes or (states is not None and bool(active_classes))
            missing_states = sorted(state for state,week in latest.items() if week is None)
            stale_states = sorted(state for state,week in latest.items() if week and active
                and (calendar_date.fromisoformat(as_of)-calendar_date.fromisoformat(week[:10])).days > MAX_CONDITION_LAG_DAYS)
            newest = max((week for week in latest.values() if week), default=None)
            missing_latest = sorted(state for state,week in latest.items() if active and week != newest)
            complete = not (missing_states or stale_states or missing_latest) if active else True
            coverage["classes"][crop_class] = {"required_states":required, "active":active,
                "latest_by_state":latest, "missing_states":missing_states, "stale_states":stale_states,
                "missing_latest_states":missing_latest, "observation_date":newest, "complete":complete,
                "inactive_reason":None if active else "outside_declared_comparison_season"}
            coverage["complete"] = coverage["complete"] and complete
        for row in weeks:
            row["survey_active"] = coverage["classes"].get(row["crop_class"], {}).get("active",False)
            row["survey_as_of"] = as_of
        weeks = ConditionObservations(weeks,coverage)
        required_now = {state for info in coverage["classes"].values() if info["active"] for state in info["required_states"]}
        # An empty custom response must not erase the explicitly requested
        # geography during an active comparison season.
        if states is not None and active_classes:
            required_now.update(requested_states)
        missing = required_now - {row["state"] for row in weeks}
        if missing:
            raise SourceFetchError("USDA requested state observations unavailable", reason_code="invalid_response",
                partial_data={"crop_progress":{commodity.upper():weeks},
                              "coverage":{**coverage, "complete":False, "missing_states":sorted(missing)}})
        if not coverage["complete"]:
            raise SourceFetchError("USDA class/state/current-week coverage incomplete", reason_code="invalid_response",
                partial_data={"crop_progress":{commodity.upper():weeks}, "coverage":coverage})
        if invalid_records:
            # Invalid latest-week markers prevent older valid rows masquerading
            # as a current comparison. They carry no numerical observations.
            raise SourceFetchError("USDA crop records invalid", reason_code="invalid_response",
                                   partial_data={"crop_progress": {commodity.upper(): weeks}, "coverage":{**coverage,"complete":False}})
        return weeks

    def _dispatch_crop_progress(self, params: dict[str, Any]) -> dict[str, Any]:
        commodity = params.get("commodity", "CORN")
        as_of = params.get("as_of") or current_session_date()
        raw_year = params.get("year")
        year = None if raw_year in (None, "") else raw_year
        if year is None:
            try:
                year = condition_scope(commodity, as_of)["reporting_year"]
            except (TypeError, ValueError):
                raise SourceFetchError("USDA date invalid", reason_code="invalid_response") from None
        states = params.get("states")
        weeks = self.fetch_crop_progress(
            commodity, year, states, as_of=as_of, vintage_as_of=params.get("vintage_as_of")
        )
        return {"weeks": weeks, "count": len(weeks), "coverage": weeks.coverage}
