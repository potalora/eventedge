from dataclasses import replace
from datetime import date
from threading import Event

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.metrics.health import classify_strategy_run
from tradingagents.strategies.metrics.models import MetricEpoch
from tradingagents.strategies.data_sources.registry import DataSourceRegistry
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import (
    DataAcquisitionService,
    _gather_with_timeout,
)


class _ScreenStrategy:
    def __init__(
        self,
        name: str,
        result: list[Candidate] | Exception,
        *,
        data_sources: tuple[str, ...] = ("finnhub",),
    ) -> None:
        self.name = name
        self.data_sources = list(data_sources)
        self._result = result

    def get_default_params(self, *, horizon: str) -> dict:
        return {}

    def screen(self, data: dict, trading_date: str, params: dict) -> list[Candidate]:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _DefaultParamsFailureStrategy(_ScreenStrategy):
    def get_default_params(self, *, horizon: str) -> dict:
        raise ValueError("bad strategy parameters")


class _OpenBBSource:
    name = "openbb"

    def __init__(self, available: bool) -> None:
        self._available = available

    def is_available(self) -> bool:
        return self._available


class _OpenBBRegistry:
    def __init__(self, available: bool) -> None:
        self.source = _OpenBBSource(available)

    def get(self, name: str):
        return self.source if name == "openbb" else None

    def available_sources(self) -> list[str]:
        return ["openbb"] if self.source.is_available() else []


def test_zero_candidates_with_healthy_sources_is_legitimate_no_event() -> None:
    record = classify_strategy_run(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        policy_id="30d",
        strategy="earnings_call",
        data_sources=("finnhub", "yfinance"),
        candidates=[],
        provider_errors={},
        exception=None,
    )

    assert record.status == "legitimate_no_event"
    assert record.evidence["candidate_count"] == 0


def test_provider_error_is_data_failure() -> None:
    record = classify_strategy_run(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        policy_id="30d",
        strategy="earnings_call",
        data_sources=("finnhub",),
        candidates=[],
        provider_errors={"finnhub": "timeout"},
        exception=None,
    )

    assert record.status == "data_failure"
    assert record.evidence["provider_errors"] == {"finnhub": "timeout"}


def test_exception_is_strategy_defect() -> None:
    record = classify_strategy_run(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        policy_id="30d",
        strategy="filing_analysis",
        data_sources=("edgar",),
        candidates=[],
        provider_errors={},
        exception=ValueError("bad filing"),
    )

    assert record.status == "strategy_defect"
    assert record.evidence["error_type"] == "ValueError"


def test_store_keeps_exactly_one_health_record_per_active_strategy(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    session = date(2026, 8, 3)
    strategies = get_paper_trade_strategies()
    records = [
        classify_strategy_run(
            epoch_id="epoch-1",
            session=session,
            policy_id="foundation-30d",
            strategy=strategy.name,
            data_sources=strategy.data_sources,
            candidates=[],
            provider_errors={},
            exception=None,
        )
        for strategy in strategies
    ]

    assert len({record.strategy for record in records}) == 5
    for record in records:
        store.save_strategy_health(record)
        store.save_strategy_health(record)

    stored = store.read_strategy_health(epoch_id="epoch-1", session=session)
    assert {record.strategy for record in stored} == {
        record.strategy for record in records
    }
    assert len(stored) == 5


def _runner(strategies, *, registry=None):
    runner = object.__new__(DailyRunner)
    runner.config = DEFAULT_GENERATION_CONFIG
    runner.strategies = list(strategies)
    runner._active_strategy_names = frozenset(s.name for s in runner.strategies)
    runner._disabled_strategies = {}
    runner._epoch_id = "epoch-1"
    runner._analyzer = None
    runner.data_acquisition = DataAcquisitionService(
        DEFAULT_GENERATION_CONFIG, registry=registry
    )
    return runner


def test_screen_and_enrich_returns_health_for_exception_zero_and_signals(
    tmp_path,
) -> None:
    signal = Candidate(
        ticker="AAPL",
        date="2026-08-03",
        direction="long",
        score=0.8,
        metadata={},
    )
    runner = _runner(
        [
            _ScreenStrategy("signals", [signal], data_sources=("yfinance",)),
            _ScreenStrategy("zero", [], data_sources=("yfinance",)),
            _ScreenStrategy("provider_failure", [], data_sources=("finnhub",)),
            _ScreenStrategy(
                "broken", ValueError("bad filing"), data_sources=("edgar",)
            ),
        ],
    )
    signals, regime, health = runner._screen_for_horizon(
        {"yfinance": {}, "finnhub": {"error": "timeout"}},
        "2026-08-03",
        "30d",
    )

    assert "timestamp" in regime
    assert [signal["strategy"] for signal in signals] == ["signals"]
    assert {record.strategy: record.status for record in health} == {
        "signals": "signals",
        "zero": "legitimate_no_event",
        "provider_failure": "data_failure",
        "broken": "strategy_defect",
    }


def test_absent_required_source_is_data_failure(tmp_path) -> None:
    runner = _runner(
        [_ScreenStrategy("missing_source", [], data_sources=("usaspending",))],
    )

    _, _, health = runner._screen_for_horizon({"finnhub": {}}, "2026-08-03", "30d")

    assert health[0].status == "data_failure"
    assert health[0].evidence["provider_errors"] == {
        "usaspending": "missing from shared data"
    }


def test_unavailable_required_source_is_explicit_data_failure(tmp_path) -> None:
    from tradingagents.strategies.data_sources.registry import DataSourceRegistry

    runner = _runner(
        [_ScreenStrategy("unavailable_source", [], data_sources=("usaspending",))],
        registry=DataSourceRegistry(),
    )
    data = runner.data_acquisition.fetch_all_data("2026-07-01", "2026-08-03")

    _, _, health = runner._screen_for_horizon(data, "2026-08-03", "30d")

    assert "usaspending" not in data
    assert health[0].status == "data_failure"
    assert health[0].evidence["provider_errors"] == {
        "usaspending": "missing from shared data"
    }


def test_available_openbb_enrichment_source_is_not_missing_data_failure(
    tmp_path,
) -> None:
    runner = _runner(
        [_ScreenStrategy("openbb_enriched", [], data_sources=("enrichment",))],
        registry=_OpenBBRegistry(available=True),
    )
    data = runner.data_acquisition.fetch_all_data("2026-07-01", "2026-08-03")

    _, _, health = runner._screen_for_horizon(
        {**data, "enrichment": {"enrichment_only": True}}, "2026-08-03", "30d"
    )

    assert "enrichment" not in data
    assert health[0].status == "legitimate_no_event"


def test_unavailable_openbb_enrichment_source_is_optional(
    tmp_path,
) -> None:
    runner = _runner(
        [_ScreenStrategy("openbb_enriched", [], data_sources=("enrichment",))],
        registry=_OpenBBRegistry(available=False),
    )
    data = runner.data_acquisition.fetch_all_data("2026-07-01", "2026-08-03")

    _, _, health = runner._screen_for_horizon(
        {**data, "enrichment": {"error": "source unavailable or skipped"}},
        "2026-08-03",
        "30d",
    )

    assert health[0].status == "legitimate_no_event"


def test_fetch_exception_is_retained_and_classified_as_data_failure(tmp_path) -> None:
    def failing_fetch() -> dict:
        raise RuntimeError("upstream unavailable")

    data = _gather_with_timeout(
        {"finnhub": (failing_fetch, ())},
        timeout_s=1,
        error_factory=lambda _name, exc: {"error": f"{type(exc).__name__}: {exc}"},
    )
    runner = _runner([_ScreenStrategy("provider_failure", [])])

    _, _, health = runner._screen_for_horizon(data, "2026-08-03", "30d")

    assert data["finnhub"]["error"] == "RuntimeError: upstream unavailable"
    assert health[0].status == "data_failure"


def test_timed_out_fetch_is_retained_and_classified_as_data_failure(tmp_path) -> None:
    release = Event()

    def slow_fetch() -> dict:
        release.wait(10)
        return {}

    try:
        data = _gather_with_timeout(
            {"finnhub": (slow_fetch, ())},
            timeout_s=0.001,
            error_factory=lambda _name, exc: {"error": f"{type(exc).__name__}: {exc}"},
        )
    finally:
        release.set()
    runner = _runner([_ScreenStrategy("provider_timeout", [])])

    _, _, health = runner._screen_for_horizon(data, "2026-08-03", "30d")

    assert "exceeded fetch timeout" in data["finnhub"]["error"]
    assert health[0].status == "data_failure"


def test_default_params_exception_is_strategy_defect_and_other_health_survives(
    tmp_path,
) -> None:
    runner = _runner(
        [
            _DefaultParamsFailureStrategy("bad_params", []),
            _ScreenStrategy("zero", []),
        ],
    )

    _, _, health = runner._screen_for_horizon({"finnhub": {}}, "2026-08-03", "30d")

    assert {record.strategy: record.status for record in health} == {
        "bad_params": "strategy_defect",
        "zero": "legitimate_no_event",
    }


def test_incomplete_strategy_health_invalidates_current_epoch(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    session = date(2026, 8, 3)
    store.save_epoch(
        MetricEpoch(
            epoch_id="epoch-1",
            generation_id="gen-004",
            generation_commit="a" * 40,
            behavior_hash="behavior",
            config_hash="config",
            metric_schema_version=2,
            execution_clock_version="close-v1",
            pricing_version="price-v1",
            cost_model_version="cost-v1",
            start_session=session,
            end_session=None,
            status="open",
            boundary_reason="started",
        )
    )
    orchestrator = _runner(
        [_ScreenStrategy("earnings_call", [], data_sources=("finnhub",))],
        registry=DataSourceRegistry(),
    )
    orchestrator._active_strategy_names = frozenset(
        strategy.name for strategy in get_paper_trade_strategies()
    )
    orchestrator.generation_db = store
    orchestrator.cohorts = [
        type("C", (), {"config": type("Cfg", (), {"name": "b1", "horizon": "30d"})(), "policy_id": "foundation-30d"})()
    ]
    orchestrator._policy_id_for_horizon = lambda h: f"foundation-{h}"
    orchestrator._include_retained_late_signals = lambda _s, _e, _h, sigs, hlth: (sigs, hlth)

    phase2 = orchestrator._run_phase2_screening(session.isoformat(), session, "epoch-1", datetime_from_session(session), {})
    assert phase2["unclassified_silence"] is True


def datetime_from_session(session: date):
    from datetime import datetime, timezone
    return datetime(session.year, session.month, session.day, 21, 0, tzinfo=timezone.utc)


def test_impostor_strategy_name_invalidates_current_epoch(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    session = date(2026, 8, 3)
    store.save_epoch(
        MetricEpoch(
            epoch_id="epoch-1",
            generation_id="gen-004",
            generation_commit="a" * 40,
            behavior_hash="behavior",
            config_hash="config",
            metric_schema_version=2,
            execution_clock_version="close-v1",
            pricing_version="price-v1",
            cost_model_version="cost-v1",
            start_session=session,
            end_session=None,
            status="open",
            boundary_reason="started",
        )
    )
    active_names = [strategy.name for strategy in get_paper_trade_strategies()]
    strategies = [
        _ScreenStrategy("impostor" if index == 0 else name, [], data_sources=())
        for index, name in enumerate(active_names)
    ]
    orchestrator = _runner(strategies, registry=DataSourceRegistry())
    orchestrator._active_strategy_names = frozenset(active_names)
    orchestrator.generation_db = store
    orchestrator.cohorts = [
        type("C", (), {"config": type("Cfg", (), {"name": "b1", "horizon": "30d"})(), "policy_id": "foundation-30d"})()
    ]
    orchestrator._policy_id_for_horizon = lambda h: f"foundation-{h}"
    orchestrator._include_retained_late_signals = lambda _s, _e, _h, sigs, hlth: (sigs, hlth)

    phase2 = orchestrator._run_phase2_screening(session.isoformat(), session, "epoch-1", datetime_from_session(session), {})
    assert phase2["unclassified_silence"] is True


def test_invalid_health_batch_writes_nothing_and_invalidates_exact_epoch(
    tmp_path,
) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    session = date(2026, 8, 3)
    epochs = [
        MetricEpoch(
            epoch_id=epoch_id,
            generation_id="gen-004",
            generation_commit="a" * 40,
            behavior_hash="behavior",
            config_hash="config",
            metric_schema_version=2,
            execution_clock_version="close-v1",
            pricing_version="price-v1",
            cost_model_version="cost-v1",
            start_session=session,
            end_session=None,
            status="open",
            boundary_reason="started",
        )
        for epoch_id in ("epoch-1", "epoch-2")
    ]
    for epoch in epochs:
        store.save_epoch(epoch)
    active_names = [strategy.name for strategy in get_paper_trade_strategies()]
    strategies = [_ScreenStrategy(name, [], data_sources=()) for name in active_names]
    orchestrator = _runner(strategies, registry=DataSourceRegistry())
    orchestrator._epoch_id = "wrong-epoch"
    orchestrator.generation_db = store
    orchestrator.cohorts = [
        type("C", (), {"config": type("Cfg", (), {"name": "b1", "horizon": "30d"})(), "policy_id": "foundation-30d"})()
    ]
    orchestrator._policy_id_for_horizon = lambda h: f"foundation-{h}"
    orchestrator._include_retained_late_signals = lambda _s, _e, _h, sigs, hlth: (sigs, hlth)

    phase2 = orchestrator._run_phase2_screening(session.isoformat(), session, "epoch-1", datetime_from_session(session), {})
    assert phase2["unclassified_silence"] is True
    assert store.read_strategy_health(epoch_id="epoch-1", session=session) == ()
    assert store.load_epoch("epoch-2").status == "open"


def test_configured_health_policy_is_horizon_scoped_without_conflicts(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    session = date(2026, 8, 3)
    store.save_epoch(
        MetricEpoch(
            epoch_id="epoch-1",
            generation_id="gen-004",
            generation_commit="a" * 40,
            behavior_hash="behavior",
            config_hash="config",
            metric_schema_version=2,
            execution_clock_version="close-v1",
            pricing_version="price-v1",
            cost_model_version="cost-v1",
            start_session=session,
            end_session=None,
            status="open",
            boundary_reason="started",
        )
    )
    active_names = [strategy.name for strategy in get_paper_trade_strategies()]
    orchestrator = DailyRunner.__new__(DailyRunner)
    orchestrator.config = replace(
        DEFAULT_GENERATION_CONFIG,
        paper_ledger=replace(
            DEFAULT_GENERATION_CONFIG.paper_ledger, policy_id="configured-policy"
        ),
    )

    policies = [
        orchestrator._policy_id_for_horizon(horizon) for horizon in ("30d", "3m")
    ]
    for policy_id in policies:
        for name in active_names:
            store.save_strategy_health(
                classify_strategy_run(
                    epoch_id="epoch-1",
                    session=session,
                    policy_id=policy_id,
                    strategy=name,
                    data_sources=(),
                    candidates=[],
                    provider_errors={},
                    exception=None,
                )
            )

    stored = store.read_strategy_health(epoch_id="epoch-1", session=session)
    assert len(stored) == 10
    assert set(policies) == {record.policy_id for record in stored}
