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


def test_foreign_usd_same_day_aggregation_max_payable_and_missing_ex_date_rules(monkeypatch):
    """DC-B1, DC-B2, DC-B5, DC-M2: foreign USD, regular+special aggregation on max(payable), ex_date/due_bill."""
    from datetime import timedelta
    from tradingagents.strategies.execution.price_source import CorporateActionValidationError

    pay = next_session(MON)
    pay_later = next_session(pay)

    # DC-B1: foreign=True USD cash dividend allowed (get + enrich); non-USD rejected (get) / ignored (enrich).
    usd_foreign = native_row(id="ca-tsm-usd", symbol="TSM", rate=0.62, foreign=True, currency="USD", payable_date=str(pay))
    env_usd = {"corporate_actions": {"cash_dividends": [usd_foreign]}, "next_page_token": None}
    src_usd = provider(monkeypatch, MON, get=lambda *_a, **_kw: httpx.Response(200, json=env_usd), payment_terms_fetcher=lambda *_a, **_kw: env_usd)
    acts = src_usd.get_corporate_actions(["tsm"], MON)
    assert len(acts) == 1 and acts[0].ticker == "TSM" and acts[0].cash_per_share == D("0.62") and acts[0].payment_date == pay
    unpaid_tsm = replace(acts[0], payment_date=None, payment_source="", payment_reference="", payment_observed_at=None)
    assert src_usd.enrich_dividend_payment_terms([unpaid_tsm], session=MON)[0].payment_date == pay

    bad_env = {"corporate_actions": {"cash_dividends": [{**usd_foreign, "id": "ca-tsm-twd", "currency": "TWD"}]}, "next_page_token": None}
    bad_src = provider(monkeypatch, MON, get=lambda *_a, **_kw: httpx.Response(200, json=bad_env), payment_terms_fetcher=lambda *_a, **_kw: bad_env)
    with pytest.raises(CorporateActionValidationError, match="non-USD cash dividend unsupported"):
        bad_src.get_corporate_actions(["TSM"], MON)
    assert bad_src.enrich_dividend_payment_terms([unpaid_tsm], session=MON)[0].payment_date is None

    # DC-B2 + DC-M2: same-day regular + special USD dividends aggregate rate & settle on max(payable_date).
    reg = native_row(id="ca-reg", symbol="COST", rate=1.16, special=False, payable_date=str(pay))
    spec = native_row(id="ca-spec", symbol="COST", rate=15.00, special=True, payable_date=str(pay))
    for spec_row, expected_pay in ((spec, pay), ({**spec, "payable_date": str(pay_later)}, pay_later)):
        env_agg = {"corporate_actions": {"cash_dividends": [reg, spec_row]}, "next_page_token": None}
        src_agg = provider(monkeypatch, MON, get=lambda *_a, _e=env_agg, **_kw: httpx.Response(200, json=_e), payment_terms_fetcher=lambda *_a, _e=env_agg, **_kw: _e)
        agg = src_agg.get_corporate_actions(["COST"], MON)
        assert len(agg) == 1 and agg[0].cash_per_share == D("16.16") and agg[0].payment_date == expected_pay
        unpaid_cost = replace(agg[0], payment_date=None, payment_source="", payment_reference="", payment_observed_at=None)
        assert src_agg.enrich_dividend_payment_terms([unpaid_cost], session=MON)[0].payment_date == expected_pay

    # DC-B5: future ex_date=None skipped; due_bill_redemption_date withholds payment_date; same-day/missing-both fail closed.
    future_null = native_row(id="ca-fut", ex_date=None, process_date=str(MON + timedelta(days=5)), rate=0.25)
    due_bill = native_row(id="ca-db", ex_date=str(MON), process_date=str(MON), rate=0.50, due_bill_redemption_date=str(pay_later))
    env_db = {"corporate_actions": {"cash_dividends": [future_null, due_bill]}, "next_page_token": None}
    db_acts = provider(monkeypatch, MON, get=lambda *_a, **_kw: httpx.Response(200, json=env_db)).get_corporate_actions(["AAPL"], MON)
    assert len(db_acts) == 1 and db_acts[0].cash_per_share == D("0.50") and db_acts[0].payment_date is None

    for bad_row in (
        {**future_null, "process_date": str(MON)},
        {**future_null, "process_date": None},
        {**future_null, "process_date": f"{MON.isoformat()}T00:00:00Z"},
        {**future_null, "process_date": "not-a-date"},
    ):
        bad_ex = {"corporate_actions": {"cash_dividends": [bad_row]}, "next_page_token": None}
        with pytest.raises(CorporateActionValidationError):
            provider(monkeypatch, MON, get=lambda *_a, _e=bad_ex, **_kw: httpx.Response(200, json=_e)).get_corporate_actions(["AAPL"], MON)

    # R3-M3: duplicate non-empty provider dividend id within same (symbol, session) fails closed.
    dup_env = {
        "corporate_actions": {"cash_dividends": [native_row(id="ca-dup", symbol="COST", rate=1.16), native_row(id="ca-dup", symbol="COST", rate=1.16)]},
        "next_page_token": None,
    }
    with pytest.raises(CorporateActionValidationError, match="duplicate cash_dividend id"):
        provider(monkeypatch, MON, get=lambda *_a, **_kw: httpx.Response(200, json=dup_env)).get_corporate_actions(["COST"], MON)
