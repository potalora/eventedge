from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date as calendar_date, datetime, timedelta
import logging
import math
from pathlib import Path
import re
from typing import Any, Collection, Iterable, Mapping

from tradingagents.strategies.data_sources.award_identity import (
    CROSSWALK_SHA256,
    DEFAULT_CROSSWALK_PATH,
    load_verified_crosswalk,
    native_uei,
    resolve_award_issuer,
)
from tradingagents.strategies.data_sources.fetch_errors import source_number
from tradingagents.strategies.data_sources.sec_issuer_crosswalk import (
    canonical_legal_name as _canonical_legal_name,
)
from tradingagents.strategies._io import (
    classify_cap_tier as _common_classify_cap_tier,
    parse_utc_timestamp,
    require_finite_float,
)
from tradingagents.strategies.event_identity import canonical_event_key
from tradingagents.strategies.trading_calendar import exchange_date

from .base import Candidate
from .admission import CandidatePopulation, admit_candidates

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScopeExclusionSummary:
    """Count of valid non-listed USASpending awards excluded at screen scope."""

    verified_no_listed_target: int = 0
    unverified_recipient_issuer: int = 0
    lookup_failed: int = 0
    award_ids: tuple[str, ...] = ()
    conflicting_recipient_issuer: int = 0
    lookup_skipped: int = 0
    unknown_identity_status: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified_no_listed_target": self.verified_no_listed_target,
            "unverified_recipient_issuer": self.unverified_recipient_issuer,
            "lookup_failed": self.lookup_failed,
            "award_ids": list(self.award_ids),
            "conflicting_recipient_issuer": self.conflicting_recipient_issuer,
            "lookup_skipped": self.lookup_skipped,
            "unknown_identity_status": self.unknown_identity_status,
        }

SCORING_MODE_LEGACY = "absolute_legacy"
SCORING_MODE_CAP_NORMALIZED = "cap_normalized"
VALID_SCORING_MODES = frozenset({SCORING_MODE_LEGACY, SCORING_MODE_CAP_NORMALIZED})
LEGACY_MIN_AWARD_AMOUNT = 10_000_000.0
CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT = 1_000_000.0
DEFAULT_MIN_AWARD_TO_MCAP = 0.005
DEFAULT_FULL_SCORE_RATIO = 0.05
_LEGACY_ADMISSION_POLICY = "verified_issuer_first_score_desc_ticker_source_identity_v1"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MARKET_CAP_DATE_KEYS = ("as_of_date", "as_of", "observed_at")
_METADATA_DATE_KEYS = ("as_of_date", "as_of")
_METADATA_FALLBACK_DATE_KEYS = ("observed_at",)


def _positive_finite_float(value: Any) -> float | None:
    if not source_number(value, minimum=0):
        return None
    numeric = float(value)
    return numeric if numeric > 0.0 else None


def _validate_threshold(name: str, value: Any, *, strictly_positive: bool = False) -> float:
    numeric = require_finite_float(value, name)
    assert numeric is not None
    if numeric < 0.0 or (strictly_positive and numeric <= 0.0):
        raise ValueError(f"{name} must be finite and {'> 0' if strictly_positive else '>= 0'}")
    return numeric


def classify_cap_tier(market_cap: Any) -> str:
    """Classify positive finite USD market cap into deterministic cap tiers."""
    tier = _common_classify_cap_tier(market_cap)
    return "unknown" if tier == "etf_or_unknown" else tier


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
        return exchange_date(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if _ISO_DATE_RE.fullmatch(text):
            return calendar_date.fromisoformat(text)
        dt = parse_utc_timestamp(text)
    except ValueError:
        return None
    return exchange_date(dt)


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


def _serialize_causal_marker(value: Any) -> Any:
    return value.isoformat() if isinstance(value, (calendar_date, datetime)) else value


def _lookup_market_cap_entry(
    ticker: str,
    market_caps: Mapping[str, Any] | None,
    *,
    candidate_date: str,
    fallback_metadata: Mapping[str, Any] | None = None,
    candidate_metadata: Mapping[str, Any] | None = None,
) -> tuple[float | None, dict[str, Any]]:
    def _from_mapping(
        mapping: Mapping[str, Any],
        date_keys: tuple[str, ...],
        *,
        fallback_date_keys: tuple[str, ...] = (),
        date_fallback: Mapping[str, Any] | None = None,
        promote_observed_at: bool = False,
    ) -> tuple[bool, float | None, dict[str, Any]]:
        for field in ("pre_session_market_cap", "market_cap"):
            if mapping.get(field) is not None:
                all_keys = (*date_keys, *fallback_date_keys)
                date_source = (
                    mapping
                    if any(key in mapping for key in all_keys) or date_fallback is None
                    else date_fallback
                )
                effective_keys = (
                    date_keys
                    if any(key in date_source for key in date_keys)
                    else fallback_date_keys
                )
                if effective_keys and not _mapping_is_causal(date_source, candidate_date, effective_keys):
                    return True, None, {}
                val = _positive_finite_float(mapping[field])
                if val is None:
                    return True, None, {}
                dates = {
                    key: _serialize_causal_marker(date_source[key])
                    for key in _METADATA_DATE_KEYS
                    if key in date_source
                }
                if promote_observed_at and date_source is mapping and not dates and "observed_at" in date_source:
                    obs_day = _parse_causal_date(date_source["observed_at"])
                    if obs_day is not None:
                        dates["as_of_date"] = obs_day.isoformat()
                return True, val, dates
        return False, None, {}

    if ticker and market_caps is not None:
        key = ticker if ticker in market_caps else (ticker.upper() if ticker.upper() in market_caps else None)
        if key is not None:
            entry = market_caps[key]
            if isinstance(entry, Mapping):
                _, val, dates = _from_mapping(entry, _MARKET_CAP_DATE_KEYS, promote_observed_at=True)
                return val, dates
            return _positive_finite_float(entry), {}

    nested = fallback_metadata.get("metadata") if isinstance(fallback_metadata, Mapping) else None
    for source in (fallback_metadata, nested, candidate_metadata):
        if isinstance(source, Mapping):
            found, val, dates = _from_mapping(
                source,
                _METADATA_DATE_KEYS,
                fallback_date_keys=_METADATA_FALLBACK_DATE_KEYS,
                date_fallback=fallback_metadata if source is nested else None,
                promote_observed_at=(source is nested),
            )
            if found:
                return val, dates
    return None, {}


def _lookup_market_cap(
    ticker: str,
    market_caps: Mapping[str, Any] | None,
    *,
    candidate_date: str,
    fallback_metadata: Mapping[str, Any] | None = None,
    candidate_metadata: Mapping[str, Any] | None = None,
) -> float | None:
    return _lookup_market_cap_entry(
        ticker,
        market_caps,
        candidate_date=candidate_date,
        fallback_metadata=fallback_metadata,
        candidate_metadata=candidate_metadata,
    )[0]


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

    market_cap, validated_dates = _lookup_market_cap_entry(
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
    for date_key in _METADATA_DATE_KEYS:
        if date_key in validated_dates:
            meta[date_key] = validated_dates[date_key]
        elif validated_dates or (
            date_key in meta and not _mapping_is_causal(meta, candidate.date, (date_key,))
        ):
            meta.pop(date_key, None)
    meta.update(
        cap_norm_status="scored",
        award_to_mcap=ratio,
        market_cap=market_cap,
        cap_tier=classify_cap_tier(market_cap),
    )
    return replace(candidate, score=score, raw_signal_score=score, journal_only=keep_journal_only, metadata=meta)


def apply_cap_normalization(
    candidates: Iterable[Candidate],
    market_caps: Mapping[str, Any] | None = None,
    *,
    min_award_amount: float = CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT,
    min_award_to_mcap: float = DEFAULT_MIN_AWARD_TO_MCAP,
    full_score_ratio: float = DEFAULT_FULL_SCORE_RATIO,
    budget: int | dict[str, int] | None = None,
    prior_event_keys: Collection[str] | None = None,
    blocked_tickers: Collection[str] | None = None,
    excluded_tickers: Mapping[str, str] | None = None,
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
    population = admit_candidates(
        "govt_contracts",
        normalized,
        budget,
        rank_key=_cap_norm_rank_key,
        policy=_LEGACY_ADMISSION_POLICY,
        prior_event_keys=prior_event_keys,
        blocked_tickers=blocked_tickers,
        excluded_tickers=excluded_tickers,
    )
    if isinstance(candidates, CandidatePopulation) and "scope_exclusions" in candidates.admission_manifest:
        population.admission_manifest["scope_exclusions"] = deepcopy(
            candidates.admission_manifest["scope_exclusions"]
        )
    return population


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
       recipient UEI is present, recipient lookup did not fail or get skipped, and
       no UEI rule already resolved the recipient/parent. Substring matching is never used.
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
    # non-failed, non-skipped native lookup so name-only, tampered, or
    # budget-skipped rows cannot bypass parent-conflict checking.
    if recipient and identity_status not in {"lookup_failed", "lookup_skipped"}:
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


def _resolve_min_award_amount(params: Mapping[str, Any]) -> tuple[str, bool, float]:
    mode = SCORING_MODE_LEGACY if params.get("scoring_mode") is None else params["scoring_mode"]
    if mode not in VALID_SCORING_MODES:
        raise ValueError(f"Unsupported govt_contracts scoring_mode: {mode!r}")
    is_cap = mode == SCORING_MODE_CAP_NORMALIZED
    raw_min = params.get("min_award_amount")
    default_min = CAP_NORM_DEFAULT_MIN_AWARD_AMOUNT if is_cap else LEGACY_MIN_AWARD_AMOUNT
    return mode, is_cap, default_min if raw_min is None else _validate_threshold("min_award_amount", raw_min)


def _contract_qualifies(
    contract: Mapping[str, Any], date_str: str, *, award_days_back: int, min_award_amount: float
) -> bool:
    amount = contract.get("amount", 0) or 0
    if not contract.get("award_id"):
        return False
    try:
        recent = (calendar_date.fromisoformat(date_str) - timedelta(days=award_days_back)).isoformat()
        raw_obs = contract.get("observed_at")
        parse_utc_timestamp(raw_obs, field_name="observed_at")
        return (
            isinstance(raw_obs, str) and contract.get("award_scope") == "new_awards_only"
            and contract.get("amount_basis") == "cumulative_award_obligations"
            and bool(contract.get("award_key"))
            and recent <= calendar_date.fromisoformat(contract.get("base_obligation_date", "")).isoformat() <= date_str
            and not isinstance(amount, bool) and math.isfinite(amount) and float(amount) >= min_award_amount
        )
    except (ValueError, TypeError):
        return False


def extract_govt_contract_tickers(
    contracts: Iterable[Mapping[str, Any]], date: str, params: Mapping[str, Any]
) -> list[str]:
    """Pure helper returning verified listed tickers needing market-cap prefetch (0 I/O)."""
    _, _, min_amt = _resolve_min_award_amount(params)
    days_back = int(params.get("award_days_back", 30))
    crosswalk = _resolve_crosswalk(params.get("crosswalk_path"), params.get("crosswalk_sha256"))
    prior = {str(k) for k in (params.get("prior_event_keys") or ()) if k}
    blocked = {str(t).strip().upper() for t in (params.get("blocked_tickers") or ()) if str(t).strip()}
    session_day = calendar_date.fromisoformat(date)
    tickers: set[str] = set()
    for c in contracts:
        if not isinstance(c, Mapping) or not _contract_qualifies(c, date, award_days_back=days_back, min_award_amount=min_amt):
            continue
        attr = resolve_govt_contract_issuer(c, crosswalk=crosswalk)
        tk = str(attr.get("ticker") or "").strip().upper()
        if not attr.get("verified") or not tk or tk in blocked:
            continue
        if prior and canonical_event_key(
            "govt_contracts",
            tk,
            {"source": "usaspending", "award_key": c["award_key"], "award_id": c.get("award_id", "")},
            session_day,
        ) in prior:
            continue
        tickers.add(tk)
    return sorted(tickers)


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
        _, is_cap_norm, min_award_amount = _resolve_min_award_amount(params)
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
        market_caps = (
            data.get("market_caps")
            if data.get("market_caps") is not None
            else params.get("market_caps")
        )
        if is_cap_norm and market_caps is not None and not isinstance(market_caps, Mapping):
            raise ValueError("market_caps must be a mapping or None")

        candidates: list[Candidate] = []
        days_back = int(params.get("award_days_back", 30))
        usaspending = data.get("usaspending", {})
        contracts = usaspending.get("data", {}).get("contracts", [])
        crosswalk = _resolve_crosswalk(
            params.get("crosswalk_path"),
            params.get("crosswalk_sha256"),
        )
        no_listed_count = 0
        unverified_count = 0
        lookup_failed_count = 0
        conflicting_issuer_count = 0
        lookup_skipped_count = 0
        unknown_identity_count = 0
        unreviewed_award_ids: set[str] = set()

        for contract in contracts or ():
            if not _contract_qualifies(
                contract, date, award_days_back=days_back, min_award_amount=min_award_amount
            ):
                continue
            recipient = (
                contract.get("recipient_name", "")
                or contract.get("recipient", "")
                or ""
            ).lower()
            amount = contract.get("amount", 0) or 0
            award_id = str(contract.get("award_id", ""))
            base_date = contract.get("base_obligation_date", "")
            identity_status = str(
                contract.get("recipient_identity_status", "missing_native_recipient")
            )
            attribution = resolve_govt_contract_issuer(contract, crosswalk=crosswalk)
            if not attribution["verified"]:
                reason = str(attribution.get("reason") or "")
                clean_id = identity_status in {"native_award_verified", "search_recipient", "missing_native_recipient"}
                # Systemic integrity/truncation/unknown-status faults are recorded in
                # scope_exclusions before admit_candidates(budget=3) so budget eviction
                # can never hide them, and also stay emitted as journal_only candidates.
                is_systemic_fault = reason == "conflicting_recipient_issuer" or (
                    not clean_id and identity_status != "lookup_failed"
                )
                if not is_systemic_fault:
                    if identity_status == "lookup_failed":
                        lookup_failed_count += 1
                    elif reason == "verified_no_listed_target":
                        no_listed_count += 1
                    else:
                        unverified_count += 1
                        if award_id.strip():
                            unreviewed_award_ids.add(award_id.strip())
                    continue
                if reason == "conflicting_recipient_issuer":
                    conflicting_issuer_count += 1
                elif identity_status == "lookup_skipped":
                    lookup_skipped_count += 1
                    attribution = {**attribution, "reason": identity_status}
                else:
                    unknown_identity_count += 1
                    attribution = {**attribution, "reason": identity_status or "invalid_recipient_identity_status"}

            ticker = attribution.get("ticker", "")
            score = min(amount / 1_000_000_000, 1.0)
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
                    "recipient_identity_status": identity_status,
                    "recipient_identity_source": contract.get("recipient_identity_source", ""),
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
        prior_event_keys = params.get("prior_event_keys")
        blocked_tickers = params.get("blocked_tickers")
        excluded_tickers = params.get("excluded_tickers")
        scope_summary = ScopeExclusionSummary(
            verified_no_listed_target=no_listed_count,
            unverified_recipient_issuer=unverified_count,
            lookup_failed=lookup_failed_count,
            award_ids=tuple(sorted(unreviewed_award_ids)),
            conflicting_recipient_issuer=conflicting_issuer_count,
            lookup_skipped=lookup_skipped_count,
            unknown_identity_status=unknown_identity_count,
        )
        rank_fn = (
            _cap_norm_rank_key
            if is_cap_norm
            else (lambda candidate: (candidate.journal_only, -float(candidate.score), candidate.ticker))
        )
        population = admit_candidates(
            self.name,
            candidates,
            budget,
            rank_key=rank_fn,
            policy=_LEGACY_ADMISSION_POLICY,
            prior_event_keys=prior_event_keys,
            blocked_tickers=blocked_tickers,
            excluded_tickers=excluded_tickers,
        )
        population.admission_manifest["scope_exclusions"] = scope_summary.to_dict()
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
