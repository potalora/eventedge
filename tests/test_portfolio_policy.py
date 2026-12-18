"""Pure unit tests for PortfolioPolicy caps, inverse-vol sizing, shorts, borrow, and cash/margin buffers."""
from __future__ import annotations

import dataclasses

import pandas as pd
import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.config import SIZE_PROFILES
from tradingagents.strategies.modules.base import Candidate
from tradingagents.strategies.trading.portfolio_committee import TradeRecommendation
from tradingagents.strategies.trading.portfolio_policy import (
    PolicyPosition,
    PortfolioPolicy,
    PortfolioPolicyConfig,
    PortfolioRiskContext,
    annualized_volatility,
    build_portfolio_risk_context,
)


def _pcfg(size: str = "100k") -> PortfolioPolicyConfig:
    return PortfolioPolicyConfig.from_size_profile(SIZE_PROFILES[size], DEFAULT_GENERATION_CONFIG.portfolio_policy)


def _pos(ticker: str, weight: float, *, direction: str = "long", sector: str = "Diversified",
         strategies: tuple[str, ...] = ("existing",), risks: tuple[str, ...] = ("existing-risk",)) -> PolicyPosition:
    return PolicyPosition(ticker=ticker, direction=direction, weight=weight, sector=sector, strategy_tags=strategies, risk_tags=risks)


def _ctx(*, size: str = "100k", positions: tuple[PolicyPosition, ...] = (), pending: tuple[PolicyPosition, ...] = (),
         cash: float = 100_000.0, sectors: dict[str, str] | None = None, volatility: dict[str, float] | None = None,
         borrow_available: dict[str, bool] | None = None, margin_used: float = 0.0,
         consumed_event_keys: frozenset[str] = frozenset(), require_borrow: bool = True) -> PortfolioRiskContext:
    return PortfolioRiskContext(
        portfolio_value=100_000.0, cash=cash, positions=positions, pending_positions=pending,
        sectors=sectors or {}, annualized_volatility=volatility or {}, earnings_dates={}, short_interest={},
        borrow_available=borrow_available or {}, margin_used=margin_used, consumed_event_keys=consumed_event_keys,
        config=_pcfg(size), require_borrow=require_borrow,
    )


def _rec(ticker: str, weight: float, *, direction: str = "long", strategies: tuple[str, ...] = ("new-strategy",),
         risks: tuple[str, ...] = ("new-risk",), event_key: str | None = None, journal_only: bool = False) -> TradeRecommendation:
    return TradeRecommendation(
        ticker=ticker, direction=direction, position_size_pct=weight, confidence=0.8, rationale="test",
        event_key=event_key or f"event:{ticker}", strategy_tags=strategies, risk_tags=risks, journal_only=journal_only,
    )


def test_config_profiles_immutability_and_context_normalization() -> None:
    cand = Candidate(ticker="MSFT", date="2026-07-31", event_key="ev1", source_event_keys=("d1",), strategy_tags=("s1",), risk_tags=("r1",), journal_only=True)
    rec = TradeRecommendation(ticker="MSFT", direction="long", position_size_pct=0.08, confidence=0.8, rationale="r",
                              event_key=cand.event_key, source_event_keys=cand.source_event_keys, strategy_tags=cand.strategy_tags, risk_tags=cand.risk_tags, journal_only=cand.journal_only)
    assert (rec.event_key, rec.source_event_keys, rec.strategy_tags, rec.risk_tags, rec.journal_only) == ("ev1", ("d1",), ("s1",), ("r1",), True)

    expected_limits = {"5k": (0.50, 0.25), "10k": (0.40, 0.20), "50k": (0.25, 0.15), "100k": (0.20, 0.10)}
    settings = DEFAULT_GENERATION_CONFIG.portfolio_policy
    assert (settings.version, settings.volatility_lookback_sessions, settings.annualized_volatility_floor, settings.max_open_chase_pct) == ("portfolio_policy_v2", 60, 0.15, 0.05)
    assert annualized_volatility(pd.DataFrame({"Close": [100.0] * 80}), lookback_sessions=60, floor=0.15) == 0.15
    with pytest.raises(TypeError):
        PortfolioPolicyConfig()
    for sz, lim in expected_limits.items():
        prof = SIZE_PROFILES[sz]
        cfg = PortfolioPolicyConfig.from_size_profile(prof, settings)
        assert (prof.max_strategy_exposure_pct, prof.max_event_cluster_exposure_pct) == lim
        assert not hasattr(prof, "max_position_risk_contribution_pct") and not hasattr(cfg, "max_position_risk_contribution_pct")
        assert (cfg.max_positions, cfg.max_position_pct, cfg.max_sector_exposure_pct, cfg.short_eligible) == (prof.max_positions, prof.max_position_pct, prof.sector_concentration_cap, prof.short_eligible)
        with pytest.raises(dataclasses.FrozenInstanceError):
            cfg.max_strategy_exposure_pct = 1.0  # type: ignore[misc]

    ed = {"MSFT": 12}
    ctx = build_portfolio_risk_context(
        portfolio_value=100_000.0, cash=75_000.0,
        current_positions=[{"ticker": "AAPL", "direction": "long", "marked_value": 10_000.0, "sector": "Technology", "strategy_tags": ("earnings_call", "filing_analysis"), "risk_tags": ("event:aapl",)}],
        pending_positions=[{"ticker": "MSFT", "direction": "long", "marked_value": 8_000.0, "sector": "Technology", "strategy_tags": ("s2",), "risk_tags": ("r2",)}],
        price_cache={}, earnings_dates=ed, short_interest={"MSFT": 2.0}, borrow_available={"MSFT": True}, margin_used=0.0, consumed_event_keys={"ev-old"}, config=_pcfg(),
    )
    ed["MSFT"] = 99
    assert ctx.positions[0].weight == 0.10 and ctx.pending_positions[0].weight == 0.08 and ctx.earnings_dates["MSFT"] == 12
    with pytest.raises(TypeError):
        ctx.earnings_dates["AAPL"] = 3  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.cash = 0.0  # type: ignore[misc]

    stags, rtags = ["s1"], ["r1"]
    pos = PolicyPosition(ticker="MSFT", direction="long", weight=0.08, sector="Tech", strategy_tags=stags, risk_tags=rtags)
    stags.append("s2")
    rtags.append("r2")
    assert pos.strategy_tags == ("s1",) and pos.risk_tags == ("r1",)


def test_strategy_event_sector_rounding_and_inverse_vol_sizing() -> None:
    pol = PortfolioPolicy()
    # Multi-tag strategy cap & event cluster cap & sequential current+pending+prior accounting.
    assert [r.position_size_pct for r in pol.apply([_rec("MSFT", 0.08, strategies=("earnings_call", "filing_analysis"))], _ctx(positions=(_pos("AAPL", 0.18, sector="Consumer", strategies=("earnings_call", "filing_analysis")),), sectors={"MSFT": "Technology"}))] == pytest.approx([0.02])
    assert [r.position_size_pct for r in pol.apply([_rec("MSFT", 0.08, risks=("cluster:q2",))], _ctx(positions=(_pos("AAPL", 0.09, sector="Consumer", risks=("cluster:q2",)),), sectors={"MSFT": "Technology"}))] == pytest.approx([0.01])
    seq = pol.apply(
        [_rec("JNJ", 0.08, strategies=("shared",), risks=("r:j",)), _rec("XOM", 0.08, strategies=("shared",), risks=("r:x",))],
        _ctx(positions=(_pos("AAPL", 0.04, sector="Consumer", strategies=("shared",)),), pending=(_pos("MSFT", 0.04, sector="Tech", strategies=("shared",)),), sectors={"JNJ": "Healthcare", "XOM": "Energy"}),
    )
    assert [(r.ticker, round(r.position_size_pct, 4)) for r in seq] == [("JNJ", 0.08), ("XOM", 0.04)]

    # Rounding residue rejection after sequential trim & unusable rounded headroom threshold.
    res_ctx = _ctx(size="10k", positions=(
        _pos("AMTB", 0.12016539744188305, sector="Financial Services", strategies=("earnings_call",)),
        _pos("ARLP", 0.0989840401691666, sector="Energy", strategies=("earnings_call",)),
        _pos("GRC", 0.12096756965444569, sector="Industrials", strategies=("earnings_call",)),
    ), sectors={"AMT": "Real Estate", "ACU": "Consumer Defensive"})
    acc, decs = pol.evaluate([_rec("AMT", 0.12, strategies=("earnings_call",)), _rec("ACU", 0.08, strategies=("earnings_call",))], res_ctx)
    assert [(a.ticker, a.position_size_pct) for a in acc] == [("AMT", 0.05988299)]
    assert [(d.ticker, d.decision, d.reason) for d in decs] == [("AMT", "trimmed", "strategy:earnings_call"), ("ACU", "rejected", "strategy:earnings_call")]

    for rem, exp in ((0.9e-9, 0.0), (4.9e-9, 0.0), (5.1e-9, 1e-8)):
        a2, d2 = pol.evaluate([_rec("ACU", 0.08, strategies=("earnings_call",))], _ctx(size="10k", positions=(_pos("AMTB", 0.4 - rem, strategies=("earnings_call",)),), sectors={"ACU": "Consumer"}))
        assert d2[0].approved_weight == exp and bool(a2) is bool(exp)

    # Continuous inverse-vol sizing applies identically from position #1 and position #4 (0.08 * 0.15 / 0.60 = 0.02).
    three = tuple(_pos(f"T{i}", 0.05, sector=f"S{i}", strategies=(f"s{i}",), risks=(f"r{i}",)) for i in range(3))
    assert pol.apply([_rec("MSFT", 0.08)], _ctx(sectors={"MSFT": "Technology"}, volatility={"MSFT": 0.60}))[0].position_size_pct == pytest.approx(0.02)
    assert pol.apply([_rec("MSFT", 0.08)], _ctx(positions=three, sectors={"MSFT": "Technology"}, volatility={"MSFT": 0.60}))[0].position_size_pct == pytest.approx(0.02)

    # Sector cap (case/whitespace normalized), max_position cap & deterministic tie priority.
    assert pol.apply([_rec("MSFT", 0.08)], _ctx(positions=(_pos("AAPL", 0.23, sector="Technology"),), sectors={"MSFT": "  technology  "}))[0].position_size_pct == pytest.approx(0.02)
    assert pol.apply([_rec("MSFT", 0.12)], _ctx())[0].position_size_pct == pytest.approx(0.08)
    assert pol.validate(_rec("MSFT", 0.09), _ctx(positions=(_pos("AAPL", 0.17, sector="Technology"),), sectors={"MSFT": "Technology"})) == (False, "max_position")


def test_hard_rejections_short_caps_borrow_and_pending_cash_margin_buffers() -> None:
    pol = PortfolioPolicy()
    assert pol.validate(_rec("MSFT", 0.01), _ctx(positions=(_pos("MSFT", 0.02),))) == (False, "duplicate_ticker")
    assert pol.validate(_rec("MSFT", 0.01), _ctx(pending=(_pos("MSFT", 0.02),))) == (False, "duplicate_ticker")
    assert pol.validate(_rec("MSFT", 0.0, journal_only=True), _ctx()) == (False, "journal_only")
    assert pol.validate(_rec("MSFT", 0.0, event_key="ev:used"), _ctx(consumed_event_keys=frozenset({"ev:used"}))) == (False, "consumed_event")
    assert pol.validate(_rec("MSFT", 0.0), _ctx()) == (False, "nonpositive_weight")
    assert pol.validate(_rec("MSFT", -0.01), _ctx()) == (False, "nonpositive_weight")

    full_5k = tuple(_pos(f"T{i}", 0.01, sector=f"S{i}", strategies=(f"s{i}",), risks=(f"r{i}",)) for i in range(SIZE_PROFILES["5k"].max_positions))
    assert pol.validate(_rec("MSFT", 0.01), _ctx(size="5k", positions=full_5k)) == (False, "max_positions")

    # Short single/total caps, correlated shorts (known/unknown/normalized sector), and borrow checks.
    assert pol.apply([_rec("MSFT", 0.08, direction="short")], _ctx(sectors={"MSFT": "Technology"}, borrow_available={"MSFT": True}))[0].position_size_pct == pytest.approx(0.05)
    shorts4 = tuple(_pos(f"S{i}", 0.045, direction="short", sector=f"S{i}", strategies=(f"s{i}",), risks=(f"r{i}",)) for i in range(4))
    assert pol.apply([_rec("MSFT", 0.05, direction="short")], _ctx(positions=shorts4, sectors={"MSFT": "Technology"}, borrow_available={"MSFT": True}))[0].position_size_pct == pytest.approx(0.02)

    for sec, lookup in (("Technology", {"MSFT": " technology "}), ("Unknown", {})):
        assert pol.validate(
            _rec("MSFT", 0.02, direction="short"),
            _ctx(size="50k", positions=(_pos("AAPL", 0.02, direction="short", sector=sec),), pending=(_pos("NVDA", 0.02, direction="short", sector=sec),), sectors=lookup, borrow_available={"MSFT": True}),
        ) == (False, "max_correlated_shorts")

    assert pol.validate(_rec("MSFT", 0.02, direction="short"), _ctx(sectors={"MSFT": "Tech"}, borrow_available={})) == (False, "borrow_unavailable")
    assert pol.validate(_rec("MSFT", 0.02, direction="short"), _ctx(sectors={"MSFT": "Tech"}, borrow_available={"MSFT": False})) == (False, "borrow_unavailable")
    assert pol.validate(_rec("MSFT", 0.02, direction="short"), _ctx(size="50k", sectors={"MSFT": "Tech"}, require_borrow=False)) == (True, "")

    # Pending long cash floor & pending short 0.5x Reg-T margin buffer.
    assert pol.apply([_rec("MSFT", 0.08)], _ctx(pending=(_pos("AAPL", 0.10, sector="Consumer"),), cash=30_000.0, sectors={"MSFT": "Tech"}))[0].position_size_pct == pytest.approx(0.05)
    assert pol.apply([_rec("MSFT", 0.05, direction="short")], _ctx(pending=(_pos("AAPL", 0.04, direction="short", sector="Consumer"),), cash=23_500.0, margin_used=5_000.0, sectors={"MSFT": "Tech"}, borrow_available={"MSFT": True}))[0].position_size_pct == pytest.approx(0.03)


def test_size_order_tight_bp_sequential_buy_cash_reserve_and_directional_open_trim() -> None:
    """IR-B1 (sequential tight-BP BUY), IR-M1 (no double-count cash reserve), IR-M2 (directional open trim gap)."""
    from decimal import Decimal
    from tradingagents.strategies.execution.cost_model import PaperCostModel

    cost_model = PaperCostModel()
    p_cfg = PortfolioPolicyConfig(
        profile_name="10k", version="portfolio_policy_v2",
        max_positions=8, max_position_pct=0.25, max_sector_exposure_pct=1.0,
        max_strategy_exposure_pct=1.0, max_event_cluster_exposure_pct=1.0,
        short_eligible=False, max_short_exposure_pct=0.0, max_single_short_pct=0.0,
        max_correlated_shorts=0, cash_reserve_pct=0.0, margin_cash_buffer_pct=0.0,
        volatility_lookback_sessions=60, annualized_volatility_floor=0.15, max_open_chase_pct=0.05,
    )

    # IR-B1: multi-order tight-BP BUY never over-stages above sequential remaining BP.
    policy = PortfolioPolicy()
    recs = [
        TradeRecommendation("AAA", "long", 0.25, 0.9, "r1", ["earnings_call"]),
        TradeRecommendation("BBB", "long", 0.25, 0.9, "r2", ["earnings_call"]),
    ]
    ctx_tight = build_portfolio_risk_context(
        portfolio_value=10000.0, cash=3000.0, current_positions=[], pending_positions=[],
        price_cache=None, annualized_volatility_evidence={"AAA": 0.15, "BBB": 0.15},
        earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=0.0, consumed_event_keys=frozenset(), config=p_cfg, require_borrow=False,
        net_equity=Decimal("10000"), buying_power=Decimal("3000"), cash_decimal=Decimal("3000"),
        margin_used_decimal=Decimal("0"), min_position_value=Decimal("100"),
    )
    approved_recs, decisions = policy.evaluate(
        recs, ctx_tight, reference_prices={"AAA": Decimal("250"), "BBB": Decimal("250")},
        cost_fn=cost_model.estimate_entry_cost,
    )
    assert len(approved_recs) == 2 and len(decisions) == 2
    sd_a, sd_b = policy.last_sizing_decisions["AAA"], policy.last_sizing_decisions["BBB"]
    assert sd_a.approved_qty == 9 and sd_b.approved_qty == 2
    assert (sd_a.approved_qty + sd_b.approved_qty) * Decimal("250") <= Decimal("3000")

    # IR-M1: buy cash_reserve doesn't double-count entry_cost (10 * 199.80 + 10bps = 1999.998 <= 2000).
    cfg_m1 = dataclasses.replace(p_cfg, max_position_pct=0.50, cash_reserve_pct=0.80)
    ctx_m1 = build_portfolio_risk_context(
        portfolio_value=10000.0, cash=10000.0, current_positions=[], pending_positions=[],
        price_cache=None, annualized_volatility_evidence={"CCC": 0.15},
        earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=0.0, consumed_event_keys=frozenset(), config=cfg_m1, require_borrow=False,
        net_equity=Decimal("10000"), buying_power=Decimal("10000"), cash_decimal=Decimal("10000"),
        margin_used_decimal=Decimal("0"), min_position_value=Decimal("100"),
    )
    assert PortfolioPolicy().size_order(
        TradeRecommendation("CCC", "long", 0.20, 0.9, "r", ["earnings_call"]),
        ctx_m1, Decimal("199.80"), cost_fn=cost_model.estimate_entry_cost,
    ).approved_qty == 10

    # IR-M2: T+1 open trim allows favorable -8% gap-down on equity drop, rejects adverse +8% gap-up.
    cfg_m2 = dataclasses.replace(p_cfg, max_position_pct=0.20, max_open_chase_pct=0.05)
    ctx_m2 = build_portfolio_risk_context(
        portfolio_value=9000.0, cash=9000.0, current_positions=[], pending_positions=[],
        price_cache=None, annualized_volatility_evidence={"DDD": 0.15},
        earnings_dates={}, short_interest={}, borrow_available={},
        margin_used=0.0, consumed_event_keys=frozenset(), config=cfg_m2, require_borrow=False,
        net_equity=Decimal("9000"), buying_power=Decimal("9000"), cash_decimal=Decimal("9000"),
        margin_used_decimal=Decimal("0"), min_position_value=Decimal("100"),
    )
    fav = PortfolioPolicy().size_order(
        TradeRecommendation("DDD", "long", 0.20, 0.9, "r", ["earnings_call"]), ctx_m2, Decimal("92"),
        cost_fn=cost_model.estimate_entry_cost, max_qty=20, staged_notional=Decimal("1840"),
        adverse_gap_pct=-0.08, abs_gap_pct=0.08, staged_cap_notional=Decimal("2000"),
    )
    assert fav.approved_qty == 19 and fav.trimmed_at_open is True and not fav.hard_rejected
    adv = PortfolioPolicy().size_order(
        TradeRecommendation("DDD", "long", 0.20, 0.9, "r", ["earnings_call"]), ctx_m2, Decimal("108"),
        cost_fn=cost_model.estimate_entry_cost, max_qty=20, staged_notional=Decimal("2160"),
        adverse_gap_pct=0.08, abs_gap_pct=0.08, staged_cap_notional=Decimal("2000"),
    )
    assert adv.approved_qty == 0 and adv.hard_rejected is True and "max_open_chase_pct" in adv.reason
