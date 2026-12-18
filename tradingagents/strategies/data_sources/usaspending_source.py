from __future__ import annotations

import logging
import json
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from .award_identity import CROSSWALK_VERSION, native_uei, resolve_award_issuer

from .fetch_errors import SourceFetchError, source_fetch_error, source_text, source_date, source_number

from .evidence import current_session_date, CoverageRecords, collection_envelope
from . import request_policy as _request_policy
from .request_policy import (
    provider_request, provider_budget, provider_subbudget, current_provider_deadline,
    read_bounded_response,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://api.usaspending.gov/api/v2/"
DEFAULT_MIN_AMOUNT = 50_000_000
DEFAULT_MAX_PAGES = 200
MAX_PAGES_LIMIT = 1000
DEFAULT_MAX_DETAIL_LOOKUPS = 100
DEFAULT_MIN_BUDGET_SECONDS = 120.0
_FALLBACK_SECONDS_PER_REQUEST = 0.5


class _RecipientIdentityMismatchError(ValueError):
    """Raised when award-detail recipient identity conflicts with search metadata."""


def _validate_min_amount(min_amount: float | None) -> float | None:
    if min_amount is not None and not source_number(min_amount, minimum=0):
        raise SourceFetchError("USASpending min_amount invalid", reason_code="invalid_response")
    return min_amount


def _validate_max_pages(max_pages: int) -> int:
    if type(max_pages) is not int or not (1 <= max_pages <= MAX_PAGES_LIMIT):
        raise SourceFetchError("USASpending max_pages invalid", reason_code="invalid_response")
    return max_pages


def _validate_max_detail_lookups(max_detail_lookups: int) -> int:
    if type(max_detail_lookups) is not int or max_detail_lookups < 0:
        raise SourceFetchError("USASpending max_detail_lookups invalid", reason_code="invalid_response")
    return max_detail_lookups


def _validate_budget_seconds(budget_seconds: float | None) -> float | None:
    if budget_seconds is not None and (
        not source_number(budget_seconds, minimum=0) or float(budget_seconds) <= 0.0
    ):
        raise SourceFetchError("USASpending budget_seconds invalid", reason_code="invalid_response")
    return None if budget_seconds is None else float(budget_seconds)


def _default_budget_seconds(max_pages: int, max_detail_lookups: int) -> float:
    """Scale standalone budget from ``max_pages + max_detail_lookups`` and active rate limits."""
    limits = _request_policy.PROVIDER_LIMITS.get("usaspending", ())
    pace_s = max(
        (float(period) / float(count) for count, period in limits if count > 0 and period > 0),
        default=_FALLBACK_SECONDS_PER_REQUEST,
    )
    bounded_lookups = min(max_detail_lookups, max_pages * 50)
    return max(
        DEFAULT_MIN_BUDGET_SECONDS,
        (max_pages + bounded_lookups) * pace_s * 1.2 + 30.0,
    )


def _normalize_award_date(value: object) -> str:
    """Normalize USASpending date fields to date-only ISO strings.

    The API returns modification timestamps as naive datetime strings such as
    ``"2026-08-05 10:11:25"``. Downstream event-identity staging rejects
    naive timestamps, so truncate to the calendar date (``YYYY-MM-DD``),
    which the date-only availability path interprets unambiguously as UTC.
    Unparseable values become ``""`` so callers treat them as absent.
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        candidate = value.strip()
        for separator in (" ", "T"):
            if separator in candidate:
                candidate = candidate.split(separator, 1)[0]
                break
        try:
            return date.fromisoformat(candidate).isoformat()
        except ValueError:
            return ""
    return ""


def _new_award_window(date_from: str | None, date_to: str | None) -> tuple[str, str]:
    end = date_to or current_session_date()
    if not source_date(end) or (date_from is not None and not source_date(date_from)):
        raise SourceFetchError("USASpending award window invalid", reason_code="invalid_response")
    start = date_from or (date.fromisoformat(end) - timedelta(days=30)).isoformat()
    if start > end:
        raise SourceFetchError("USASpending award window invalid", reason_code="invalid_response")
    return start, end


class USASpendingSource:
    """Data source for federal contract awards via USASpending.gov API.

    No API key required. Provides search over government contract awards
    useful for identifying companies winning large federal contracts.
    """

    name: str = "usaspending"
    requires_api_key: bool = False

    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Protocol methods
    # ------------------------------------------------------------------

    def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Generic dispatcher.

        Supported params["method"] values:
            search_contracts, recent_large_contracts
        """
        method = params.get("method", "search_contracts")
        dispatch = {
            "search_contracts": self._dispatch_search_contracts,
            "recent_large_contracts": self._dispatch_recent_large,
        }
        handler = dispatch.get(method)
        if handler is None:
            return {"error": f"Unknown method '{method}'"}
        try:
            return handler(params)
        except SourceFetchError as exc:
            return {"error": str(exc)}
        except Exception:
            logger.error("USASpendingSource.fetch(%s) failed", method)
            return {"error": f"{method} fetch failed"}

    def is_available(self) -> bool:
        """USASpending uses the shared httpx client without an API key."""
        return True

    # ------------------------------------------------------------------
    # Public data methods
    # ------------------------------------------------------------------

    def search_contracts(self, keywords: list[str] | None = None, recipient: str | None = None,
                         date_from: str | None = None, date_to: str | None = None,
                         min_amount: float | None = None,
                         max_pages: int = DEFAULT_MAX_PAGES,
                         max_detail_lookups: int = DEFAULT_MAX_DETAIL_LOOKUPS,
                         budget_seconds: float | None = None) -> list[dict[str, Any]]:
        """Exhaust new-award windows; budget failures retain incomplete evidence."""
        date_from, date_to = _new_award_window(date_from, date_to)
        min_amount = _validate_min_amount(min_amount)
        max_pages = _validate_max_pages(max_pages)
        max_detail_lookups = _validate_max_detail_lookups(max_detail_lookups)
        budget_seconds = _validate_budget_seconds(budget_seconds)
        outer_deadline = current_provider_deadline("usaspending")
        if outer_deadline is None:
            effective_budget = (
                budget_seconds
                if budget_seconds is not None
                else _default_budget_seconds(max_pages, max_detail_lookups)
            )
            with provider_budget("usaspending", time.monotonic() + effective_budget):
                return self._search_contracts_bounded(
                    keywords, recipient, date_from, date_to, min_amount, max_pages, max_detail_lookups
                )
        if budget_seconds is not None:
            with provider_subbudget(
                "usaspending",
                maximum_seconds=budget_seconds,
                absolute_deadline=outer_deadline,
            ):
                return self._search_contracts_bounded(
                    keywords, recipient, date_from, date_to, min_amount, max_pages, max_detail_lookups
                )
        return self._search_contracts_bounded(
            keywords, recipient, date_from, date_to, min_amount, max_pages, max_detail_lookups
        )

    def _search_contracts_bounded(
        self,
        keywords: list[str] | None,
        recipient: str | None,
        date_from: str,
        date_to: str,
        min_amount: float | None,
        max_pages: int,
        max_detail_lookups: int,
    ) -> list[dict[str, Any]]:
        records, seen, page = [], set(), 1
        detail_state: dict[str, Any] = {
            "recipient_seen": set(),
            "lookups_used": 0,
            "max_lookups": max_detail_lookups,
            "deduplicated": 0,
            "skipped": 0,
        }
        while True:
            try:
                rows = self._search_contracts_page(
                    keywords, recipient, date_from, date_to, min_amount, page,
                    detail_state=detail_state,
                )
            except SourceFetchError as exc:
                exc.partial_data = {"contracts":records + exc.partial_data.get("contracts",[]),
                                    "coverage":{"mode":"exhaustive_window", "complete":False}}
                raise
            for row in rows:
                if row["award_key"] in seen:
                    raise SourceFetchError("USASpending pagination repeated awards", reason_code="invalid_response",
                                           partial_data={"contracts":records})
                seen.add(row["award_key"])
                records.append(row)
            if not rows.coverage['has_next']:
                return CoverageRecords(records, coverage={"mode":"exhaustive_window", "complete":True,
                    "returned":len(records), "date_from":date_from, "date_to":date_to, "pages":page,
                    "date_type":"new_awards_only", "amount_basis":"cumulative_award_obligations",
                    "issuer_attribution": self._identity_coverage(records, detail_state=detail_state)})
            if not rows or page >= max_pages:
                raise SourceFetchError("USASpending window incomplete", reason_code="invalid_response",
                                       partial_data={"contracts":records})
            page += 1

    def _search_contracts_page(
        self,
        keywords: list[str] | None = None,
        recipient: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        min_amount: float | None = None,
        page: int = 1,
        *,
        detail_state: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Search newly originated federal awards by base obligation date.

        Amount is the award's cumulative obligations at acquisition, not its
        initial obligation or a modification flow. Performance start and record
        maintenance dates do not establish new-award timing or publication.

        Args:
            keywords: Text search terms.
            recipient: Recipient/company name to filter by.
            date_from: Start date (YYYY-MM-DD).
            date_to: End date (YYYY-MM-DD).
            min_amount: Minimum award amount in USD.

        Returns:
            List of contract dicts with keys:
            award_id, recipient_name, amount, agency, start_date,
            last_modified_date, description.
        """
        date_from, date_to = _new_award_window(date_from, date_to)
        min_amount = _validate_min_amount(min_amount)
        filters: dict[str, Any] = {
            "award_type_codes": ["A", "B", "C", "D"],  # Contract types
        }
        if keywords:
            filters["keywords"] = keywords
        if recipient:
            filters["recipient_search_text"] = [recipient]
        if date_from or date_to:
            time_period = {"date_type": "new_awards_only"}
            if date_from:
                time_period["start_date"] = date_from
            if date_to:
                time_period["end_date"] = date_to
            filters["time_period"] = [time_period]
        if min_amount is not None:
            filters["award_amounts"] = [{"lower_bound": min_amount}]

        payload = {
            "filters": filters,
            "fields": [
                "Award ID",
                "Recipient Name",
                "Recipient UEI",
                "recipient_id",
                "Award Amount",
                "Base Obligation Date",
                "generated_internal_id",
                "Awarding Agency",
                "Start Date",
                "Last Modified Date",
                "Description",
            ],
            "page": page,
            "limit": 50,
            "sort": "Award Amount",
            "order": "desc",
        }

        try:
            resp = provider_request("usaspending", "POST",
                f"{BASE_URL}search/spending_by_award/",
                json=payload,
                timeout=30,
                stream=True,
            )
            try:
                if resp.status_code != 200:
                    logger.warning("USASpending search returned %d", resp.status_code)
                    raise SourceFetchError("USASpending request failed", reason_code="http_error", http_status=resp.status_code)
                raw = read_bounded_response(resp, provider="usaspending", max_bytes=8 * 1024 * 1024)
            finally:
                resp.close()

            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise SourceFetchError("USASpending response invalid", reason_code="invalid_response")
            results: list[dict[str, Any]] = []
            observed_at = datetime.now(timezone.utc).isoformat()
            for row in data["results"]:
                base_date = _normalize_award_date(row.get("Base Obligation Date")) if isinstance(row, dict) else ""
                generated_id = row.get("generated_internal_id") if isinstance(row, dict) else None
                internal_id = row.get("internal_id") if isinstance(row, dict) else None
                award_key = generated_id if source_text(generated_id) else (
                    f"internal_id:{internal_id}" if type(internal_id) is int and internal_id > 0 else "")
                if (not isinstance(row, dict) or not all(source_text(row.get(key)) for key in ("Award ID", "Recipient Name"))
                        or not source_number(row.get("Award Amount"), minimum=0)
                        or not source_date(base_date) or not award_key
                        or (date_from and base_date < date_from) or (date_to and base_date > date_to)):
                    raise SourceFetchError("USASpending award record invalid", reason_code="invalid_response",
                                           partial_data={"contracts": results})
                contract = {
                        "award_id": row.get("Award ID", ""),
                        "award_key": award_key,
                        "generated_internal_id": generated_id if source_text(generated_id) else None,
                        "internal_id": internal_id if type(internal_id) is int and internal_id > 0 else None,
                        "recipient_name": row.get("Recipient Name", ""),
                        "recipient_uei": native_uei(row.get("Recipient UEI")),
                        "recipient_id": row.get("recipient_id") if source_text(row.get("recipient_id")) else "",
                        "base_obligation_date": base_date,
                        "award_scope": "new_awards_only",
                        "amount_basis": "cumulative_award_obligations",
                        "observed_at": observed_at,
                        "amount": row.get("Award Amount", 0),
                        "agency": row.get("Awarding Agency", ""),
                        "start_date": _normalize_award_date(row.get("Start Date", "")),
                        "last_modified_date": _normalize_award_date(
                            row.get("Last Modified Date", "")
                        ),
                        "description": row.get("Description", ""),
                    }
                self._enrich_recipient_identity(
                    contract, search_award=row, detail_state=detail_state
                )
                results.append(contract)
            metadata = data.get('page_metadata', {})
            has_next = metadata.get('hasNext') if isinstance(metadata, dict) else None
            if type(has_next) is not bool or (metadata.get('page', page) != page):
                raise SourceFetchError("USASpending pagination metadata invalid", reason_code="invalid_response",
                                       partial_data={"contracts":results})
            return CoverageRecords(results, coverage={"has_next":has_next, "date_type":"new_awards_only",
                "amount_basis":"cumulative_award_obligations",
                "issuer_attribution": self._identity_coverage(results, detail_state=detail_state)})
        except Exception as exc:
            safe_error = source_fetch_error("USASpending contract fetch failed", exc)
            logger.error("%s", safe_error)
            raise safe_error from None

    @staticmethod
    def _identity_coverage(
        records: list[dict], *, detail_state: dict[str, Any] | None = None
    ) -> dict:
        # Recompute from native identifiers; a supplied flag is not proof.
        attributions = [resolve_award_issuer(row) for row in records]
        verified = sum(row["status"] == "verified_listed_target" for row in attributions)
        nonlisted = sum(row["status"] == "verified_no_listed_target" for row in attributions)
        resolved = verified + nonlisted
        coverage = {
            "mode": "reviewed_native_uei_crosswalk",
            "complete": resolved == len(records),
            "verified": verified,
            "verified_no_listed_target": nonlisted,
            "resolved": resolved,
            "unresolved": len(records) - resolved,
            "lookup_failures": sum(row.get("recipient_identity_status") == "lookup_failed" for row in records),
            "identity_mismatches": sum(row.get("recipient_identity_status") == "identity_mismatch" for row in records),
            "crosswalk_version": CROSSWALK_VERSION,
        }
        if detail_state is not None:
            coverage["detail_lookups_performed"] = int(detail_state["lookups_used"])
            coverage["detail_lookups_deduplicated"] = int(detail_state["deduplicated"])
            coverage["detail_lookups_skipped"] = int(detail_state["skipped"])
            coverage["max_detail_lookups"] = int(detail_state["max_lookups"])
        return coverage

    def _enrich_recipient_identity(
        self,
        contract: dict,
        *,
        search_award: dict | None = None,
        detail_state: dict[str, Any] | None = None,
    ) -> None:
        """Bind parent identity to this award; 404 or failures retain deterministic search status."""
        _ = search_award
        contract["parent_recipient_uei"] = ""
        contract["parent_recipient_name"] = ""
        contract["recipient_identity_status"] = "search_recipient"
        contract["recipient_identity_source"] = f"{BASE_URL}search/spending_by_award/"
        contract["issuer_attribution"] = resolve_award_issuer(contract)
        if contract["issuer_attribution"]["resolved"]:
            return
        if not (contract["recipient_uei"] or contract["recipient_id"]):
            contract["recipient_identity_status"] = "missing_native_recipient"
            return

        native_key = contract.get("generated_internal_id") or contract.get("internal_id")
        normalized_name = str(contract.get("recipient_name") or "").strip().casefold()
        recipient_key = (
            ("uei", contract["recipient_uei"], normalized_name)
            if contract["recipient_uei"]
            else ("id", contract["recipient_id"], normalized_name)
        )
        if detail_state is not None:
            if recipient_key in detail_state["recipient_seen"]:
                detail_state["deduplicated"] += 1
                return
            if detail_state["lookups_used"] >= detail_state["max_lookups"]:
                contract["recipient_identity_status"] = "lookup_skipped"
                detail_state["skipped"] += 1
                return
            detail_state["lookups_used"] += 1

        url = f"{BASE_URL}awards/{quote(str(native_key), safe='')}/"
        try:
            response = provider_request("usaspending", "GET", url, timeout=30, stream=True,
                                        return_statuses=(404,))
            try:
                if response.status_code == 404:
                    return
                if response.status_code != 200:
                    raise SourceFetchError(
                        "USASpending identity lookup unavailable",
                        reason_code="http_error",
                        http_status=response.status_code,
                    )
                raw = read_bounded_response(response, provider="usaspending", max_bytes=2 * 1024 * 1024)
            finally:
                response.close()
            detail = json.loads(raw)
            recipient = detail.get("recipient") if isinstance(detail, dict) else None
            if not isinstance(recipient, dict):
                raise TypeError("identity detail invalid")
            if (contract.get("generated_internal_id") and
                    detail.get("generated_unique_award_id") != contract["generated_internal_id"]):
                raise _RecipientIdentityMismatchError("award identity mismatch")
            if contract.get("internal_id") is not None and (
                    type(detail.get("id")) is not int or detail["id"] != contract["internal_id"]):
                raise _RecipientIdentityMismatchError("award internal identity mismatch")
            uei = native_uei(recipient.get("recipient_uei"))
            if (not uei or (contract["recipient_uei"] and contract["recipient_uei"] != uei)
                    or (contract["recipient_id"] and contract["recipient_id"] != recipient.get("recipient_hash"))):
                raise _RecipientIdentityMismatchError("recipient identity mismatch")
            parent = recipient.get("parent_recipient_uei")
            if isinstance(parent, str) and not parent.strip():
                parent = None
            if parent is not None and not native_uei(parent):
                raise _RecipientIdentityMismatchError("parent identity invalid")
            raw_parent_name = recipient.get("parent_recipient_name")
            parent_name = raw_parent_name.strip() if isinstance(raw_parent_name, str) else ""
            search_had_uei = bool(contract["recipient_uei"])
            updates = {
                "recipient_uei": uei,
                "parent_recipient_uei": native_uei(parent),
                "parent_recipient_name": parent_name,
                "recipient_identity_status": "native_award_verified",
                "recipient_identity_source": url,
            }
            contract.update(updates)
            contract["issuer_attribution"] = resolve_award_issuer(contract)
            if detail_state is not None:
                distinct_parent_name = bool(
                    parent_name and parent_name.casefold() != normalized_name
                )
                if (
                    search_had_uei
                    and not contract["issuer_attribution"]["resolved"]
                    and not updates["parent_recipient_uei"]
                    and not distinct_parent_name
                ):
                    detail_state["recipient_seen"].add(recipient_key)
        except _RecipientIdentityMismatchError:
            contract["recipient_identity_status"] = "identity_mismatch"
        except (SourceFetchError, json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError):
            # Award acquisition remains complete. Attribution is separately
            # incomplete and cannot create an actionable issuer or guessed ID.
            contract["recipient_identity_status"] = "lookup_failed"

    def get_recent_large_contracts(
        self,
        min_amount: float = DEFAULT_MIN_AMOUNT,
        days_back: int = 30,
        as_of: str | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_detail_lookups: int = DEFAULT_MAX_DETAIL_LOOKUPS,
        budget_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        """Find recent large federal contract awards.

        Args:
            min_amount: Minimum award amount in USD (default $50M).
            days_back: How many days back to search.
            as_of: Reference date string (YYYY-MM-DD). Defaults to today if None.
            max_pages: Bounded page cap for exhaustive window pagination (default 200).
            max_detail_lookups: Per-run cap on unresolved award detail lookups (default 100).
            budget_seconds: Optional budget cap in seconds (never extends an active outer budget).

        Returns:
            List of contract dicts (same format as search_contracts).
        """
        min_amount = _validate_min_amount(min_amount)
        max_pages = _validate_max_pages(max_pages)
        max_detail_lookups = _validate_max_detail_lookups(max_detail_lookups)
        budget_seconds = _validate_budget_seconds(budget_seconds)
        cache_key = f"recent_large|{min_amount}|{days_back}|{as_of}|{max_pages}|{max_detail_lookups}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        ref_date = datetime.strptime(as_of, "%Y-%m-%d") if as_of else datetime.fromisoformat(current_session_date())
        date_from = (ref_date - timedelta(days=days_back)).strftime("%Y-%m-%d")
        date_to = ref_date.strftime("%Y-%m-%d")

        results = self.search_contracts(
            date_from=date_from,
            date_to=date_to,
            min_amount=min_amount,
            max_pages=max_pages,
            max_detail_lookups=max_detail_lookups,
            budget_seconds=budget_seconds,
        )
        cov = getattr(results, "coverage", None)
        attr_cov = cov.get("issuer_attribution") if isinstance(cov, dict) else None
        lookup_failures = (
            int(attr_cov.get("lookup_failures", 0))
            if isinstance(attr_cov, dict)
            else sum(row.get("recipient_identity_status") == "lookup_failed" for row in results)
        )
        identity_mismatches = (
            int(attr_cov.get("identity_mismatches", 0))
            if isinstance(attr_cov, dict)
            else sum(row.get("recipient_identity_status") == "identity_mismatch" for row in results)
        )
        if lookup_failures == 0 and identity_mismatches == 0:
            self._cache[cache_key] = results
        return results

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def clear_cache(self) -> None:
        """Clear all cached data."""
        self._cache.clear()

    # ------------------------------------------------------------------
    # Internal dispatch helpers
    # ------------------------------------------------------------------

    def _dispatch_search_contracts(self, params: dict[str, Any]) -> dict[str, Any]:
        max_pages = DEFAULT_MAX_PAGES if params.get("max_pages") is None else params["max_pages"]
        max_detail_lookups = (
            DEFAULT_MAX_DETAIL_LOOKUPS
            if params.get("max_detail_lookups") is None
            else params["max_detail_lookups"]
        )
        return collection_envelope(self.search_contracts(
            keywords=params.get("keywords"), recipient=params.get("recipient"),
            date_from=params.get("date_from"), date_to=params.get("date_to"),
            min_amount=params.get("min_amount"), max_pages=max_pages,
            max_detail_lookups=max_detail_lookups,
            budget_seconds=params.get("budget_seconds")))

    def _dispatch_recent_large(self, params: dict[str, Any]) -> dict[str, Any]:
        min_amount = DEFAULT_MIN_AMOUNT if params.get("min_amount") is None else params["min_amount"]
        max_pages = DEFAULT_MAX_PAGES if params.get("max_pages") is None else params["max_pages"]
        max_detail_lookups = (
            DEFAULT_MAX_DETAIL_LOOKUPS
            if params.get("max_detail_lookups") is None
            else params["max_detail_lookups"]
        )
        return collection_envelope(self.get_recent_large_contracts(
            min_amount=min_amount,
            days_back=params.get("days_back", 30), as_of=params.get("as_of"), max_pages=max_pages,
            max_detail_lookups=max_detail_lookups,
            budget_seconds=params.get("budget_seconds")))
