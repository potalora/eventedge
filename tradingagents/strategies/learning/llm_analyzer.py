"""Thread-safe LLM signal analyzer for active paper-trade strategies.

Thesis analyzers (earnings_call, supply_chain) default to gemini-4-neon (high effort);
bounded analyzers (commodity_macro, weather_ag) default to gemini-4-hydrogen (high effort).

Every analysis call returns an immutable ``AnalysisResult`` with zero instance
attribute mutation, allowing one shared ``LLMAnalyzer`` across parallel threads.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import threading
from types import MappingProxyType
from typing import Any, Mapping

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AnalysisResult:
    """Immutable per-call analysis output and provenance (zero shared mutation)."""

    payload: dict[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    failure: str = ""
    transport_failure: Mapping[str, Any] | None = None
    research_request: Mapping[str, Any] | None = None
    raw_text: str | None = None


def _parse_json_response(text: str) -> dict[str, Any]:
    """Extract JSON from an LLM response, handling markdown fences and truncation."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        lines = [line for line in lines if not line.strip().startswith("```")]
        text = "\n".join(lines)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    if start >= 0:
        candidate = text[start:]
        try:
            parsed = json.loads(candidate)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            pass
        for suffix in ["}", "]}", '"}', '"]}', '"]}}']:
            try:
                parsed = json.loads(candidate + suffix)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                continue

    logger.warning("Failed to parse LLM JSON response: %s", text[:200])
    return {}


_DEFAULT_PROMPTS: dict[str, str] = {
    "earnings_call": """You are analyzing earnings news coverage and market reaction.
Assess sentiment and identify surprises from news articles about the earnings event.
Return ONLY compact JSON. No explanation outside JSON.
Keys: direction ("long"/"short"/"neutral"), conviction (0.0-1.0),
tone_assessment (1 sentence), guidance_changes (list of strings, max 2 items), red_flags (list of strings, max 2 items), rationale (1 sentence).
Keep ALL string values under 100 characters.""",
    "supply_chain": """You are analyzing a supply chain disruption for trading signals.
Return ONLY compact JSON. No explanation outside JSON.
Keys: direction ("long"/"short"/"neutral"), conviction (0.0-1.0),
primary_impact (1 sentence), secondary_impacts (max 3 items, each {ticker, relationship, estimated_impact}),
duration_estimate (string), rationale (1 sentence).
Keep ALL string values under 80 characters.""",
    "ag_weather": """You are analyzing agricultural supply disruption risk.
Assess whether weather, drought, and crop condition data support a long position
in agricultural instruments. Consider:
1. Are conditions actually damaging crops, or just concerning?
2. Has the market already priced in the disruption (check momentum)?
3. Is this ticker directly exposed to the affected commodities?
Return ONLY compact JSON. No explanation outside JSON.
Keys: direction ("long"/"neutral"), score (0.0-1.0), reasoning (1-2 sentences).
Keep ALL string values under 100 characters.""",
    "commodity_macro": """You are analyzing commodity positioning and macro data
for a non-agricultural commodity trade signal.
Assess whether CFTC COT positioning extremes, macro regime, and catalysts
support the proposed direction. Consider:
1. Is speculative positioning truly extreme, or could it extend further?
2. Does the macro regime (real rates, CPI, VIX) support or contradict?
3. Are there regulatory or supply chain catalysts that could accelerate the move?
Return ONLY compact JSON. No explanation outside JSON.
Keys: direction ("long"/"short"/"neutral"), score (0.0-1.0), reasoning (1-2 sentences).
Keep ALL string values under 100 characters.""",
}


class LLMAnalyzer:
    """Thread-safe Gemini signal analyzer returning immutable ``AnalysisResult`` values."""

    def __init__(self, config: Any = None) -> None:
        self.config = config
        if config is None:
            self._model_name = "gemini-4-hydrogen"
            self._effort = "high"
            self._thesis_model = "gemini-4-neon"
            self._thesis_effort = "high"
            self._temperature = 0.0
        elif isinstance(config, Mapping):
            ar = config.get("autoresearch", config)
            self._model_name = str(
                ar.get("bounded_model") or ar.get("autoresearch_model", "gemini-4-hydrogen")
            )
            self._effort = str(ar.get("bounded_effort") or ar.get("llm_effort", "high"))
            self._thesis_model = str(
                ar.get("thesis_model", ar.get("autoresearch_model", "gemini-4-neon"))
            )
            self._thesis_effort = str(
                ar.get("thesis_effort", ar.get("llm_effort", "high"))
            )
            self._temperature = float(ar.get("llm_temperature", 0.0))
        else:
            self._model_name = str(config.bounded_model)
            self._effort = str(config.bounded_effort)
            self._thesis_model = str(config.thesis_model)
            self._thesis_effort = str(config.thesis_effort)
            self._temperature = 0.0
        self._client = None
        self._client_lock = threading.Lock()

    def get_prompt(self, strategy_name: str) -> str:
        """Return the system prompt for an active strategy."""
        alias = {"weather_ag": "ag_weather", "ag_weather": "weather_ag"}.get(strategy_name)
        return _DEFAULT_PROMPTS.get(strategy_name, _DEFAULT_PROMPTS.get(alias or "", ""))

    def _get_client(self):
        """Thread-safe lazy-init of the immutable Gemini 4 client."""
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is None:
                try:
                    from tradingagents.strategies.llm_utils import (
                        GeminiClient,
                        model_provider,
                    )

                    model_provider(self._model_name)
                    self._client = GeminiClient.from_env()
                except Exception:
                    logger.error("Failed to create Gemini LLM client", exc_info=True)
                    return None
            return self._client

    @staticmethod
    def _regime_suffix(regime_context: dict | None) -> str:
        """Build a regime context appendix for LLM prompts."""
        if not regime_context:
            return ""
        overall = regime_context.get("overall_regime", "unknown")
        vix = regime_context.get("vix_level", "?")
        vix_r = regime_context.get("vix_regime", "unknown")
        credit = regime_context.get("credit_spread_bps", "?")
        credit_r = regime_context.get("credit_regime", "unknown")
        return (
            f"\n\nCurrent market regime: {overall}. "
            f"VIX: {vix} ({vix_r}), credit spreads: {credit}bps ({credit_r}). "
            f"Factor regime into your conviction level."
        )

    def _call_llm(
        self, system: str, user: str, max_tokens: int = 4096, *, role: str = "thesis"
    ) -> AnalysisResult:
        """Make one thread-safe Gemini call and return an immutable ``AnalysisResult``."""
        from tradingagents.strategies.llm_utils import (
            call_analysis_model,
            current_response_memo,
            model_provider,
            request_receipt,
        )
        from tradingagents.strategies.runtime_deadline import (
            ModelDeadlineExceeded,
            ModelTransportError,
            model_timeout,
            validate_error_metadata,
        )

        model = self._model_name if role == "bounded" else self._thesis_model
        effort = self._effort if role == "bounded" else self._thesis_effort
        receipt = MappingProxyType(
            request_receipt(
                model=model,
                role=role,
                effort=effort,
                max_tokens=max_tokens,
                temperature=self._temperature,
                system=system,
                prompt=user,
            )
        )
        provenance: dict[str, Any] = {
            "configured_model": model,
            "returned_model": None,
            "returned_revision": None,
            "identity_status": "unpinned",
            "response_id": None,
            "reasoning_effort": effort,
            "role": role,
        }
        try:
            model_timeout()
            model_provider(model)
            client = self._get_client()
            if client is None:
                return AnalysisResult(
                    payload={},
                    provenance=MappingProxyType(provenance),
                    failure="model_unavailable",
                    research_request=receipt,
                )
            memo = current_response_memo()
            memo_key = (model, effort, system, user)
            if memo is not None:
                hit = memo.get(memo_key)
                if hit is not None:
                    text, cached_prov = hit
                    model_timeout()
                    return AnalysisResult(
                        payload=_parse_json_response(text) if text else {},
                        provenance=MappingProxyType({**cached_prov, "role": role}),
                        failure="",
                        research_request=receipt,
                        raw_text=text,
                    )
            text = call_analysis_model(
                client,
                model=model,
                max_tokens=max_tokens,
                system=system,
                prompt=user,
                temperature=self._temperature,
                effort=effort,
                provenance=provenance,
            )
            provenance["role"] = role
            if memo is not None:
                memo.put(memo_key, text, provenance)
            return AnalysisResult(
                payload=_parse_json_response(text) if text else {},
                provenance=MappingProxyType(dict(provenance)),
                failure="",
                research_request=receipt,
                raw_text=text,
            )
        except ModelDeadlineExceeded:
            return AnalysisResult(
                payload={},
                provenance=MappingProxyType(provenance),
                failure="model_deadline_exhausted",
                research_request=receipt,
            )
        except ModelTransportError as exc:
            status = exc.status_code
            transport_failure = MappingProxyType(
                {
                    "status_code": status
                    if type(status) is int and 100 <= status <= 599
                    else None,
                    "error_metadata": validate_error_metadata(exc.error_metadata),
                }
            )
            logger.error("LLM transport failed")
            return AnalysisResult(
                payload={},
                provenance=MappingProxyType(provenance),
                failure="analysis_unavailable",
                transport_failure=transport_failure,
                research_request=receipt,
            )
        except Exception:
            logger.error("LLM call failed")
            return AnalysisResult(
                payload={},
                provenance=MappingProxyType(provenance),
                failure="analysis_unavailable",
                research_request=receipt,
            )

    def analyze_earnings_call(
        self,
        transcript_text: str,
        ticker: str,
        regime_context: dict | None = None,
        text_source: str = "earnings_news",
    ) -> AnalysisResult:
        """Detect tone shifts, deception, and guidance revisions from earnings news."""
        _ = text_source
        system = self.get_prompt("earnings_call")
        excerpt = transcript_text[:4000]
        user = (
            f"Ticker: {ticker}\n\n"
            f"EARNINGS NEWS COVERAGE (excerpt):\n"
            f"{excerpt}\n\n"
            f"Analyze for trading signals and return JSON."
            + self._regime_suffix(regime_context)
        )
        system += "\nInclude evidence_claim: one factual source-grounded catalyst assertion with company attribution; exclude return predictions and unsupported inference."
        return self._call_llm(system, user, role="thesis")

    def analyze_supply_chain(
        self,
        headline: str,
        summary: str,
        source_ticker: str,
        peer_tickers: list[str],
        regime_context: dict | None = None,
    ) -> AnalysisResult:
        """Multi-hop supply chain impact assessment."""
        system = _DEFAULT_PROMPTS["supply_chain"]
        user = (
            f"Source company: {source_ticker}\n"
            f"Known peer companies (not verified supplier/customer edges): {', '.join(peer_tickers[:15])}\n\n"
            f"NEWS:\n"
            f"Headline: {headline}\n"
            f"Summary: {summary[:2000]}\n\n"
            f"Analyze supply chain impact and return JSON."
            + self._regime_suffix(regime_context)
        )
        system += "\nInclude evidence_claim: one factual source-grounded catalyst assertion with company attribution; exclude return predictions and unsupported inference."
        return self._call_llm(system, user, role="thesis")

    def analyze_commodity_macro(
        self,
        ticker: str,
        commodity_name: str,
        cot_context: dict,
        macro_context: dict,
        regime_context: dict | None = None,
    ) -> AnalysisResult:
        """Optional context only; complete deterministic COT rules remain authority."""
        system = """Analyze retained COT positioning and macro observations.
Do not invent releases or infer commodity evidence from unrelated headlines.
Return JSON: direction (long/short/neutral), score (0-1), reasoning (source-grounded context), evidence_claim (one factual catalyst claim; no future-return prediction)."""
        user = json.dumps(
            {
                "ticker": ticker,
                "commodity": commodity_name,
                "cot": cot_context,
                "macro": macro_context,
            },
            default=str,
        )
        system += "\nInclude evidence_claim: one factual source-grounded catalyst assertion with company attribution; exclude return predictions and unsupported inference."
        return self._call_llm(
            system, user + self._regime_suffix(regime_context), role="bounded"
        )

    def analyze_ag_weather(
        self,
        ticker: str,
        commodity_name: str,
        ag_context: dict,
        trailing_return: float = 0.0,
        hold_days: int = 21,
        regime_context: dict | None = None,
    ) -> AnalysisResult:
        """Analyze agricultural supply disruption risk for a ticker."""
        system = self.get_prompt("ag_weather")

        noaa = ag_context.get("noaa_data", {})
        drought_score = ag_context.get("drought_score", 0.0)
        drought_states = ag_context.get("drought_states", {})
        usda = ag_context.get("usda_data", {})

        from datetime import timedelta
        from tradingagents.strategies.data_sources.usda_source import (
            validated_condition_observations,
        )

        crop_lines = []
        crop_progress = usda.get("crop_progress", {}) if isinstance(usda, dict) else {}
        for commodity, weeks in sorted(crop_progress.items()):
            latest, observations = validated_condition_observations(weeks)
            if latest is None:
                continue
            previous = latest - timedelta(days=7)
            for (week, state, crop_class), ge in sorted(observations.items()):
                if week != latest:
                    continue
                label = f"- {commodity}, {state}, {crop_class}, week ending {week}"
                if ge is None:
                    crop_lines.append(
                        f"{label}: condition data unavailable (invalid or incomplete)"
                    )
                    continue
                prior_ge = observations.get((previous, state, crop_class))
                change = (
                    f"change: {ge - prior_ge:+g}pp from {previous}"
                    if prior_ge is not None
                    else "weekly comparison unavailable"
                )
                crop_lines.append(f"{label}: {ge:g}% Good/Excellent ({change})")

        severe_states = [
            s
            for s, d in drought_states.items()
            if isinstance(d, dict) and d.get("D2", 0) + d.get("D3", 0) + d.get("D4", 0) > 20
        ]

        user = (
            f"""Analyzing {ticker} ({commodity_name}).

WEATHER (NOAA, last 30 days):
- Heat stress days (>95F): {noaa.get('heat_stress_days', 'N/A')}
- Precipitation deficit: {noaa.get('precip_deficit_pct', 'N/A')}%
- Frost events: {noaa.get('frost_events', 'N/A')}
- Temp anomaly: {noaa.get('avg_temp_anomaly_f', 'N/A')}F

DROUGHT (US Drought Monitor):
- Composite score: {drought_score}/4.0
- States in severe+ drought: {', '.join(severe_states) if severe_states else 'none in retained observations' if drought_states else 'unavailable'}

CROP CONDITIONS (USDA):
{chr(10).join(crop_lines) if crop_lines else '- No data available'}

PRICE ACTION:
- Trailing return: {trailing_return:.1%}

Assess probability that ag supply disruption drives {ticker} higher over {hold_days} days.
Return JSON."""
            + self._regime_suffix(regime_context)
        )

        system += "\nInclude evidence_claim: one factual source-grounded catalyst assertion with company attribution; exclude return predictions and unsupported inference."
        return self._call_llm(system, user, role="bounded")
