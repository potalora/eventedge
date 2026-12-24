"""Offline compositional regressions for corrected metric evidence contracts."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D
import json

import httpx
import pytest

from test_execution_audit_repairs import bar, at

def test_native_benchmark_pairs_chain_distribution_without_rewriting_history(tmp_path, monkeypatch):
    from tradingagents.strategies.execution.alpaca_daily_bar import AlpacaHistoricalSIPSource
    from tradingagents.strategies.execution.price_source import AlpacaCorporateActionsSource
    from tradingagents.strategies.orchestration.session_executor import SessionExecutor
    from tradingagents.strategies.trading_calendar import previous_session
    from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
    from test_execution_audit_repairs import cfg

    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    l=PortfolioLedger(tmp_path/'p.db','cohort',D(10000)); ex=SessionExecutor(l,cfg())
    for session,level in [(date(2026,8,3),100),(date(2026,8,4),99)]:
        prior=previous_session(session)
        payload = {
            "bars": {
                "SPY": [
                    {"t": f"{prior}T04:00:00Z", "o": level, "h": level + 1, "l": level - 1, "c": level, "v": 1000, "n": 10},
                    {"t": f"{session}T04:00:00Z", "o": level, "h": level + 1, "l": level - 1, "c": level, "v": 1000, "n": 10},
                ],
                "BIL": [
                    {"t": f"{prior}T04:00:00Z", "o": level, "h": level + 1, "l": level - 1, "c": level, "v": 1000, "n": 10},
                    {"t": f"{session}T04:00:00Z", "o": level, "h": level + 1, "l": level - 1, "c": level, "v": 1000, "n": 10},
                ],
            },
            "next_page_token": None,
        }
        raw = json.dumps(payload).encode("utf-8")
        sip = AlpacaHistoricalSIPSource(
            get=lambda *_a, _raw=raw, **_kw: httpx.Response(
                200, headers={"Content-Type": "application/json", "Content-Length": str(len(_raw))}, content=_raw
            )
        )
        b=ex.fetch_input_bundle(session,(),AlpacaCorporateActionsSource(now=lambda s=session:at(s), sip_source=sip))
        assert b.benchmarks['SPY',session].previous_session==prior
        assert b.benchmarks['SPY',session].previous_close==D(level)
        assert ex.execute_open_and_mark(session,'epoch',b,{},at(session)).valid
    records=l.read_benchmark_observations()
    assert {r.return_basis for r in records}=={'paired_total_return_index_v2'}
    assert {r.close for r in records}=={D(100)}
    l.close()

@pytest.mark.parametrize('kind',['missing','wrong_session','mixed_vintage'])
def test_benchmark_pair_evidence_fails_closed(kind):
    from datetime import timedelta
    from tradingagents.strategies.execution.price_source import AdjustedClose, paired_adjusted_closes, BarValidationError
    from tradingagents.strategies.trading_calendar import previous_session
    current=date(2026,8,4); prior=previous_session(current)
    row=AdjustedClose('SPY',current,D(99),'fixture',at(current))
    rows={('SPY',current):row,('SPY',prior):replace(row,session=prior)}
    if kind=='missing': rows.pop(('SPY',prior))
    elif kind=='wrong_session': rows['SPY',prior]=replace(row,session=current)
    else: rows['SPY',prior]=replace(rows['SPY',prior],fetched_at=at(current)-timedelta(days=1))
    with pytest.raises(BarValidationError): paired_adjusted_closes(rows,('SPY',),current)
