"""Strategy health classification, optional enrichment, timeout retention, and epoch silence guards."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from threading import Event

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.metrics.models import MetricEpoch
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService, _gather_with_timeout
from tradingagents.strategies.state.generation_db import GenerationDB

SESSION = date(2026, 8, 3)


class _ScreenStrategy:
    def __init__(self, name: str, result: list[Candidate] | Exception, *, data_sources: tuple[str, ...] = ("finnhub",), fail_params: bool = False) -> None:
        self.name = name
        self.data_sources = list(data_sources)
        self._result = result
        self._fail_params = fail_params

    def get_default_params(self, *, horizon: str) -> dict:
        if self._fail_params:
            raise ValueError("bad strategy parameters")
        return {}

    def screen(self, data: dict, trading_date: str, params: dict) -> list[Candidate]:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _runner(strategies, *, registry=None) -> DailyRunner:
    r = object.__new__(DailyRunner)
    r.config = DEFAULT_GENERATION_CONFIG
    r.strategies = list(strategies)
    r._active_strategy_names = frozenset(s.name for s in r.strategies)
    r._disabled_strategies = {}
    r._epoch_id = "epoch-1"
    r._analyzer = None
    r.data_acquisition = DataAcquisitionService(DEFAULT_GENERATION_CONFIG, registry=registry)
    return r


def _save_epoch(store: GenerationDB, epoch_id: str) -> None:
    store.save_epoch(MetricEpoch(epoch_id, "gen-004", "a" * 40, "behavior", "config", 2, "close-v1", "price-v1", "cost-v1", SESSION, None, "open", "started"))


def test_classify_strategy_run_and_idempotent_store_persistence(tmp_path) -> None:
    assert classify_strategy_run(epoch_id="e", session=SESSION, policy_id="30d", strategy="earnings_call", data_sources=("finnhub",), candidates=[], provider_errors={}, exception=None).status == "legitimate_no_event"
    assert classify_strategy_run(epoch_id="e", session=SESSION, policy_id="30d", strategy="earnings_call", data_sources=("finnhub",), candidates=[], provider_errors={"finnhub": "timeout"}, exception=None).status == "data_failure"
    defect = classify_strategy_run(epoch_id="e", session=SESSION, policy_id="30d", strategy="filing_analysis", data_sources=("edgar",), candidates=[], provider_errors={}, exception=ValueError("bad"))
    assert defect.status == "strategy_defect" and defect.evidence["error_type"] == "ValueError"

    store = GenerationDB(tmp_path / "m.sqlite3")
    store.initialize()
    for s in get_paper_trade_strategies():
        rec = classify_strategy_run(epoch_id="epoch-1", session=SESSION, policy_id="foundation-30d", strategy=s.name, data_sources=s.data_sources, candidates=[], provider_errors={}, exception=None)
        store.save_strategy_health(rec)
        store.save_strategy_health(rec)
    assert len(store.read_strategy_health(epoch_id="epoch-1", session=SESSION)) == 5

    # Configured health policy is horizon-scoped without conflicts.
    orch = DailyRunner.__new__(DailyRunner)
    orch.config = replace(DEFAULT_GENERATION_CONFIG, paper_ledger=replace(DEFAULT_GENERATION_CONFIG.paper_ledger, policy_id="cfg-pol"))
    policies = [orch._policy_id_for_horizon(h) for h in ("30d", "3m")]
    for pid in policies:
        for s in get_paper_trade_strategies():
            store.save_strategy_health(classify_strategy_run(epoch_id="e2", session=SESSION, policy_id=pid, strategy=s.name, data_sources=(), candidates=[], provider_errors={}, exception=None))
    stored2 = store.read_strategy_health(epoch_id="e2", session=SESSION)
    assert len(stored2) == 10 and {r.policy_id for r in stored2} == set(policies)


def test_screen_health_classification_optional_enrichment_and_gather_timeout() -> None:
    sig = Candidate(ticker="AAPL", date="2026-08-03", direction="long", score=0.8, metadata={})
    r = _runner([
        _ScreenStrategy("signals", [sig], data_sources=("yfinance",)),
        _ScreenStrategy("zero", [], data_sources=("yfinance",)),
        _ScreenStrategy("provider_failure", [], data_sources=("finnhub",)),
        _ScreenStrategy("broken", ValueError("bad"), data_sources=("edgar",)),
        _ScreenStrategy("bad_params", [], data_sources=("yfinance",), fail_params=True),
        _ScreenStrategy("missing_src", [], data_sources=("usaspending",)),
        _ScreenStrategy("opt_enrich", [], data_sources=("enrichment",)),
    ])
    sigs, regime, health = r._screen_for_horizon(
        {"yfinance": {}, "finnhub": {"error": "timeout"}, "enrichment": {"error": "unavailable"}},
        "2026-08-03", "30d",
    )
    assert "timestamp" in regime and [s["strategy"] for s in sigs] == ["signals"]
    assert {h.strategy: h.status for h in health} == {
        "signals": "signals", "zero": "legitimate_no_event", "provider_failure": "data_failure",
        "broken": "strategy_defect", "bad_params": "strategy_defect", "missing_src": "data_failure",
        "opt_enrich": "legitimate_no_event",
    }

    # Fetch exception & timeout in _gather_with_timeout are retained as data_failure.
    d_err = _gather_with_timeout({"finnhub": (lambda: (_ for _ in ()).throw(RuntimeError("down")), ())}, timeout_s=1, error_factory=lambda _n, e: {"error": f"{type(e).__name__}: {e}"})
    assert _runner([_ScreenStrategy("p", [])])._screen_for_horizon(d_err, "2026-08-03", "30d")[2][0].status == "data_failure"
    rel = Event()
    try:
        d_tmo = _gather_with_timeout({"finnhub": (lambda: (rel.wait(10), {})[1], ())}, timeout_s=0.001, error_factory=lambda _n, e: {"error": str(e)})
    finally:
        rel.set()
    assert "exceeded fetch timeout" in d_tmo["finnhub"]["error"]


def test_unclassified_silence_missing_impostor_and_epoch_mismatch(tmp_path) -> None:
    store = GenerationDB(tmp_path / "m.sqlite3")
    store.initialize()
    _save_epoch(store, "epoch-1")
    _save_epoch(store, "epoch-2")
    active = [s.name for s in get_paper_trade_strategies()]
    dt = datetime(2026, 8, 3, 21, 0, tzinfo=timezone.utc)

    for strategies, epoch_attr in (
        ([_ScreenStrategy("earnings_call", [], data_sources=("finnhub",))], "epoch-1"),
        ([_ScreenStrategy("impostor" if i == 0 else n, [], data_sources=()) for i, n in enumerate(active)], "epoch-1"),
        ([_ScreenStrategy(n, [], data_sources=()) for n in active], "wrong-epoch"),
    ):
        orch = _runner(strategies, registry=DataSourceRegistry())
        orch._active_strategy_names = frozenset(active)
        orch._epoch_id = epoch_attr
        orch.generation_db = store
        orch.cohorts = [type("C", (), {"config": type("Cfg", (), {"name": "b1", "horizon": "30d"})(), "policy_id": "foundation-30d"})()]
        orch._policy_id_for_horizon = lambda h: f"foundation-{h}"
        orch._include_retained_late_signals = lambda _s, _e, _h, sigs, hlth: (sigs, hlth)
        phase2 = orch._run_phase2_screening(SESSION.isoformat(), SESSION, "epoch-1", dt, {})
        assert phase2["unclassified_silence"] is True

    assert store.read_strategy_health(epoch_id="epoch-1", session=SESSION) == ()
    assert store.load_epoch("epoch-2").status == "open"
