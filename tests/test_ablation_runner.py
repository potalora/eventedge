"""Behavioral tests for 4-arm paired ablation runner and committee prompt updates."""

from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import socket
from typing import Any

import pytest

from tradingagents.default_config import DEFAULT_GENERATION_CONFIG
from tradingagents.strategies.experiments.ablation import (
    CANONICAL_ARMS,
    deterministic_derangement,
    format_ablation_json,
    format_ablation_markdown,
    parse_arms_arg,
    run_paired_ablation,
    shuffle_session_candidates,
    write_ablation_report,
)
from tradingagents.strategies.experiments.stats import benjamini_hochberg, ttest_1samp
from tradingagents.strategies.experiments.trial_ledger import read_trial_ledger
from tradingagents.strategies.llm_utils import request_receipt
from tradingagents.strategies.state.generation_db import GenerationDB
from tradingagents.strategies.trading.portfolio_committee import PortfolioCommittee

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_worktree_import_resolution() -> None:
    import tradingagents

    assert REPO_ROOT in Path(tradingagents.__file__).resolve().parents


def _build_synthetic_db(
    db_path: Path,
    *,
    n_sessions: int = 8,
    include_single_ticker_session: bool = False,
    split_mode: str | None = None,
) -> Path:
    """Create a minimal v3 generation.sqlite3 purely inside ``tmp_path``."""
    base = date(2026, 3, 2)
    cal: list[str] = []
    cur = base
    total_days = n_sessions + 6
    while len(cal) < total_days:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    with GenerationDB(db_path) as db:
        with db.connect() as conn:
            conn.execute(
                """INSERT INTO metric_epochs
                   (epoch_id, generation_id, schema_version, status, start_session, payload_json)
                   VALUES ('ep1', 'gen-test', 3, 'active', ?, '{}')""",
                (cal[0],),
            )
            tickers = ("AAPL", "MSFT", "NVDA")
            for t_idx, tkr in enumerate(tickers):
                px = 100.0 + 10.0 * t_idx
                for d_idx, sess in enumerate(cal):
                    adj_flag = 0 if split_mode is not None and tkr == "AAPL" else 1
                    if split_mode is not None and tkr == "AAPL" and d_idx == 2:
                        px = px * 0.5  # 2-for-1 split halving raw price
                    elif d_idx > 0:
                        # Different deterministic return profiles across tickers
                        drift = 0.015 if tkr == "AAPL" else (-0.012 if tkr == "MSFT" else 0.004)
                        px = px * (1.0 + drift + (0.003 * ((d_idx + t_idx) % 3 - 1)))
                    conn.execute(
                        """INSERT INTO marks
                           (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted)
                           VALUES (?, ?, ?, ?, ?, ?, ?, 'test', ?, ?)""",
                        (
                            f"m-{tkr}-{sess}",
                            tkr,
                            sess,
                            f"{px:.4f}",
                            f"{px:.4f}",
                            f"{px:.4f}",
                            f"{px:.4f}",
                            f"{sess}T20:00:00Z",
                            adj_flag,
                        ),
                    )
            if split_mode in ("verified", "unverified"):
                conn.execute(
                    """INSERT INTO corporate_actions
                       (action_id, ticker, session, action_type, ratio, cash_per_share,
                        source, fetched_at, verified)
                       VALUES ('ca1', 'AAPL', ?, 'split', '2.0', NULL, 'test', ?, ?)""",
                    (cal[2], f"{cal[2]}T20:00:00Z", 1 if split_mode == "verified" else 0),
                )

            for s_idx in range(n_sessions):
                sess = cal[s_idx]
                regime_payload = json.dumps({"overall_regime": "normal", "vix_level": 16.0})
                conn.execute(
                    """INSERT INTO regime_snapshots
                       (session, epoch_id, regime_label, vix_close, payload_json, payload_sha256, captured_at)
                       VALUES (?, 'ep1', 'normal', '16.0', ?, 'sha', ?)""",
                    (sess, regime_payload, f"{sess}T20:00:00Z"),
                )
                session_tickers = (
                    ("AAPL",)
                    if include_single_ticker_session and s_idx == n_sessions - 1
                    else tickers
                )
                for tkr in session_tickers:
                    sig_id = f"sig-{sess}-{tkr}"
                    raw_score = 0.48 if tkr == "AAPL" else (0.72 if tkr == "MSFT" else 0.50)
                    llm_conv = 0.85 if tkr == "AAPL" else (0.30 if tkr == "MSFT" else 0.50)
                    thesis = (
                        f"{tkr} strong raised guidance"
                        if tkr == "AAPL"
                        else f"{tkr} margin compression risk"
                    )
                    ctx_payload = {
                        "signal": {
                            "ticker": tkr,
                            "strategy": "earnings_call",
                            "direction": "long",
                            "score": llm_conv,
                            "raw_signal_score": raw_score,
                            "llm_conviction": llm_conv,
                            "metadata": {
                                "raw_direction": "long",
                                "llm_analysis": {
                                    "direction": "long",
                                    "conviction": llm_conv,
                                    "rationale": thesis,
                                },
                                "headline": thesis,
                                "eps_surprise_pct": 12.0 if tkr == "AAPL" else -5.0,
                            },
                        }
                    }
                    conn.execute(
                        """INSERT INTO signals
                           (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction,
                            event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash)
                           VALUES (?, 'ep1', 'pol-3m', ?, 'earnings_call', ?, 'long', ?, ?, ?, '100.0', ?, 'eh')""",
                        (
                            sig_id,
                            f"ev-{sess}-{tkr}",
                            tkr,
                            f"{sess}T15:00:00Z",
                            f"{sess}T15:05:00Z",
                            sess,
                            f"{sess}T20:00:00Z",
                        ),
                    )
                    conn.execute(
                        """INSERT INTO signal_candidate_contexts
                           (signal_id, payload_json, payload_hash, captured_at)
                           VALUES (?, ?, 'ph', ?)""",
                        (sig_id, json.dumps(ctx_payload), f"{sess}T20:00:00Z"),
                    )
    return db_path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_four_arm_dry_run_blocks_sockets_readonly_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _build_synthetic_db(tmp_path / "generation.sqlite3", n_sessions=6)
    cache_dir = tmp_path / "cache"
    before_hash = _file_sha256(db_path)

    def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network socket attempted during dry_run ablation")

    monkeypatch.setattr(socket.socket, "connect", _forbid_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)

    rep1 = run_paired_ablation(
        db_path,
        horizon="3m",
        horizon_sessions=2,
        max_calls=6,
        cache_dir=cache_dir,
        seed=42,
        dry_run=True,
        n_resamples=200,
        now_utc="2026-06-01T00:00:00Z",
    )
    rep2 = run_paired_ablation(
        db_path,
        horizon="3m",
        horizon_sessions=2,
        max_calls=6,
        cache_dir=cache_dir,
        seed=42,
        dry_run=True,
        n_resamples=200,
        now_utc="2026-06-02T00:00:00Z",
    )

    # DB strictly unmutated byte-for-byte.
    assert _file_sha256(db_path) == before_hash
    assert rep1["network_attempts"] == 0
    assert rep1["arms"] == list(CANONICAL_ARMS)
    assert rep1["corpus"]["evaluated_sessions"] == 6
    assert rep1["arm_summaries"]["pull"]["total_pull_calls"] == 6 * 6
    assert rep1["arm_summaries"]["pull"]["total_pull_cache_hits"] == 0
    assert rep2["arm_summaries"]["pull"]["total_pull_cache_hits"] == 6 * 6
    assert rep1["contrasts"] == rep2["contrasts"]

    # Every Pull C session preserved identical bundle_sha256 across cache replay.
    for sess in rep1["sessions"]:
        assert (
            rep1["sessions"][sess]["arms"]["pull"]["pull_bundle_sha256"]
            == rep2["sessions"][sess]["arms"]["pull"]["pull_bundle_sha256"]
        )

    # Formatters emit strict JSON and readable Markdown.
    written = write_ablation_report(rep1, tmp_path / "out")
    parsed_json = json.loads(format_ablation_json(rep1))
    assert parsed_json["config_sha256"] == rep1["config_sha256"]
    md = format_ablation_markdown(rep1)
    assert "4-Arm Paired Ablation" in md and "B-A" in md and "C-D" in md
    assert written["json"].is_file() and written["markdown"].is_file()


def test_deterministic_derangement_and_insufficient_candidates_disclosure(tmp_path: Path) -> None:
    for n in (2, 3, 5, 10, 25):
        for seed in (0, 7, 99):
            perm = deterministic_derangement(n, seed=seed)
            assert sorted(perm) == list(range(n))
            assert all(perm[i] != i for i in range(n))
            assert perm == deterministic_derangement(n, seed=seed)

    with pytest.raises(ValueError):
        deterministic_derangement(1, seed=0)
    with pytest.raises(ValueError):
        deterministic_derangement(0, seed=0)

    # Single candidate & duplicate same-ticker candidates both return insufficient_candidates.
    single = [{"ticker": "AAPL", "direction": "long", "metadata": {"thesis": "t1"}}]
    out, status, donor_map = shuffle_session_candidates(single, seed=1)
    assert (out, status, donor_map) == ([], "insufficient_candidates", {})

    same_tkr = [
        {"ticker": "AAPL", "direction": "long", "strategy": "earnings_call", "metadata": {"thesis": "a"}},
        {"ticker": "AAPL", "direction": "long", "strategy": "supply_chain", "metadata": {"thesis": "b"}},
    ]
    out2, status2, donor_map2 = shuffle_session_candidates(same_tkr, seed=1)
    assert (out2, status2, donor_map2) == ([], "insufficient_candidates", {})

    # Multi-ticker derangement moves blobs (incl. trailing_return/evidence_mode/gate_reasons)
    # across strictly distinct tickers without mutating inputs, skipping empty-ticker rows.
    multi = [
        {"ticker": "AAPL", "direction": "long", "llm_conviction": 0.9, "metadata": {"thesis": "apple-thesis", "headline": "h-aapl", "trailing_return": 0.11, "evidence_mode": "aapl_mode", "gate_reasons": ["aapl_gate"]}},
        {"ticker": "MSFT", "direction": "long", "llm_conviction": 0.4, "metadata": {"thesis": "msft-thesis", "headline": "h-msft", "trailing_return": -0.05, "evidence_mode": "msft_mode", "gate_reasons": ["msft_gate"]}},
        {"ticker": "NVDA", "direction": "long", "llm_conviction": 0.7, "metadata": {"thesis": "nvda-thesis", "headline": "h-nvda", "trailing_return": 0.22, "evidence_mode": "nvda_mode", "gate_reasons": ["nvda_gate"]}},
        {"ticker": "   ", "direction": "long", "metadata": {"thesis": "blank-ticker"}},
    ]
    orig_snapshot = json.dumps(multi, sort_keys=True)
    shuf, st, dmap = shuffle_session_candidates(multi, seed=123)
    assert st == "ok"
    assert len(shuf) == 3
    assert json.dumps(multi, sort_keys=True) == orig_snapshot
    for row in shuf:
        tkr = row["ticker"]
        donor = dmap[tkr]
        assert donor != tkr
        assert row["metadata"]["placebo_donor_ticker"] == donor
        assert tkr.lower() not in row["metadata"]["thesis"]
        assert row["metadata"]["evidence_mode"] == f"{donor.lower()}_mode"
        assert row["metadata"]["gate_reasons"] == [f"{donor.lower()}_gate"]
        assert row["metadata"]["trailing_return"] != next(m["metadata"]["trailing_return"] for m in multi if m["ticker"] == tkr)

    # End-to-end DB run discloses the single-ticker session and excludes it from B-D / C-D.
    db_path = _build_synthetic_db(
        tmp_path / "gen_single.sqlite3", n_sessions=5, include_single_ticker_session=True
    )
    rep = run_paired_ablation(
        db_path, horizon="3m", horizon_sessions=2, seed=0, dry_run=True, n_resamples=100
    )
    assert rep["arm_summaries"]["placebo_shuffled"]["sessions_insufficient_candidates"] == 1
    assert rep["arm_summaries"]["placebo_shuffled"]["sessions_ok"] == 4
    assert len(rep["disclosures"]) == 1
    assert rep["disclosures"][0]["status"] == "insufficient_candidates"
    assert rep["contrasts"]["B-A"]["n"] == 5
    assert rep["contrasts"]["B-D"]["n"] == 4
    assert rep["contrasts"]["C-D"]["n"] == 4


def test_paired_contrasts_bh_fdr_math_and_trial_ledger_append(tmp_path: Path) -> None:
    db_path = _build_synthetic_db(tmp_path / "gen_stats.sqlite3", n_sessions=8)
    ledger = tmp_path / "trial_ledger.jsonl"

    # Inject deterministic selector per arm: pull picks AAPL (best), push picks NVDA (mid), placebo picks MSFT (worst).
    def _selector(
        arm: str, _sess: str, _prompt: str, signals: list[dict[str, Any]], _enrich: dict[str, Any]
    ) -> list[dict[str, Any]]:
        pick = {"pull": "AAPL", "push": "NVDA", "placebo_shuffled": "MSFT"}[arm]
        matching = [s for s in signals if s["ticker"] == pick]
        if not matching:
            return []
        return [
            {
                "ticker": pick,
                "direction": "long",
                "confidence": 0.85,
                "rationale": f"{arm} pick",
                "contributing_strategies": ["earnings_call"],
                "regime_alignment": "neutral",
            }
        ]

    rep = run_paired_ablation(
        db_path,
        horizon="30d",
        horizon_sessions=2,
        seed=5,
        dry_run=True,
        llm_fn=_selector,
        n_resamples=300,
        alpha=0.05,
        ledger_path=ledger,
        git_commit="abc1234",
        now_utc="2026-06-01T00:00:00Z",
    )

    # Independently check paired contrast t-tests and BH-FDR q-values.
    ordered_sessions = sorted(rep["sessions"])
    raw_p: list[float] = []
    labels: list[str] = []
    for label, lhs, rhs in (
        ("B-A", "push", "rule"),
        ("C-B", "pull", "push"),
        ("B-D", "push", "placebo_shuffled"),
        ("C-D", "pull", "placebo_shuffled"),
    ):
        diffs = [
            rep["sessions"][s]["arms"][lhs]["portfolio_return"]
            - rep["sessions"][s]["arms"][rhs]["portfolio_return"]
            for s in ordered_sessions
        ]
        expected = ttest_1samp(diffs)
        got = rep["contrasts"][label]
        assert got["n"] == 8
        assert got["mean"] == pytest.approx(expected.mean)
        assert got["t_stat"] == pytest.approx(expected.t_stat)
        assert got["p_value"] == pytest.approx(expected.p_value)
        assert got["noise_floor"] is not None and got["noise_floor"] > 0.0
        if expected.p_value is not None:
            labels.append(label)
            raw_p.append(expected.p_value)

    bh = benjamini_hochberg(raw_p, alpha=0.05)
    for pos, label in enumerate(labels):
        assert rep["contrasts"][label]["q_value"] == pytest.approx(bh.q_values[pos])
        assert rep["contrasts"][label]["bh_rejected"] == bh.rejected[pos]
    assert rep["contrasts"]["C-D"]["mean"] > 0.0
    assert rep["contrasts"]["C-D"]["meets_hurdle"] is True

    # Verify strict trial_ledger.jsonl round-trip.
    assert len(rep["ledger_entries"]) == 4
    summary = read_trial_ledger(ledger, alpha=0.05)
    assert summary.total_records == 4
    assert summary.total_trials == 4
    assert all(e.record.experiment_kind == "paired_ablation" for e in summary.entries)
    assert all(e.record.git_commit == "abc1234" for e in summary.entries)


def test_unadjusted_split_handling_and_arm_alias_parsing(tmp_path: Path) -> None:
    assert parse_arms_arg("rule,push,pull,placebo") == CANONICAL_ARMS
    assert parse_arms_arg(["pull", "rule"]) == ("rule", "pull")
    with pytest.raises(ValueError, match="unknown ablation arm"):
        parse_arms_arg("rule,bogus")

    # Unverified split across (entry, exit] skips fail-closed.
    db_unv = _build_synthetic_db(tmp_path / "unv.sqlite3", n_sessions=2, split_mode="unverified")
    rep_unv = run_paired_ablation(
        db_unv, horizon="3m", horizon_sessions=2, arms="rule", dry_run=True, n_resamples=50
    )
    assert rep_unv["corpus"]["unadjusted_split_skips"] >= 1

    # Verified 2-for-1 split on adjusted=0 marks produces positive/clean return instead of -50%.
    db_ver = _build_synthetic_db(tmp_path / "ver.sqlite3", n_sessions=2, split_mode="verified")
    rep_ver = run_paired_ablation(
        db_ver,
        horizon="3m",
        horizon_sessions=2,
        arms="push",
        dry_run=True,
        n_resamples=50,
        llm_fn=lambda *_a: [
            {
                "ticker": "AAPL",
                "direction": "long",
                "confidence": 0.9,
                "rationale": "pick",
                "contributing_strategies": ["earnings_call"],
                "regime_alignment": "neutral",
            }
        ],
    )
    first_sess = sorted(rep_ver["sessions"])[0]
    ret = rep_ver["sessions"][first_sess]["arms"]["push"]["portfolio_return"]
    assert ret > -0.05  # without 2.0 split ratio adjustment it would be ~ -0.49


def test_t1_reasoning_and_evidence_claim_in_committee_prompt() -> None:
    cm_sig = {
        "ticker": "USO",
        "direction": "short",
        "strategy": "commodity_macro",
        "raw_signal_score": 0.55,
        "metadata": {
            "llm_analysis": {
                "direction": "short",
                "score": 0.78,
                "reasoning": "Speculative net longs sit at 95th percentile with rising inventories.",
                "evidence_claim": "CFTC managed money net long rose 14% WoW.",
            }
        },
    }
    claim_only = {
        "ticker": "CORN",
        "direction": "long",
        "strategy": "weather_ag",
        "raw_signal_score": 0.62,
        "metadata": {
            "llm_analysis": {
                "direction": "long",
                "score": 0.74,
                "evidence_claim": "USDA crop progress shows 12pt drop in good/excellent corn.",
            }
        },
    }
    clean_cm = PortfolioCommittee._clean_signal_for_prompt(cm_sig)
    clean_claim = PortfolioCommittee._clean_signal_for_prompt(claim_only)
    assert "95th percentile" in clean_cm["thesis"]
    assert "12pt drop" in clean_claim["thesis"]

    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)
    prompt = committee._build_prompt([cm_sig, claim_only], {"overall_regime": "normal"}, {}, [])
    assert "95th percentile" in prompt
    assert "12pt drop" in prompt


def test_push_b_prompt_bytes_and_receipt_hash_identical_when_optional_blocks_empty() -> None:
    signals = [
        {
            "ticker": "NVDA",
            "direction": "long",
            "strategy": "earnings_call",
            "score": 0.90,
            "raw_signal_score": 0.65,
            "llm_conviction": 0.90,
            "metadata": {
                "llm_analysis": {
                    "direction": "long",
                    "conviction": 0.90,
                    "rationale": "Quarterly earnings exceed forecast with raised guidance",
                    "evidence_claim": "Quarterly earnings exceed forecast with raised guidance",
                },
                "eps_surprise_pct": 14.2,
            },
        }
    ]
    regime = {"overall_regime": "benign", "vix_level": 14.5}
    strat_conf = {"earnings_call": 0.8}
    committee = PortfolioCommittee(DEFAULT_GENERATION_CONFIG, enabled=False)

    def _hash(prompt: str) -> str:
        return request_receipt(
            model="gemini-4-neon",
            role="committee",
            effort="high",
            max_tokens=4096,
            temperature=0.0,
            system="sys",
            prompt=prompt,
        )["prompt_sha256"]

    baseline = committee._build_prompt(
        signals, regime, strat_conf, [], enrichment={"profiles": {"NVDA": {"sector": "Tech"}}}, horizon="3m"
    )
    baseline_sha = _hash(baseline)

    empty_variants = [
        {"profiles": {"NVDA": {"sector": "Tech"}}, "prediction_markets": None, "pull_evidence": None},
        {"profiles": {"NVDA": {"sector": "Tech"}}, "prediction_markets": {}, "pull_evidence": {}},
        {"profiles": {"NVDA": {"sector": "Tech"}}, "prediction_markets": [], "pull_evidence": []},
        {
            "profiles": {"NVDA": {"sector": "Tech"}},
            "prediction_markets": {"by_ticker": {}, "macro": []},
            "pull_evidence": "   ",
        },
        {
            "profiles": {"NVDA": {"sector": "Tech"}},
            "prediction_markets": {
                "by_ticker": {"NVDA": []},
                "macro": [],
                "meta": {"rejected_count": 0, "venues": []},
            },
            "pull_evidence": {"as_of_session": "2026-06-15", "items": []},
        },
    ]
    for enrich in empty_variants:
        candidate = committee._build_prompt(
            signals, regime, strat_conf, [], enrichment=enrich, horizon="3m"
        )
        assert candidate == baseline
        assert _hash(candidate) == baseline_sha
        assert "Prediction markets:" not in candidate
        assert "Pull-search evidence:" not in candidate

    # Non-empty S5 shared schema + flat list schema + pull_evidence render cleanly.
    pm_item = {
        "venue": "kalshi",
        "market_id": "KXNVDA-26Q2",
        "title": "NVDA beats Q2 revenue?",
        "topic": "earnings",
        "yes_mid": 0.68,
        "yes_bid": 0.66,
        "yes_ask": 0.70,
        "spread": 0.04,
        "observed_at": "2026-06-15T19:45:00Z",
        "internal_debug_leak": "must_be_stripped",
    }
    macro_item = {
        "venue": "polymarket",
        "market_id": "FED-CUT-SEP",
        "title": "Fed cuts in September?",
        "topic": "macro_rates",
        "yes_mid": 0.42,
        "yes_bid": 0.41,
        "yes_ask": 0.43,
        "spread": 0.02,
        "observed_at": "2026-06-15T19:45:00Z",
    }
    enriched_prompt = committee._build_prompt(
        signals,
        regime,
        strat_conf,
        [],
        enrichment={
            "prediction_markets": {"by_ticker": {"NVDA": [pm_item]}, "macro": [macro_item]},
            "pull_evidence": {"by_ticker": {"NVDA": {"items": [{"form": "8-K"}]}}},
        },
        horizon="3m",
    )
    assert "\nPrediction markets:\n" in enriched_prompt
    assert "KXNVDA-26Q2" in enriched_prompt
    assert "MACRO:" in enriched_prompt and "FED-CUT-SEP" in enriched_prompt
    assert "must_be_stripped" not in enriched_prompt
    assert "\nPull-search evidence:\n" in enriched_prompt
    assert '"form": "8-K"' in enriched_prompt
    assert _hash(enriched_prompt) != baseline_sha

    flat_prompt = committee._build_prompt(
        signals,
        regime,
        strat_conf,
        [],
        enrichment={"prediction_markets": {"NVDA": [pm_item]}},
        horizon="3m",
    )
    assert "\nPrediction markets:\n  NVDA: " in flat_prompt
    assert "KXNVDA-26Q2" in flat_prompt


def test_rule_arm_scores_flipped_raw_direction_accurately(tmp_path: Path) -> None:
    """When LLM flips raw_direction='long' to direction='short' on a +20% move, rule gets +0.20."""
    db_path = tmp_path / "flip.sqlite3"
    with GenerationDB(db_path) as db:
        with db.connect() as conn:
            conn.execute(
                """INSERT INTO metric_epochs
                   (epoch_id, generation_id, schema_version, status, start_session, payload_json)
                   VALUES ('ep1', 'gen-flip', 3, 'active', '2026-04-01', '{}')"""
            )
            for sess, px in (("2026-04-01", "100.0"), ("2026-04-02", "120.0")):
                conn.execute(
                    """INSERT INTO marks
                       (mark_id, ticker, session, open, high, low, close, source, observed_at, adjusted)
                       VALUES (?, 'AAPL', ?, ?, ?, ?, ?, 'test', ?, 1)""",
                    (f"m-{sess}", sess, px, px, px, px, f"{sess}T20:00:00Z"),
                )
            ctx = {
                "signal": {
                    "ticker": "AAPL",
                    "strategy": "earnings_call",
                    "direction": "short",
                    "score": 0.85,
                    "raw_signal_score": 0.80,
                    "llm_conviction": 0.85,
                    "metadata": {
                        "raw_direction": "long",
                        "llm_analysis": {"direction": "short", "conviction": 0.85, "rationale": "fade"},
                    },
                }
            }
            conn.execute(
                """INSERT INTO signals
                   (signal_id, epoch_id, policy_id, event_key, strategy, ticker, direction,
                    event_at, observed_at, reference_session, reference_close, decision_at, evidence_hash)
                   VALUES ('s1', 'ep1', 'pol', 'ev1', 'earnings_call', 'AAPL', 'short',
                           '2026-04-01T15:00:00Z', '2026-04-01T15:05:00Z', '2026-04-01', '100.0', '2026-04-01T20:00:00Z', 'eh')"""
            )
            conn.execute(
                """INSERT INTO signal_candidate_contexts
                   (signal_id, payload_json, payload_hash, captured_at)
                   VALUES ('s1', ?, 'ph', '2026-04-01T20:00:00Z')""",
                (json.dumps(ctx),),
            )

    rep = run_paired_ablation(
        db_path, horizon="30d", horizon_sessions=1, arms="rule,push", dry_run=True, n_resamples=50
    )
    arms_out = rep["sessions"]["2026-04-01"]["arms"]
    assert arms_out["rule"]["portfolio_return"] == pytest.approx(0.20)
    assert arms_out["push"]["portfolio_return"] == pytest.approx(-0.20)
    assert rep["contrasts"]["B-A"]["mean"] == pytest.approx(-0.40)
