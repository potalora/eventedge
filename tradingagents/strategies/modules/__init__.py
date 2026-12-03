from __future__ import annotations

from .base import (
    Candidate,
    StrategyModule,
)
from .earnings_call import EarningsCallStrategy
from .supply_chain import SupplyChainStrategy
from .govt_contracts import GovtContractsStrategy
from .weather_ag import WeatherAgStrategy
from .commodity_macro import CommodityMacroStrategy

__all__ = [
    # Protocol and data classes
    "Candidate",
    "StrategyModule",
    # Active paper-trade strategies (5)
    "EarningsCallStrategy",
    "SupplyChainStrategy",
    "GovtContractsStrategy",
    "WeatherAgStrategy",
    "CommodityMacroStrategy",
    # Helper
    "get_paper_trade_strategies",
]


def get_paper_trade_strategies() -> list[StrategyModule]:
    """Return the 5 active paper-trade strategy instances."""
    return [
        EarningsCallStrategy(),
        SupplyChainStrategy(),
        GovtContractsStrategy(),
        WeatherAgStrategy(),
        CommodityMacroStrategy(),
    ]
