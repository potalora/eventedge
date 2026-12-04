from dataclasses import replace
from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import GenerationConfig


class TestAutoresearchConfig:
    def test_generation_config_exists(self):
        assert isinstance(DEFAULT_GENERATION_CONFIG, GenerationConfig)

    def test_all_expected_fields_present(self):
        cfg = DEFAULT_GENERATION_CONFIG
        expected_fields = [
            "enabled_strategies",
            "thesis_model",
            "thesis_effort",
            "portfolio_committee_model",
            "portfolio_committee_effort",
            "bounded_model",
            "bounded_effort",
            "blocked_tickers",
            "candidate_analysis_workers",
            "total_capital",
            "execution_mode",
            "paper_ledger",
            "portfolio_policy",
            "risk_discipline",
            "short_selling",
            "risk_gate",
            "finnhub_reliability",
        ]
        for key in expected_fields:
            assert hasattr(cfg, key), f"Missing field: {key}"

    def test_numeric_types(self):
        cfg = DEFAULT_GENERATION_CONFIG
        assert isinstance(cfg.candidate_analysis_workers, int)
        assert isinstance(cfg.total_capital, float)
        assert isinstance(cfg.thesis_model, str)
        assert cfg.thesis_model == "gemini-4-neon"
        assert cfg.portfolio_committee_model == "gemini-4-neon"
        assert cfg.bounded_model == "gemini-4-hydrogen"

    def test_config_is_immutable_and_replaceable(self):
        updated = replace(DEFAULT_GENERATION_CONFIG, candidate_analysis_workers=16)
        assert updated.candidate_analysis_workers == 16
        assert DEFAULT_GENERATION_CONFIG.candidate_analysis_workers == 32

    def test_finnhub_reliability_defaults_are_endpoint_scoped_and_bounded(self):
        policy = DEFAULT_GENERATION_CONFIG.finnhub_reliability

        assert policy.earnings_calendar.read_timeout_s > (
            policy.company_peers.read_timeout_s
        )
        assert policy.earnings_calendar.max_attempts == 3
        assert policy.company_peers.max_attempts == 2
        assert policy.company_news.max_attempts == 3
        assert policy.workflow_budget_s == 240.0
        assert policy.workflow_budget_s <= 300.0 - 30.0
