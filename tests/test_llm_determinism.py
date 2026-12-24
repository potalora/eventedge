"""Model-specific Gemini request temperature behavior."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from tradingagents.strategies.learning.llm_analyzer import LLMAnalyzer
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee


def test_committee_call_uses_temperature_zero_by_default():
    committee = PortfolioCommittee(
        config={
            "autoresearch": {
                "paper_trade": {"portfolio_committee_model": "gemini-4-hydrogen-preview"},
            }
        }
    )
    with patch.object(PortfolioCommittee, "_get_client", return_value=MagicMock()):
        with patch("tradingagents.strategies.data_sources.llm_utils.call_analysis_model", return_value="[]") as mock_call:
            committee._call_llm(system="sys", prompt="hi")
    assert mock_call.call_args.kwargs["temperature"] == 0.0
    assert committee.last_research_request["temperature"] == 0.0


def test_committee_temperature_is_configurable():
    committee = PortfolioCommittee(
        config={
            "autoresearch": {
                "paper_trade": {"portfolio_committee_model": "gemini-4-hydrogen-preview"},
                "llm_temperature": 0.4,
            }
        }
    )
    with patch.object(PortfolioCommittee, "_get_client", return_value=MagicMock()):
        with patch("tradingagents.strategies.data_sources.llm_utils.call_analysis_model", return_value="[]") as mock_call:
            committee._call_llm(system="sys", prompt="hi")
    assert mock_call.call_args.kwargs["temperature"] == 0.4
    assert committee.last_research_request["temperature"] == 0.4


def test_analyzer_call_uses_temperature_zero_by_default():
    analyzer = LLMAnalyzer(config={"autoresearch": {"autoresearch_model": "gemini-4-hydrogen-preview"}})
    with patch.object(LLMAnalyzer, "_get_client", return_value=MagicMock()):
        with patch("tradingagents.strategies.data_sources.llm_utils.call_analysis_model", return_value="ok") as mock_call:
            result = analyzer._call_llm("sys", "user")
    assert mock_call.call_args.kwargs["temperature"] == 0.0
    assert result.research_request["temperature"] == 0.0
