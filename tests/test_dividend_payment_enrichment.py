"""Verified payable-date enrichment preserves ex-date entitlement and replay."""
from dataclasses import replace
from decimal import Decimal as D
import json
from unittest.mock import Mock, patch

import httpx
import pytest

from test_execution_audit_repairs import MON, at, cfg, intent, seed
from test_inventory_continuity import Source
from tradingagents.strategies.execution import CorporateAction
from tradingagents.strategies.execution.price_source import AlpacaCorporateActionsSource
from tradingagents.strategies.orchestration.session_executor import SessionExecutor
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading_calendar import next_session


def action():
    return CorporateAction("div", "AAPL", MON, "cash_dividend", None, D(1), "yfinance", at(MON), True)


def native_row(**changes):
    pay = str(next_session(MON))
    return {"id": "provider-id", "symbol": "AAPL", "ex_date": str(MON), "payable_date": pay, "rate": 1.0, "currency": "USD", "process_date": pay, "special": False, "foreign": False, **changes}


def provider(monkeypatch, now, *, get=None, payment_terms_fetcher=None):
    monkeypatch.setenv("ALPACA_API_KEY", "test")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test")
    return AlpacaCorporateActionsSource(now=lambda: at(now), get=get, payment_terms_fetcher=payment_terms_fetcher)


def test_alpaca_payment_enrichment_normal_optional_currency_pagination_and_rejections(monkeypatch):
    pay = next_session(MON)
    body = json.dumps({"corporate_actions": {"cash_dividends": [native_row()]}, "next_page_token": None}).encode("utf-8")
    src = provider(monkeypatch, MON, get=lambda *a, **kw: httpx.Response(200, headers={"Content-Type": "application/json", "Content-Length": str(len(body))}, content=body))
    res = src.get_corporate_actions(["AAPL"], MON)[0]
    assert (res.payment_date, res.payment_source, res.payment_reference, res.payment_observed_at) == (pay, "alpaca-corporate-actions-v1", "provider-id", at(MON))

    for chg in ({"payable_date": None}, {"payable_date": "2020-01-01"}, {"rate": 2}, {"currency": "EUR"}, {"id": ""}, {"due_bill_on_date": str(MON)}, {"sub_type": "return_of_capital"}):
        p = {"corporate_actions": {"cash_dividends": [native_row(**chg)]}, "next_page_token": None}
        assert provider(monkeypatch, pay, payment_terms_fetcher=lambda *a, _p=p, **kw: _p).enrich_dividend_payment_terms([action()]) == [action()]

    max_pages = AlpacaCorporateActionsSource.MAX_PAGES
    assert max_pages == 32
    pages = [
        {"corporate_actions": {"cash_dividends": [native_row(), native_row(id="other")]}, "next_page_token": None},
        {"corporate_actions": {"cash_dividends": [native_row()]}, "next_page_token": "p1"},
        *({"corporate_actions": {"cash_dividends": []}, "next_page_token": f"p{i}"} for i in range(2, max_pages + 1)),
    ]
    req = Mock(side_effect=pages)
    s_amb = provider(monkeypatch, pay, payment_terms_fetcher=req)
    assert s_amb.enrich_dividend_payment_terms([action()]) == [action()] and s_amb.enrich_dividend_payment_terms([action()]) == [action()] and req.call_count == 1 + max_pages

    for cur in (None, ""):
        p = {"corporate_actions": {"cash_dividends": [native_row(currency=cur)]}, "next_page_token": None}
        enr = provider(monkeypatch, pay, payment_terms_fetcher=lambda *a, _p=p, **kw: _p).enrich_dividend_payment_terms([action()])[0]
        assert enr.payment_date == pay and replace(enr, payment_date=None, payment_source="", payment_reference="", payment_observed_at=None) == action()

    get_pag = Mock(side_effect=[{"corporate_actions": {"cash_dividends": [native_row(ex_date="2020-01-01")]}, "next_page_token": "second"}, {"corporate_actions": {"cash_dividends": [native_row()]}, "next_page_token": None}])
    assert provider(monkeypatch, pay, payment_terms_fetcher=get_pag).enrich_dividend_payment_terms([action()])[0].payment_date == pay
    assert get_pag.call_count == 2 and get_pag.call_args.kwargs["params"]["page_token"] == "second" and get_pag.call_args.kwargs["params"]["start"] < str(MON) and get_pag.call_args.kwargs["params"]["end"] > str(pay)

    for status in (401, 403, 429, 500):
        g_err = Mock(return_value=httpx.Response(status, json={}))
        assert provider(monkeypatch, pay, get=g_err).enrich_dividend_payment_terms([action()]) == [action()] and g_err.call_count >= 1


@pytest.mark.parametrize("side", ["buy", "short"])
@pytest.mark.parametrize("crash_phase", ["apply_corporate_actions", "execute_exits"])
def test_late_terms_after_close_settle_once_without_rewriting_ex_date(tmp_path, side, crash_phase):
    ledger = PortfolioLedger(tmp_path / "p.db", "cohort", D(10000))
    seed(ledger, side=side); intent(ledger, "exit", side="sell" if side == "buy" else "cover")
    ex = SessionExecutor(ledger, cfg())
    first = ex.execute_open_and_mark(MON, "epoch", Source(MON, [action()]), {"AAPL": D(".01")}, at(MON))
    assert first.valid and not ledger.open_exit_positions() and len(ledger.pending_dividend_actions()) == 1
    orig_id = ledger.connection.execute("SELECT action_id FROM corporate_actions").fetchone()[0]
    pay = next_session(MON); obs = next_session(pay)
    src = Source(obs)
    src.enrich_dividend_payment_terms = lambda acts: [replace(a, payment_date=pay, payment_source="alpaca-corporate-actions-v1", payment_reference="provider-id", payment_observed_at=at(obs)) for a in acts]
    with pytest.raises(RuntimeError, match="power loss"):
        SessionExecutor(ledger, cfg(), after_phase_commit=lambda ph: (_ for _ in ()).throw(RuntimeError("power loss")) if ph == crash_phase else None).execute_open_and_mark(obs, "epoch", src, {}, at(obs))
    assert ledger.connection.execute("SELECT COUNT(*) FROM corporate_actions WHERE payment_observed_at IS NOT NULL").fetchone()[0] == 0
    rec = ex.execute_open_and_mark(obs, "epoch", src, {}, at(obs))
    signed = D(10) if side == "buy" else D(-10)
    assert rec.valid and rec.snapshot.dividend_cash == 0 and rec.snapshot.dividend_receivable == signed
    settle = next_session(obs)
    paid = ex.execute_open_and_mark(settle, "epoch", Source(settle), {}, at(settle))
    assert paid.valid and paid.snapshot.dividend_cash == signed and paid.snapshot.dividend_receivable == 0 and not ledger.pending_dividend_actions()
    row = dict(ledger.connection.execute("SELECT * FROM corporate_actions").fetchone())
    assert row["action_id"] == orig_id and row["payment_date"] == str(pay) and row["payment_observed_at"] is not None
    assert ledger.read_snapshots(MON, MON)[0] == first.snapshot and ledger.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type='dividend'").fetchone()[0] == 1
    assert ex.execute_open_and_mark(settle, "epoch", Source(settle), {}, at(settle)).snapshot == paid.snapshot
    ledger.close()


def test_provenance_backdate_crash_rollback_and_readonly_preservation(tmp_path):
    pay = next_session(MON); obs = next_session(pay)
    # Provenance required, conflicts never overwrite, settlement idempotent.
    l1 = PortfolioLedger(tmp_path / "p1.db", "cohort", D(10000)); seed(l1)
    l1.apply_corporate_actions(MON, [action()], at(MON))
    unv = replace(action(), payment_date=pay)
    assert l1.corporate_action_batch_errors(pay, (unv,), at(pay), allow_prior=True)
    ver = replace(unv, payment_source="alpaca-corporate-actions-v1", payment_reference="native", payment_observed_at=at(pay))
    assert not l1.corporate_action_batch_errors(pay, (ver,), at(pay), allow_prior=True)
    l1.apply_corporate_actions(pay, [ver], at(pay), allow_prior=True)
    assert l1.corporate_action_batch_errors(pay, (replace(ver, payment_date=obs),), at(pay), allow_prior=True)
    assert l1.corporate_action_batch_errors(pay, (replace(ver, cash_per_share=D(2)),), at(pay), allow_prior=True)
    l1.apply_corporate_actions(pay, [action()], at(pay), allow_prior=True)
    l1.settle_dividends(pay, at(pay)); assert l1.account_state().cash == 9000
    l1.settle_dividends(obs, at(obs)); l1.settle_dividends(obs, at(obs)); assert l1.account_state().cash == 9010
    l1.close()

    # Observation cannot backdate into prior session.
    l2 = PortfolioLedger(tmp_path / "p2.db", "cohort", D(10000)); seed(l2)
    l2.apply_corporate_actions(MON, [action()], at(MON))
    late = replace(action(), payment_date=pay, payment_source="alpaca-corporate-actions-v1", payment_reference="native", payment_observed_at=at(obs))
    assert l2.corporate_action_batch_errors(pay, (late,), at(obs), allow_prior=True)
    assert l2.corporate_action_batch_errors(obs, (late,), at(pay), allow_prior=True)
    assert l2.dividend_receivable() == 10 and l2.account_state().cash == 9000
    l2.close()

    # Crash inside settle_dividends and mid-P0 crash roll back atomically and retry cleanly.
    l3 = PortfolioLedger(tmp_path / "p3.db", "cohort", D(10000)); seed(l3)
    known = replace(action(), payment_date=pay, payment_source="alpaca-corporate-actions-v1", payment_reference="native", payment_observed_at=at(MON))
    l3.apply_corporate_actions(MON, [known], at(MON))
    orig = l3._insert_named_cash_event
    with patch.object(l3, "_insert_named_cash_event", side_effect=lambda *a, **kw: (orig(*a, **kw), (_ for _ in ()).throw(RuntimeError("power loss")))), pytest.raises(RuntimeError, match="power loss"):
        l3.settle_dividends(pay, at(pay))
    assert l3.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type='dividend'").fetchone()[0] == 0 and l3.dividend_receivable() == 10
    l3.settle_dividends(pay, at(pay)); l3.settle_dividends(pay, at(pay))
    assert l3.account_state().cash == 9010 and l3.dividend_receivable() == 0
    l3.close()

    l4 = PortfolioLedger(tmp_path / "p4.db", "cohort", D(10000)); seed(l4)
    ex4 = SessionExecutor(l4, cfg())
    assert ex4.execute_open_and_mark(MON, "epoch", Source(MON, [known]), {}, at(MON)).valid
    with pytest.raises(RuntimeError, match="power loss"):
        SessionExecutor(l4, cfg(), after_phase_commit=lambda ph: (_ for _ in ()).throw(RuntimeError("power loss")) if ph == "apply_corporate_actions" else None).execute_open_and_mark(pay, "epoch", Source(pay), {}, at(pay))
    assert not l4.session_completed(pay) and l4.connection.execute("SELECT COUNT(*) FROM cash_events WHERE event_type='dividend'").fetchone()[0] == 0 and l4.dividend_receivable() == 10
    r4 = ex4.execute_open_and_mark(pay, "epoch", Source(pay), {}, at(pay))
    assert r4.valid and r4.snapshot.dividend_cash == 10 and r4.snapshot.dividend_receivable == 0
    l4.close()

    # Readonly inspection never mutates DB bytes.
    p5 = tmp_path / "p5.db"
    l5 = PortfolioLedger(p5, "cohort", D(10000)); seed(l5); l5.apply_corporate_actions(MON, [action()], at(MON)); l5.close()
    before = p5.read_bytes()
    ro = PortfolioLedger.open_existing(p5)
    assert ro.dividend_receivable() == D(10) and len(ro.pending_dividend_actions()) == 1
    ro.close()
    assert p5.read_bytes() == before
