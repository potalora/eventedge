"""Weather/Agriculture strategy — trades ag instruments on supply disruption signals.

Academic basis: "USDA Reports Affect the Stock Market, Too" (2024,
J. Commodity Markets) and Energy Economics (2021) showing temperature
anomalies significantly affect ag futures returns. Weather explains
~33% of crop yield variability.

Signal logic:
1. Gather data from NOAA (weather), USDA (crop conditions), Drought Monitor.
2. Rule-based gate: is anything interesting happening?
3. If yes, bundle all raw ag data into metadata and delegate to LLM for scoring.
4. Year-round operation with seasonal ticker filtering.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
import math
from typing import Any

import pandas as pd

from .admission import admit_candidates
from .base import Candidate

logger = logging.getLogger(__name__)

# Full agricultural ticker universe (ETFs + stocks)
AG_TICKERS_FULL = {
    # ETFs — direct commodity exposure
    "dba": "DBA",  # Invesco DB Agriculture Fund
    "weat": "WEAT",  # Teucrium Wheat Fund
    "corn": "CORN",  # Teucrium Corn Fund
    "moo": "MOO",  # VanEck Agribusiness ETF
    "soyb": "SOYB",  # Teucrium Soybean Fund
    # Stocks — agribusiness companies
    "adm": "ADM",  # Archer-Daniels-Midland
    "bg": "BG",  # Bunge Global
    "ctva": "CTVA",  # Corteva Agriscience
    "de": "DE",  # Deere & Company
    "fmc": "FMC",  # FMC Corporation
    # Food/beverage — weather-sensitive demand
    "pep": "PEP",  # PepsiCo
    "ko": "KO",  # Coca-Cola
    "gis": "GIS",  # General Mills
    "mdlz": "MDLZ",  # Mondelez International
    # Fertilizer/crop chemicals — input cost sensitivity
    "mos": "MOS",  # Mosaic Company
    "ntr": "NTR",  # Nutrien
}

# Winter subset (Oct-Mar): skip corn/soy-specific + seasonal-only instruments
AG_TICKERS_WINTER = {"weat", "dba", "moo", "adm", "bg", "pep", "ko", "gis", "mdlz"}


class WeatherAgStrategy:
    """Trade agricultural instruments based on multi-source supply disruption signals."""

    name = "weather_ag"
    track = "paper_trade"
    data_sources = ["yfinance", "noaa", "usda", "drought_monitor"]

    def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
        from tradingagents.strategies.config import HORIZON_PARAMS

        hp = HORIZON_PARAMS.get(horizon, HORIZON_PARAMS["30d"])
        return {
            "lookback_days": 21,
            "hold_days": hp["hold_days_default"],
            "heat_stress_threshold": 2,
            "precip_deficit_threshold": -10,
            "drought_min_score": 0.3,
            "crop_decline_threshold": 1,
        }

    def screen(self, data: dict, date: str, params: dict) -> list[Candidate]:
        """Screen for agricultural opportunities using multi-source disruption signals."""
        prices = data.get("yfinance", {}).get("prices", {})
        lookback = params.get("lookback_days", 21)
        heat_threshold = params.get("heat_stress_threshold", 5)
        precip_threshold = params.get("precip_deficit_threshold", -25)
        drought_min = params.get("drought_min_score", 1.0)
        crop_decline_min = params.get("crop_decline_threshold", 2)

        try:
            current_month = pd.Timestamp(date).month
        except ValueError:
            return []

        # Determine season and eligible tickers
        is_growing_season = 4 <= current_month <= 9
        if is_growing_season:
            eligible_tickers = AG_TICKERS_FULL
        else:
            eligible_tickers = {
                k: v for k, v in AG_TICKERS_FULL.items() if k in AG_TICKERS_WINTER
            }

        # --- Gather ag context from all sources ---
        noaa_data = data.get("noaa", {})
        drought_data = data.get("drought_monitor", {})
        usda_data = data.get("usda", {})
        if isinstance(usda_data, dict):
            usda_data = dict(usda_data)
            usda_data["crop_progress"] = {
                crop: [row for row in weeks if isinstance(row, dict) and str(row.get("week_ending", ""))[:10] <= date]
                for crop, weeks in usda_data.get("crop_progress", {}).items() if isinstance(weeks, list)
            }
        noaa_off_season_skipped = (
            isinstance(noaa_data, dict)
            and bool(noaa_data.get("off_season_skipped"))
            and "error" not in noaa_data
        )
        if is_growing_season:
            noaa_ok = (
                isinstance(noaa_data, dict)
                and bool(noaa_data)
                and "error" not in noaa_data
                and not noaa_off_season_skipped
                and noaa_data.get("coverage", {}).get("complete", True) is not False
            )
        else:
            # Oct-Mar off-season: NOAA is intentionally skipped by NOAAYearlySource
            noaa_ok = (
                isinstance(noaa_data, dict)
                and "error" not in noaa_data
                and (
                    noaa_off_season_skipped
                    or (
                        bool(noaa_data)
                        and noaa_data.get("coverage", {}).get("complete", True) is not False
                    )
                )
            )
        drought_ok = (
            isinstance(drought_data, dict)
            and bool(drought_data)
            and "error" not in drought_data
            and bool(drought_data.get("states"))
            and drought_data.get("coverage", {}).get("complete", True) is not False
        )
        usda_ok = (
            isinstance(usda_data, dict)
            and bool(usda_data)
            and "error" not in usda_data
            and bool(usda_data.get("crop_progress"))
            and usda_data.get("coverage", {}).get("complete", True) is not False
        )
        complete_environment = noaa_ok and drought_ok and usda_ok

        # --- Gate check: is anything interesting happening? ---
        gate_triggered = False
        gate_reasons = []

        # Drought gate
        drought_score = None
        if isinstance(drought_data, dict):
            drought_score = drought_data.get("composite_score")
        if drought_score is not None and "error" not in drought_data and drought_score >= drought_min:
            gate_triggered = True
            gate_reasons.append(f"drought={drought_score:.1f}")

        # USDA crop condition gate (week-over-week decline in Good+Excellent)
        crop_decline = self._check_crop_decline(usda_data)
        if crop_decline > crop_decline_min:
            gate_triggered = True
            gate_reasons.append(f"crop_decline={crop_decline}pp")

        # NOAA weather gate (growing season only)
        if (
            is_growing_season
            and noaa_data
            and "error" not in noaa_data
            and not noaa_off_season_skipped
        ):
            heat_days = noaa_data.get("heat_stress_days")
            precip_deficit = noaa_data.get("precip_deficit_pct")
            frost_events = noaa_data.get("frost_events")
            if heat_days is not None and heat_days >= heat_threshold:
                gate_triggered = True
                gate_reasons.append(f"heat={heat_days}d")
            if precip_deficit is not None and precip_deficit < precip_threshold:
                gate_triggered = True
                gate_reasons.append(f"precip={precip_deficit:.0f}%")
            if frost_events is not None and frost_events > 0:
                gate_triggered = True
                gate_reasons.append(f"frost={frost_events}")

        # Momentum gate: any ag ticker trailing return > 2%
        ag_returns: list[tuple[str, str, float, str]] = []
        if lookback >= 1:
            for name, ticker in eligible_tickers.items():
                df = prices.get(ticker)
                if df is None or df.empty or "Close" not in df.columns:
                    continue
                df = df.loc[:date]
                if len(df) < lookback:
                    continue
                close = df["Close"]
                try:
                    latest_close = float(close.iloc[-1])
                    prior_close = float(close.iloc[-lookback])
                except (TypeError, ValueError):
                    continue
                if (
                    not math.isfinite(latest_close)
                    or not math.isfinite(prior_close)
                    or latest_close <= 0.0
                    or prior_close <= 0.0
                ):
                    continue
                trailing_return = (latest_close / prior_close) - 1.0
                if not math.isfinite(trailing_return):
                    continue
                observation = df.index[-1]
                window_end = (
                    observation.date().isoformat()
                    if hasattr(observation, "date")
                    else str(observation)
                )
                ag_returns.append((name, ticker, trailing_return, window_end))

        if not gate_triggered or not ag_returns:
            return []

        logger.info("Ag gate triggered: %s", ", ".join(gate_reasons))

        # --- Build candidates with LLM metadata ---
        ag_returns.sort(key=lambda x: x[2], reverse=True)

        # Bundle all raw ag data for LLM analysis
        ag_context = {
            "drought_score": drought_score,
            "drought_states": drought_data.get("states", {})
            if isinstance(drought_data, dict)
            else {},
            "noaa_data": {k: v for k, v in noaa_data.items() if k != "error"}
            if noaa_data
            else {},
            "noaa_off_season_skipped": noaa_off_season_skipped,
            "usda_data": usda_data if usda_data else {},
            "is_growing_season": is_growing_season,
            "gate_reasons": gate_reasons,
        }

        candidates = []
        for name, ticker, ret, window_end in ag_returns:
            source_ids: list[str] = []
            source_dates: list[str] = []
            if isinstance(noaa_data, Mapping):
                for key in ("observation_date", "start_date", "end_date"):
                    if noaa_data.get(key):
                        source_ids.append(f"NOAA:{key}:{noaa_data[key]}")
                        source_dates.append(str(noaa_data[key]))
            crop_progress = (
                usda_data.get("crop_progress", {})
                if isinstance(usda_data, Mapping)
                else {}
            )
            if isinstance(crop_progress, Mapping):
                for crop, weeks in sorted(crop_progress.items()):
                    if (
                        isinstance(weeks, list)
                        and weeks
                        and isinstance(weeks[-1], Mapping)
                        and weeks[-1].get("week_ending")
                    ):
                        source_ids.append(f"USDA:{crop}:{weeks[-1]['week_ending']}")
                        source_dates.append(str(weeks[-1]["week_ending"]))
            if isinstance(drought_data, Mapping):
                for key in ("report_date", "week_ending", "valid_start", "date"):
                    if drought_data.get(key):
                        source_ids.append(f"DROUGHT:{key}:{drought_data[key]}")
                        source_dates.append(str(drought_data[key]))
                states = drought_data.get("states")
                if isinstance(states, Mapping):
                    for state_code, state_val in sorted(states.items()):
                        if isinstance(state_val, Mapping) and state_val.get("observation_date"):
                            obs_date = str(state_val["observation_date"])
                            source_ids.append(f"DROUGHT:{state_code}:{obs_date}")
                            source_dates.append(obs_date)
            parsed_dates = [
                pd.Timestamp(value).date()
                for value in source_dates
                if not pd.isna(pd.to_datetime(value, errors="coerce"))
            ]
            if not source_ids:
                source_ids.append(f"YFINANCE:{ticker}:{window_end}")
            if not parsed_dates:
                fallback_parsed = pd.to_datetime(window_end, errors="coerce")
                parsed_dates = [
                    fallback_parsed.date()
                    if not pd.isna(fallback_parsed)
                    else pd.Timestamp(date).date()
                ]
            event_window_end = max(parsed_dates).isoformat()
            candidates.append(
                Candidate(
                    ticker=ticker,
                    date=date,
                    direction="long",
                    score=0.5,  # LLM will adjust
                    raw_signal_score=0.5,
                    journal_only=not complete_environment,
                    metadata={
                        **({"non_actionable_reason": "incomplete_environmental_inputs"} if not complete_environment else {}),
                        "commodity": name,
                        "trailing_return": round(ret, 4),
                        "needs_llm_analysis": True,
                        "analysis_type": "ag_weather",
                        "hold_days": params.get("hold_days", 25),
                        **({"available_at": max(str(source["available_at"]) for source in (noaa_data, drought_data, usda_data) if source.get("available_at"))} if any(source.get("available_at") for source in (noaa_data, drought_data, usda_data)) else {}),
                        "source_observation_ids": sorted(set(source_ids)),
                        "window_end": event_window_end,
                        **ag_context,
                    },
                )
            )

        return admit_candidates(
            self.name,
            candidates,
            budget=params.get("analysis_budget", 3),
            rank_key=lambda candidate: (-candidate.metadata["trailing_return"], candidate.ticker),
            policy="trailing_return_desc_ticker_source_identity_v1",
            prior_event_keys=params.get("prior_event_keys"),
            blocked_tickers=params.get("blocked_tickers"),
            excluded_tickers=params.get("excluded_tickers"),
        )

    def check_exit(
        self,
        ticker: str,
        entry_price: float,
        current_price: float,
        holding_days: int,
        params: dict,
        data: dict,
        direction: str = "long",
    ) -> tuple[bool, str]:
        """Exit on hold period."""
        hold_days = params.get("hold_days", 25)
        if holding_days >= hold_days:
            return True, "hold_period"
        return False, ""

    @staticmethod
    def _check_crop_decline(usda_data: dict) -> float:
        """Check for week-over-week Good+Excellent decline across commodities.

        Returns the maximum decline in percentage points across all commodities.
        """
        if not usda_data:
            return 0.0

        crop_progress = usda_data.get("crop_progress", {})
        if not crop_progress:
            return 0.0

        from datetime import timedelta

        from tradingagents.strategies.data_sources.usda_source import (
            validated_condition_observations,
        )

        max_decline = 0.0
        for weeks in crop_progress.values():
            weeks = [row for row in weeks if isinstance(row, dict) and row.get("survey_active") is not False]
            latest, observations = validated_condition_observations(weeks)
            if latest is None:
                continue
            previous = latest - timedelta(days=7)
            for (week, state, crop_class), value in observations.items():
                prior = observations.get((previous, state, crop_class))
                if week == latest and value is not None and prior is not None:
                    max_decline = max(max_decline, prior - value)
        return max_decline
