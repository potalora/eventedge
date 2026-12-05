from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import date as calendar_date, datetime, timedelta, timezone
import logging
import math
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Mapping

from tradingagents.strategies.data_sources.award_identity import (
    CROSSWALK_SHA256,
    DEFAULT_CROSSWALK_PATH,
    canonical_crosswalk_sha256 as _canonical_crosswalk_sha256,
    load_verified_crosswalk,
    native_uei,
    resolve_award_issuer,
)
from tradingagents.strategies.data_sources.fetch_errors import source_number
from tradingagents.strategies.data_sources.sec_issuer_crosswalk import (
    canonical_legal_name as _canonical_legal_name,
)

from .base import Candidate
from .admission import CandidatePopulation, admit_candidates

logger = logging.getLogger(__name__)

SCORING_MODE_LEGACY = "absolute_legacy"
SCORING_MODE_CAP_NORMALIZED = "cap_normalized"
VALID_SCORING_MODES = frozenset({SCORING_MODE_LEGACY, SCORING_MODE_CAP_NORMALIZED})
LEGACY_MIN_AWARD_AMOUNT = 10_000_000.0
CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT = 1_000_000.0
DEFAULT_MIN_AWARD_TO_MCAP = 0.005
DEFAULT_FULL_SCORE_RATIO = 0.05
_LEGACY_ADMISSION_POLICY = "verified_issuer_first_score_desc_ticker_source_identity_v1"
_STRATIFIED_ADMISSION_POLICY = (
    "verified_issuer_first_cap_tier_stratified_score_desc_ticker_source_identity_v1"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MARKET_CAP_DATE_KEYS = ("as_of_date", "as_of", "observed_at")
_METADATA_DATE_KEYS = ("as_of_date", "as_of")


def _positive_finite_float(value: Any) -> float | None:
    if not source_number(value, minimum=0):
        return None
    numeric = float(value)
    return numeric if numeric > 0.0 else None


def _validate_threshold(name: str, value: Any, *, strictly_positive: bool = False) -> float:
    if not source_number(value, minimum=0) or (strictly_positive and float(value) <= 0.0):
        raise ValueError(f"{name} must be finite and {'> 0' if strictly_positive else '>= 0'}")
    return float(value)


def _validate_max_per_cap_tier(value: Any) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("max_per_cap_tier must be a nonnegative integer or None")
    return value


def classify_cap_tier(market_cap: Any) -> str:
    """Classify positive finite USD market cap into deterministic cap tiers."""
    mc = _positive_finite_float(market_cap)
    if mc is None:
        return "unknown"
    for ceiling, label in (
        (300_000_000.0, "micro"),
        (2_000_000_000.0, "small"),
        (10_000_000_000.0, "mid"),
        (200_000_000_000.0, "large"),
    ):
        if mc < ceiling:
            return label
    return "mega"


def _resolve_crosswalk(crosswalk_path: Path | str | None, crosswalk_sha256: str | None) -> dict[str, Any]:
    if crosswalk_path is None and crosswalk_sha256 is None:
        return load_govt_contracts_crosswalk()
    if not isinstance(crosswalk_path, (str, Path)) or not str(crosswalk_path).strip():
        raise ValueError("crosswalk_path and crosswalk_sha256 must both be provided for an external crosswalk")
    digest = crosswalk_sha256.strip().lower() if isinstance(crosswalk_sha256, str) else ""
    if not _SHA256_RE.fullmatch(digest):
        raise ValueError("crosswalk_sha256 must be a valid 64-character hex SHA-256 digest when overriding crosswalk")
    return load_govt_contracts_crosswalk(crosswalk_path, expected_sha256=digest)


def _parse_causal_date(value: Any) -> calendar_date | None:
    if type(value) is calendar_date:
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc).date()
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if _ISO_DATE_RE.fullmatch(text):
            return calendar_date.fromisoformat(text)
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).date() if dt.tzinfo is not None and dt.utcoffset() is not None else None


def _mapping_is_causal(mapping: Mapping[str, Any], candidate_date: str, keys: tuple[str, ...]) -> bool:
    present = [key for key in keys if key in mapping]
    if not present:
        return True
    if not isinstance(candidate_date, str) or not _ISO_DATE_RE.fullmatch(candidate_date.strip()):
        return False
    try:
        session_day = calendar_date.fromisoformat(candidate_date.strip())
    except ValueError:
        return False
    return all((obs := _parse_causal_date(mapping[key])) is not None and obs <= session_day for key in present)


def _lookup_market_cap(
    ticker: str,
    market_caps: Mapping[str, Any] | None,
    *,
    candidate_date: str,
    fallback_metadata: Mapping[str, Any] | None = None,
    candidate_metadata: Mapping[str, Any] | None = None,
) -> float | None:
    def _from_mapping(mapping: Mapping[str, Any], date_keys: tuple[str, ...]) -> tuple[bool, float | None]:
        for field in ("pre_session_market_cap", "market_cap"):
            if field in mapping:
                if not _mapping_is_causal(mapping, candidate_date, date_keys):
                    return True, None
                return True, _positive_finite_float(mapping[field])
        return False, None

    if ticker and market_caps is not None:
        key = ticker if ticker in market_caps else (ticker.upper() if ticker.upper() in market_caps else None)
        if key is not None:
            entry = market_caps[key]
            if isinstance(entry, Mapping):
                return _from_mapping(entry, _MARKET_CAP_DATE_KEYS)[1]
            return _positive_finite_float(entry)

    nested = fallback_metadata.get("metadata") if isinstance(fallback_metadata, Mapping) else None
    for source, date_keys in (
        (fallback_metadata, _METADATA_DATE_KEYS),
        (nested, _MARKET_CAP_DATE_KEYS),
        (candidate_metadata, _METADATA_DATE_KEYS),
    ):
        if isinstance(source, Mapping):
            found, val = _from_mapping(source, date_keys)
            if found:
                return val
    return None


def _is_verified_issuer(candidate: Candidate) -> bool:
    attribution = candidate.metadata.get("issuer_attribution")
    if isinstance(attribution, Mapping):
        return bool(attribution.get("verified"))
    prev_reason = candidate.metadata.get("non_actionable_reason")
    return bool(candidate.ticker) and (
        not candidate.journal_only or prev_reason == "missing_market_cap"
    )


def _cap_norm_rank_key(candidate: Candidate) -> tuple:
    raw_amount = candidate.metadata.get("contract_amount")
    amount = float(raw_amount) if source_number(raw_amount, minimum=0) else 0.0
    return (
        candidate.journal_only,
        not _is_verified_issuer(candidate),
        -float(candidate.score),
        -amount,
        candidate.ticker,
    )


def _normalize_cap_candidate(
    candidate: Candidate,
    market_caps: Mapping[str, Any] | None,
    *,
    min_award_amount: float,
    min_award_to_mcap: float,
    full_score_ratio: float,
    fallback_metadata: Mapping[str, Any] | None = None,
) -> Candidate | None:
    meta = deepcopy(candidate.metadata)
    raw_amount = meta["contract_amount"] if "contract_amount" in meta else meta.get("amount")
    if not source_number(raw_amount, minimum=min_award_amount):
        return None
    amount = float(raw_amount)
    prev_reason = meta.get("non_actionable_reason")
    meta["scoring_mode"] = SCORING_MODE_CAP_NORMALIZED

    def _fail_closed(status: str, *, reason: str | None = None) -> Candidate:
        meta.update(cap_norm_status=status, market_cap=None, award_to_mcap=None, cap_tier="unknown")
        if reason is not None and (not prev_reason or prev_reason == reason):
            meta["non_actionable_reason"] = reason
        return replace(candidate, score=0.0, raw_signal_score=0.0, journal_only=True, metadata=meta)

    if not _is_verified_issuer(candidate):
        return _fail_closed("unverified_issuer")

    market_cap = _lookup_market_cap(
        candidate.ticker,
        market_caps,
        candidate_date=candidate.date,
        fallback_metadata=fallback_metadata,
        candidate_metadata=meta,
    )
    ratio = (amount / market_cap) if market_cap is not None else None
    if market_cap is None or ratio is None or not math.isfinite(ratio):
        return _fail_closed("missing_market_cap", reason="missing_market_cap")
    if ratio < min_award_to_mcap:
        return None

    score = min(1.0, ratio / full_score_ratio)
    keep_journal_only = candidate.journal_only and prev_reason != "missing_market_cap"
    if prev_reason == "missing_market_cap":
        meta.pop("non_actionable_reason", None)
    meta.update(
        cap_norm_status="scored",
        award_to_mcap=ratio,
        market_cap=market_cap,
        cap_tier=classify_cap_tier(market_cap),
    )
    return replace(candidate, score=score, raw_signal_score=score, journal_only=keep_journal_only, metadata=meta)


def _admit_with_optional_tier_cap(
    strategy: str,
    candidates: list[Candidate],
    budget: int | dict[str, int] | None,
    *,
    rank_key: Callable[[Candidate], tuple],
    max_per_cap_tier: int | None = None,
) -> CandidatePopulation:
    if max_per_cap_tier is None:
        return admit_candidates(
            strategy, candidates, budget, rank_key=rank_key, policy=_LEGACY_ADMISSION_POLICY,
        )

    limits = budget.values() if isinstance(budget, dict) else (() if budget is None else (budget,))
    if any(type(limit) is not int or limit < 0 for limit in limits):
        raise ValueError("analysis admission budget must be a nonnegative integer")

    full = admit_candidates(
        strategy, candidates, budget=None, rank_key=rank_key, policy=_STRATIFIED_ADMISSION_POLICY,
    )
    valid_iter = iter(full)
    selected: list[Candidate] = []
    discovered: list[dict[str, Any]] = []
    admitted: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    direction_counts: dict[str, int] = {}
    tier_counts: dict[str, int] = {}

    for row in full.admission_manifest["discovered"]:
        if row["reason"] == "invalid_score":
            snapshot = dict(row, cap_tier="unknown", reason="invalid_score")
            discovered.append(snapshot)
            excluded.append(snapshot)
            continue
        candidate = next(valid_iter)
        candidate.metadata.pop("analysis_admitted", None)
        tier = str(candidate.metadata.get("cap_tier") or "unknown")
        limit = budget.get(candidate.direction, 0) if isinstance(budget, dict) else budget
        used = direction_counts.get(candidate.direction, 0) if isinstance(budget, dict) else len(selected)
        if limit is not None and used >= limit:
            reason = "analysis_budget"
        elif tier_counts.get(tier, 0) >= max_per_cap_tier:
            reason = "cap_tier_quota"
        else:
            reason = "admitted"
        snapshot = dict(row, cap_tier=tier, reason=reason)
        discovered.append(snapshot)
        if reason == "admitted":
            candidate.metadata["analysis_admitted"] = True
            selected.append(candidate)
            direction_counts[candidate.direction] = direction_counts.get(candidate.direction, 0) + 1
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
            admitted.append(snapshot)
        else:
            excluded.append(snapshot)

    manifest = {
        "version": 1,
        "strategy": strategy,
        "budget": budget,
        "max_per_cap_tier": max_per_cap_tier,
        "population": "screen_qualifying_hypotheses",
        "policy": _STRATIFIED_ADMISSION_POLICY,
        "discovered": discovered,
        "admitted": admitted,
        "excluded": excluded,
    }
    return CandidatePopulation(selected, manifest)


def apply_cap_normalization(
    candidates: Iterable[Candidate],
    market_caps: Mapping[str, Any] | None = None,
    *,
    min_award_amount: float = CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT,
    min_award_to_mcap: float = DEFAULT_MIN_AWARD_TO_MCAP,
    full_score_ratio: float = DEFAULT_FULL_SCORE_RATIO,
    budget: int | dict[str, int] | None = None,
    max_per_cap_tier: int | None = None,
) -> CandidatePopulation:
    """Pure helper applying pre-session market-cap normalization and admission.

    Does not mutate input ``Candidate`` instances and never fetches live data.
    Intended for both ``GovtContractsStrategy.screen()`` and post-screen
    pre-session enrichment hooks in ``daily_pipeline.py`` (pass
    ``analysis_budget=None`` to ``screen()`` before calling this post-screen).
    """
    if market_caps is not None and not isinstance(market_caps, Mapping):
        raise ValueError("market_caps must be a mapping or None")
    min_amt = _validate_threshold("min_award_amount", min_award_amount)
    min_ratio = _validate_threshold("min_award_to_mcap", min_award_to_mcap)
    full_ratio = _validate_threshold("full_score_ratio", full_score_ratio, strictly_positive=True)
    tier_cap = _validate_max_per_cap_tier(max_per_cap_tier)

    normalized = [
        updated
        for candidate in candidates
        if (
            updated := _normalize_cap_candidate(
                candidate,
                market_caps,
                min_award_amount=min_amt,
                min_award_to_mcap=min_ratio,
                full_score_ratio=full_ratio,
            )
        )
        is not None
    ]
    return _admit_with_optional_tier_cap(
        "govt_contracts", normalized, budget, rank_key=_cap_norm_rank_key, max_per_cap_tier=tier_cap,
    )


def load_govt_contracts_crosswalk(
    path: Path | str | None = None,
    *,
    expected_sha256: str | None = CROSSWALK_SHA256,
) -> dict[str, Any]:
    """Load and hash-verify the externalized government contractor crosswalk."""
    target = Path(path) if path is not None else DEFAULT_CROSSWALK_PATH
    return load_verified_crosswalk(target, expected_sha256=expected_sha256)


def resolve_govt_contract_issuer(
    contract: Mapping[str, Any],
    *,
    crosswalk: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve federal award issuer using hash-pinned UEI and exact legal-name crosswalk.

    1. Never trusts caller-supplied ticker or issuer_attribution fields.
    2. Native UEI matching (verified listed and verified private/no-listed-target)
       always takes precedence, including direct-vs-parent conflict detection.
    3. Exact canonical legal-name matching runs ONLY when a valid native 12-char
       recipient UEI is present, recipient lookup did not fail, and no UEI rule
       already resolved the recipient/parent. Substring matching is never used.
    """
    cw = crosswalk if crosswalk is not None else load_govt_contracts_crosswalk()
    legal_issuers = cw["verified_legal_name_issuers"]
    cw_version = str(cw.get("base_crosswalk_version") or cw["version"])
    cw_sha = str(cw.get("_crosswalk_sha256") or "")

    uei_resolution = resolve_award_issuer(
        contract,
        verified_uei_issuers=cw["verified_uei_issuers"],
        verified_uei_no_listed_target=cw["verified_uei_no_listed_target"],
        crosswalk_version=cw_version,
    )
    if uei_resolution.get("resolved"):
        return {
            **uei_resolution,
            "match_method": "native_uei",
            "crosswalk_sha256": cw_sha,
        }
    if uei_resolution.get("reason") == "conflicting_recipient_issuer":
        return uei_resolution

    recipient = native_uei(contract.get("recipient_uei"))
    identity_status = str(contract.get("recipient_identity_status") or "")

    # Exact legal-name matching requires a valid native recipient UEI and a
    # non-failed native lookup so name-only / tampered rows remain unverified.
    if recipient and identity_status != "lookup_failed":
        direct_name = _canonical_legal_name(
            contract.get("recipient_name") or contract.get("recipient")
        )
        parent_name = (
            _canonical_legal_name(contract.get("parent_recipient_name"))
            if identity_status == "native_award_verified"
            else ""
        )
        direct_legal = legal_issuers.get(direct_name) if direct_name else None
        parent_legal = legal_issuers.get(parent_name) if parent_name else None
        if direct_legal and parent_legal and direct_legal["cik"] != parent_legal["cik"]:
            return {
                "verified": False,
                "resolved": False,
                "status": "unresolved",
                "reason": "conflicting_recipient_issuer",
            }
        legal_match = direct_legal or parent_legal
        if legal_match is not None:
            return {
                **legal_match,
                "status": "verified_listed_target",
                "provenance": list(legal_match["provenance"]),
                "verified": True,
                "resolved": True,
                "matched_uei": "",
                "matched_legal_name": direct_name if direct_legal else parent_name,
                "match_method": "verified_legal_name_exact",
                "relationship": "recipient" if direct_legal else "parent",
                "crosswalk_version": str(cw["version"]),
                "crosswalk_sha256": cw_sha,
                "reviewed_on": legal_match["reviewed_on"],
                "temporal_scope": "prospective_current_ownership",
                "relationship_source": contract.get("recipient_identity_source", ""),
            }

    return {
        "verified": False,
        "resolved": False,
        "status": "unresolved",
        "reason": "unverified_recipient_issuer",
    }


class GovtContractsStrategy:
    """Buy small/mid-cap stocks winning large federal contracts.

    Academic basis: "Trading on Government Contracts" (2025, Economics Letters)
    shows positive cumulative returns following large contract announcements.
    TenderAlpha/FactSet find 5.4-7.1% annual alpha from the "Unexpected
    Government Receivables" signal. USAspending.gov publishes awards with a
    4-6 day lag, giving retail investors a window.

    Signal logic:
    1. Screen new awards by base obligation date, using cumulative obligations at acquisition.
    2. Verify native recipient/parent UEI (or exact SEC legal name for awards with
       native UEI) against hash-pinned crosswalk evidence in
       ``config/govt_contracts_uei_crosswalk.json``.
    3. Filter by contract materiality (amount >= $10M).
    4. Go long, hold 30-60 days for market to price in the revenue impact.
    """

    name = "govt_contracts"
    track = "paper_trade"
    data_sources = ["usaspending"]

    def get_default_params(self, horizon: str = "30d") -> dict[str, Any]:
        from tradingagents.strategies.config import HORIZON_PARAMS

        hp = HORIZON_PARAMS.get(horizon, HORIZON_PARAMS["30d"])
        return {
            "hold_days": hp["hold_days_default"],
            "stop_loss_pct": 0.08,
            "profit_target_pct": 0.15,
            "max_positions": 3,
        }

    def screen(self, data: dict, date: str, params: dict) -> list[Candidate]:
        """Screen for government contractor opportunities.

        Requires a source-native USASpending award; no momentum substitute.
        """
        scoring_mode = params.get("scoring_mode")
        if scoring_mode is None:
            scoring_mode = SCORING_MODE_LEGACY
        if scoring_mode not in VALID_SCORING_MODES:
            raise ValueError(f"Unsupported govt_contracts scoring_mode: {scoring_mode!r}")

        is_cap_norm = scoring_mode == SCORING_MODE_CAP_NORMALIZED
        default_min_amount = (
            CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT if is_cap_norm else LEGACY_MIN_AWARD_AMOUNT
        )
        raw_min_amount = params.get("min_award_amount")
        min_award_amount = (
            default_min_amount
            if raw_min_amount is None
            else _validate_threshold("min_award_amount", raw_min_amount)
        )
        raw_min_ratio = params.get("min_award_to_mcap")
        min_award_to_mcap = (
            DEFAULT_MIN_AWARD_TO_MCAP
            if raw_min_ratio is None
            else _validate_threshold("min_award_to_mcap", raw_min_ratio)
        )
        raw_full_ratio = params.get("full_score_ratio")
        full_score_ratio = (
            DEFAULT_FULL_SCORE_RATIO
            if raw_full_ratio is None
            else _validate_threshold("full_score_ratio", raw_full_ratio, strictly_positive=True)
        )
        max_per_cap_tier = _validate_max_per_cap_tier(params.get("max_per_cap_tier"))
        market_caps = (
            data.get("market_caps")
            if data.get("market_caps") is not None
            else params.get("market_caps")
        )
        if is_cap_norm and market_caps is not None and not isinstance(market_caps, Mapping):
            raise ValueError("market_caps must be a mapping or None")

        candidates = []

        # Try USASpending contract data first
        usaspending = data.get("usaspending", {})
        contracts = usaspending.get("data", {}).get("contracts", [])

        crosswalk = _resolve_crosswalk(
            params.get("crosswalk_path"),
            params.get("crosswalk_sha256"),
        )

        if contracts:
            for contract in contracts:
                recipient = (
                    contract.get("recipient_name", "")
                    or contract.get("recipient", "")
                    or ""
                ).lower()
                amount = contract.get("amount", 0) or 0
                award_id = contract.get("award_id", "")
                base_date = contract.get("base_obligation_date", "")
                # Only the adapter's declared new-award contract supports this
                # thesis. An old award modification is not a fresh contract win.
                try:
                    recent = (
                        calendar_date.fromisoformat(date)
                        - timedelta(days=params.get("award_days_back", 30))
                    ).isoformat()
                    observed = datetime.fromisoformat(contract.get("observed_at", ""))
                    valid = (
                        contract.get("award_scope") == "new_awards_only"
                        and contract.get("amount_basis") == "cumulative_award_obligations"
                        and bool(contract.get("award_key"))
                        and recent <= calendar_date.fromisoformat(base_date).isoformat() <= date
                        and observed.tzinfo is not None and observed.utcoffset() is not None
                        and not isinstance(amount, bool) and math.isfinite(amount)
                    )
                except (ValueError, TypeError):
                    valid = False
                if not valid:
                    continue

                attribution = resolve_govt_contract_issuer(contract, crosswalk=crosswalk)
                ticker = attribution.get("ticker", "")
                if not award_id or amount < min_award_amount:
                    continue

                score = min(amount / 1_000_000_000, 1.0)  # Observed cumulative obligations on the new award.
                candidate = Candidate(
                    ticker=ticker,
                    date=date,
                    direction="long",
                    score=score,
                    raw_signal_score=score,
                    journal_only=not attribution["verified"],
                    metadata={
                        "contractor": recipient,
                        "contract_amount": amount,
                        "source": "usaspending",
                        "award_id": award_id,
                        "award_key": contract["award_key"],
                        "base_obligation_date": base_date,
                        "amount_basis": contract["amount_basis"],
                        "award_scope": contract["award_scope"],
                        "observed_at": contract["observed_at"],
                        "recipient_uei": contract.get("recipient_uei", ""),
                        "recipient_id": contract.get("recipient_id", ""),
                        "parent_recipient_uei": contract.get("parent_recipient_uei", ""),
                        "parent_recipient_name": contract.get("parent_recipient_name", ""),
                        "recipient_identity_status": contract.get(
                            "recipient_identity_status", "missing_native_recipient"
                        ),
                        "recipient_identity_source": contract.get(
                            "recipient_identity_source", ""
                        ),
                        "issuer_attribution": attribution,
                        **(
                            {"non_actionable_reason": attribution["reason"]}
                            if not attribution["verified"]
                            else {}
                        ),
                        "thesis": "Newly originated award; amount is cumulative obligations observed at acquisition, not initial obligation or incremental modification.",
                    },
                )
                if is_cap_norm:
                    normalized = _normalize_cap_candidate(
                        candidate,
                        market_caps,
                        min_award_amount=min_award_amount,
                        min_award_to_mcap=min_award_to_mcap,
                        full_score_ratio=full_score_ratio,
                        fallback_metadata=contract,
                    )
                    if normalized is None:
                        continue
                    candidates.append(normalized)
                else:
                    candidates.append(candidate)

        budget = params.get("analysis_budget", params.get("max_positions", 3))
        if is_cap_norm:
            return _admit_with_optional_tier_cap(
                self.name, candidates, budget, rank_key=_cap_norm_rank_key, max_per_cap_tier=max_per_cap_tier,
            )

        # Unknown issuers stay in discovery and may use remaining journal slots,
        # but must not crowd verified issuers out of the bounded admission set.
        population = admit_candidates(
            self.name,
            candidates,
            budget,
            rank_key=lambda candidate: (candidate.journal_only, -float(candidate.score), candidate.ticker),
            policy=_LEGACY_ADMISSION_POLICY,
        )
        return population

    def check_exit(
        self,
        ticker: str,
        entry_price: float,
        current_price: float,
        holding_days: int,
        params: dict,
        data: dict,
        direction: str = "long",
    ) -> tuple[bool, str]:
        """Exit on hold period, profit target, or stop loss."""
        hold_days = params.get("hold_days", 30)
        stop_loss = params.get("stop_loss_pct", 0.08)
        profit_target = params.get("profit_target_pct", 0.15)

        if entry_price > 0:
            pnl_pct = (1 if direction == "long" else -1) * (current_price - entry_price) / entry_price
            if pnl_pct >= profit_target:
                return True, "profit_target"
            if pnl_pct <= -stop_loss:
                return True, "stop_loss"

        if holding_days >= hold_days:
            return True, "hold_period"

        return False, ""
