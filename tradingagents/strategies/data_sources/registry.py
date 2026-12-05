from __future__ import annotations

import logging
from typing import Any, Mapping, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@runtime_checkable
class DataSource(Protocol):
    """Protocol that all data sources must implement."""

    @property
    def name(self) -> str:
        """Unique identifier for this data source."""
        ...

    @property
    def requires_api_key(self) -> bool:
        """Whether this source needs an API key to function."""
        ...

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Generic fetch dispatcher. Params should include 'method' key."""
        ...

    def is_available(self) -> bool:
        """Check whether this source can currently serve requests."""
        ...


class DataSourceRegistry:
    """Central registry of all data sources available to the autoresearch system."""

    def __init__(self) -> None:
        self._sources: dict[str, DataSource] = {}

    def register(self, source: DataSource) -> None:
        """Register a data source instance."""
        self._sources[source.name] = source
        logger.info("Registered data source: %s", source.name)

    def get(self, name: str) -> DataSource | None:
        """Get a registered data source by name."""
        return self._sources.get(name)

    def available_sources(self) -> list[str]:
        """Return names of all sources that are currently available."""
        available: list[str] = []
        for name, source in self._sources.items():
            try:
                if source.is_available():
                    available.append(name)
            except Exception:
                logger.warning("Error checking availability of %s", name, exc_info=True)
        return available


def build_default_registry(config: Any = None) -> DataSourceRegistry:
    """Create a registry pre-loaded with all default data sources.

    Accepts either typed ``GenerationConfig`` or a plain mapping.
    """
    finnhub_api_key = None
    fred_api_key = None
    usda_api_key = None
    finnhub_reliability: Any = None
    prediction_market_enrichment = False
    if isinstance(config, Mapping):
        if (
            "noaa_delivery_policy" in config
            and config["noaa_delivery_policy"] != "ghcnd_yearly_v1"
        ):
            raise ValueError("invalid_noaa_delivery_policy")
        finnhub_api_key = config.get("finnhub_api_key")
        fred_api_key = config.get("fred_api_key")
        usda_api_key = config.get("usda_nass_api_key")
        finnhub_reliability = config.get("finnhub_reliability")
        if "prediction_market_enrichment" in config:
            raw_pm = config["prediction_market_enrichment"]
        else:
            ar_cfg = config.get("autoresearch")
            raw_pm = (
                ar_cfg.get("prediction_market_enrichment", False)
                if isinstance(ar_cfg, Mapping)
                else False
            )
        if not isinstance(raw_pm, bool):
            raise ValueError("prediction_market_enrichment must be a bool")
        prediction_market_enrichment = raw_pm
    elif config is not None:
        if hasattr(config, "finnhub_reliability"):
            finnhub_reliability = config.finnhub_reliability.to_dict()
        if hasattr(config, "prediction_market_enrichment"):
            raw_pm = config.prediction_market_enrichment
            if not isinstance(raw_pm, bool):
                raise ValueError("prediction_market_enrichment must be a bool")
            prediction_market_enrichment = raw_pm

    from tradingagents.strategies.data_sources.yfinance_source import YFinanceSource
    from tradingagents.strategies.data_sources.usaspending_source import (
        USASpendingSource,
    )
    from tradingagents.strategies.data_sources.fred_source import FREDSource
    from tradingagents.strategies.data_sources.finnhub_source import FinnhubSource
    from tradingagents.strategies.data_sources.noaa_yearly_source import (
        NOAAYearlySource,
    )
    from tradingagents.strategies.data_sources.usda_source import USDASource
    from tradingagents.strategies.data_sources.drought_monitor_source import (
        DroughtMonitorSource,
    )
    from tradingagents.strategies.data_sources.cftc_source import CFTCSource
    from tradingagents.strategies.data_sources.enrichment_source import EnrichmentSource
    from tradingagents.strategies.data_sources.prediction_markets import (
        PredictionMarketsSource,
    )

    registry = DataSourceRegistry()
    registry.register(YFinanceSource())
    registry.register(
        FinnhubSource(
            api_key=finnhub_api_key,
            reliability_config=finnhub_reliability,
        )
    )
    registry.register(USASpendingSource())
    registry.register(NOAAYearlySource())
    registry.register(USDASource(api_key=usda_api_key))
    registry.register(DroughtMonitorSource())
    registry.register(CFTCSource())
    registry.register(FREDSource(api_key=fred_api_key))
    registry.register(EnrichmentSource())
    registry.register(
        PredictionMarketsSource(enabled=prediction_market_enrichment)
    )
    return registry
