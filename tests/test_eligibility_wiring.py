"""Tests for eligibility wiring into pipeline."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.state.portfolio_ledger import PortfolioLedger
from tradingagents.strategies.trading.execution_bridge import ExecutionBridge
from tradingagents.strategies.trading.portfolio_policy import PortfolioPolicyConfig


class TestCohortEligibilityWiring:
    def test_50k_profile_enables_shorts_on_cohort_config_and_policy(self, tmp_path):
        profile = SIZE_PROFILES["50k"]
        # Fail-closed default keeps live books long-only until a borrow feed is wired.
        default_cfg = DEFAULT_GENERATION_CONFIG.for_size_profile(profile)
        assert default_cfg.risk_gate.long_only is True
        ledger = PortfolioLedger(tmp_path / "ledger.db", "50k", Decimal("50000"))
        try:
            default_bridge = ExecutionBridge(default_cfg, ledger=ledger)
            assert default_bridge._force_long_only is True
            default_policy = PortfolioPolicyConfig.from_size_profile(
                profile, default_cfg.portfolio_policy, force_long_only=bool(default_cfg.risk_gate.long_only)
            )
            assert default_policy.short_eligible is False

            # Explicitly passing long_only=False or None unlocks 50k/100k shorts while 5k/10k stay long-only.
            for parent_long_only in (False, None):
                unlocked_parent = replace(
                    DEFAULT_GENERATION_CONFIG,
                    risk_gate=replace(DEFAULT_GENERATION_CONFIG.risk_gate, long_only=parent_long_only),
                )
                cfg = unlocked_parent.for_size_profile(profile)
                assert cfg.risk_gate.long_only is False
                assert unlocked_parent.for_size_profile(SIZE_PROFILES["5k"]).risk_gate.long_only is True
                assert unlocked_parent.for_size_profile(SIZE_PROFILES["10k"]).risk_gate.long_only is True
                bridge = ExecutionBridge(cfg, ledger=ledger)
                policy_cfg = PortfolioPolicyConfig.from_size_profile(
                    profile, cfg.portfolio_policy, force_long_only=bool(cfg.risk_gate.long_only)
                )
                assert policy_cfg.short_eligible is True
                assert policy_cfg.max_short_exposure_pct == profile.max_short_exposure_pct
                assert policy_cfg.margin_cash_buffer_pct == profile.margin_cash_buffer_pct
                assert not hasattr(bridge, "risk_gate")
                assert bridge._force_long_only is False
                assert bridge._max_open_chase_pct == cfg.portfolio_policy.max_open_chase_pct
        finally:
            ledger.close()

    def test_5k_profile_stays_long_only(self):
        profile = SIZE_PROFILES["5k"]
        assert not profile.short_eligible

    def test_config_has_short_selling_section(self):
        ss = DEFAULT_GENERATION_CONFIG.short_selling
        assert ss.borrow_cost_reject_above == 0.05

    def test_config_has_valid_portfolio_policy_without_legacy_options_flag(self):
        policy = DEFAULT_GENERATION_CONFIG.portfolio_policy
        assert policy.max_open_chase_pct == 0.05

    def test_bounded_model_is_gemini_hydrogen_high_effort(self):
        assert DEFAULT_GENERATION_CONFIG.bounded_model == "gemini-4-hydrogen"
        assert DEFAULT_GENERATION_CONFIG.bounded_effort == "high"
