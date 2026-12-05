"""Engine integration preserves required analysis and whole-sample failure."""
from dataclasses import replace
from threading import Barrier
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.learning.llm_analyzer import AnalysisResult
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.orchestration.daily_pipeline import DailyRunner
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService
from tradingagents.strategies.data_sources.registry import DataSourceRegistry


def make_engine(tmp_path, analyzer, workers=2):
    cfg = replace(DEFAULT_GENERATION_CONFIG, candidate_analysis_workers=workers)
    return DailyRunner(
        [],
        cfg,
        generation_id="gen_test",
        generation_commit="test-commit",
        state_dir=tmp_path,
        data_acquisition=DataAcquisitionService(cfg, registry=DataSourceRegistry()),
        analyzer=analyzer,
        strategies=[],
    )


def candidates():
    return [Candidate(ticker=symbol,date='2026-10-09',direction='long',score=.5,
        metadata={'needs_llm_analysis':True,'analysis_type':'supply_chain','headline':symbol})
        for symbol in ('AAPL','MSFT')]


def test_parallel_engine_uses_distinct_analyzers_preserves_order_and_provenance(tmp_path):
    barrier=Barrier(2,timeout=1)
    class Analyzer:
        def analyze_supply_chain(self,headline,*args,**kwargs):
            barrier.wait()
            return AnalysisResult(
                payload={'direction':'short','conviction':.8,'rationale':'validated source'},
                provenance={'symbol':headline},
            )
    rows=candidates()
    engine=make_engine(tmp_path,Analyzer())
    try:
        result=engine._enrich_with_llm(rows,'supply_chain')
        assert result==rows and [c.ticker for c in result]==['AAPL','MSFT']
        assert [c.metadata['model_provenance']['symbol'] for c in result]==['AAPL','MSFT']
        assert all(c.metadata['analysis_status']=='validated' for c in result)
    finally:
        engine.close()


def test_parallel_refusal_accounts_for_every_candidate_without_fallback(tmp_path):
    rows=candidates()
    engine=make_engine(tmp_path,None)
    try:
        result=engine._enrich_with_llm(rows,'supply_chain')
        assert result==rows
        assert all(c.journal_only and c.metadata['analysis_status']=='failed' for c in rows)
        assert all(c.metadata['analysis_failure_reason']=='analysis_unavailable' for c in rows)
    finally:
        engine.close()


def test_parallel_timeout_invalidates_completed_and_deterministic_candidates(tmp_path):
    from tradingagents.strategies.runtime_deadline import ModelDeadlineExceeded
    class Analyzer:
        def analyze_supply_chain(self,headline,*a,**k):
            if headline=='MSFT':raise ModelDeadlineExceeded('model_deadline_exhausted')
            return AnalysisResult(payload={'direction':'long','conviction':.8,'rationale':'complete'})
    rows=candidates()+[Candidate(ticker='BA',date='2026-10-09',direction='long',score=.5)]
    engine=make_engine(tmp_path,Analyzer())
    try:
        result=engine._enrich_with_llm(rows,'supply_chain')
        assert result==rows and all(c.journal_only for c in rows)
        assert all(c.metadata['analysis_failure_reason']=='model_deadline_exhausted' for c in rows)
        assert all(c.metadata['non_actionable_reason']=='model_sample_incomplete' for c in rows)
    finally:
        engine.close()
