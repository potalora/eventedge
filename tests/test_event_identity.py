"""Source-native catalyst identity and cutoff provenance regressions."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from tradingagents.strategies.event_identity import (
    canonical_event_key,
    canonical_observation_time,
    earnings_calendar_observed_at,
)
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.trading_calendar import session_close, session_open

FAMILIES = [
    ("earnings_call", {"year": 2026, "quarter": 2, "signal_tier": "backtestable"}, ("quarter", 3)),
    ("supply_chain", {"article_id": "NEWS-1", "headline": "Port closure"}, ("article_id", "NEWS-2")),
    ("govt_contracts", {"source": "usaspending", "award_id": "AWARD-1"}, ("award_id", "AWARD-2")),
    ("weather_ag", {"source_observation_ids": ["NOAA:2026-07-31", "USDA:2026-W31"], "window_end": "2026-07-31", "commodity": "corn"}, ("source_observation_ids", ["NOAA:2026-08-03", "USDA:2026-W32"])),
    ("commodity_macro", {"report_id": "CFTC:gold:2026-W31", "window_end": "2026-07-31", "commodity": "gold"}, ("report_id", "CFTC:gold:2026-W32")),
]


@pytest.mark.parametrize(("strategy", "metadata", "mutation"), FAMILIES)
def test_source_family_identity_stable_and_fails_closed(strategy, metadata, mutation):
    baseline = canonical_event_key(strategy, "AAPL", metadata, date(2026, 7, 31))
    enriched = {**deepcopy(metadata), "score": 99.0, "llm_analysis": {"conviction": 0.01}, "sector": "x", "signal_tier": "y", "analysis_type": "z", "regime": "r"}
    assert canonical_event_key(strategy, "AAPL", enriched, date(2026, 8, 3)) == baseline
    distinct = {**deepcopy(metadata), mutation[0]: mutation[1]}
    assert canonical_event_key(strategy, "AAPL", distinct, date(2026, 7, 31)) != baseline
    with pytest.raises(ValueError, match="source identity"):
        canonical_event_key(strategy, "AAPL", {}, date(2026, 7, 31))


def test_observation_time_xnys_boundaries_and_all_active_strategies():
    with pytest.raises(ValueError, match="published_at"):
        canonical_event_key("supply_chain", "AAPL", {"source": "Finnhub", "headline": "Port closure"}, date(2026, 7, 31))
    assert canonical_observation_time("earnings_call", {"observed_at": "2026-07-31T19:00:00+00:00", "published_at": "2026-07-31T20:30:00+00:00"}) == datetime(2026, 7, 31, 20, 30, tzinfo=timezone.utc)

    sess = date(2026, 11, 20)
    assert earnings_calendar_observed_at("2026-11-20", "bmo") == session_open(sess)
    assert earnings_calendar_observed_at("2026-11-20", "amc") == earnings_calendar_observed_at("2026-11-20", "dmh") == earnings_calendar_observed_at("2026-11-20", "") == session_close(sess)
    assert earnings_calendar_observed_at("2026-11-21", "amc") == datetime(2026, 11, 21, 21, 0, tzinfo=timezone.utc)
    assert canonical_observation_time("earnings_call", {"report_date": "2026-11-20", "hour": "bmo"}) == session_open(sess)

    sessions = pd.bdate_range("2026-05-01", periods=45)
    prices = {t: pd.DataFrame({"Close": [100.0 + i for i in range(len(sessions))]}, index=sessions) for t in ("CORN", "WEAT", "SOYB")}
    cases = {
        "earnings_call": {"finnhub": {"transcripts": [{"symbol": "AAPL", "year": 2026, "quarter": 2, "eps_actual": 2.0, "eps_estimate": 1.5, "transcript_text": "Demand improved.", "published_at": "2026-07-01T12:00:00+00:00"}]}},
        "supply_chain": {"finnhub": {"disruption_news": [{"symbol": "AAPL", "headline": "Factory disruption closes port", "summary": "shortage", "url": "https://example.test/news/1", "published_at": "2026-07-01T12:00:00+00:00"}]}},
        "govt_contracts": {"usaspending": {"data": {"contracts": [{"recipient_name": "Lockheed Martin", "recipient_uei": "H7PNSVNN5827", "amount": 50_000_000, "award_id": "AWARD-1", "award_key": "generated:AWARD-1", "award_scope": "new_awards_only", "amount_basis": "cumulative_award_obligations", "base_obligation_date": "2026-06-30", "observed_at": "2026-06-30T20:00:00+00:00", "last_modified_date": "2026-06-30"}]}}},
        "weather_ag": {"yfinance": {"prices": prices}, "drought_monitor": {"composite_score": 2.0, "report_date": "2026-06-30"}},
        "commodity_macro": {"fred": {"VIXCLS": {"2026-06-30": 20}}, "cftc": {"gold": {"percentile": 0.9, "direction_signal": "short", "net_position": 100000, "report_id": "CFTC:088691:2026-06-26", "window_end": "2026-06-26"}}},
    }
    strategies = {s.name: s for s in get_paper_trade_strategies()}
    assert set(cases) == set(strategies)
    for name, strat in strategies.items():
        cands = strat.screen(cases[name], "2026-07-01", strat.get_default_params("3m" if name == "commodity_macro" else "30d"))
        assert cands, f"representative {name} event produced no candidate"
        for c in cands:
            assert canonical_event_key(name, c.ticker or "AAPL", c.metadata, date(2026, 7, 1))
            assert canonical_observation_time(name, c.metadata)
