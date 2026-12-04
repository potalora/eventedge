"""Signal observation schema stored in SQLite via PortfolioLedger."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class JournalEntry:
    """One signal observation."""

    timestamp: str
    strategy: str
    ticker: str
    direction: str
    score: float
    signal_id: str = ""
    llm_conviction: float = 0.0
    regime: str = ""
    traded: bool = False
    entry_price: float | None = None
    return_5d: float | None = None
    return_10d: float | None = None
    return_30d: float | None = None
    prompt_version: str = ""
    enrichment_available: bool = True
    metadata: dict = field(default_factory=dict)
    status: str = "legacy"
