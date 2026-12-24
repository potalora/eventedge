"""Native recipient identity must survive source parsing and admission."""
from unittest.mock import patch

import httpx
import pytest

from tradingagents.strategies.data_sources import usaspending_source as usa
from tradingagents.strategies.data_sources.award_identity import resolve_award_issuer
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy

CHILD_ID = "df8638e3-b642-fae8-6730-21c1ec716038-C"


def _resp(body):
    return httpx.Response(200, json=body)


def award(**changes):
    return {
        "Award ID": "NEW-PIID", "Recipient Name": "BOEING COUNTY PLUMBING LLC",
        "Award Amount": 250_000_000, "Base Obligation Date": "2026-10-01",
        "generated_internal_id": "CONT_AWD_NEW-PIID_9700_-NONE-_-NONE-", "internal_id": 42, **changes,
    }


def subsidiary_detail(**changes):
    return {
        "id": 42, "generated_unique_award_id": "CONT_AWD_NEW-PIID_9700_-NONE-_-NONE-",
        "recipient": {
            "recipient_hash": CHILD_ID, "recipient_name": "BOEING SPACE OPERATIONS",
            "recipient_uei": "M6BRZ1FHEZQ1", "parent_recipient_uei": "NU2UC8MX6NK1",
            "parent_recipient_name": "THE BOEING COMPANY",
        }, **changes,
    }


def child_award():
    return award(**{"Recipient Name": "BOEING SPACE OPERATIONS", "Recipient UEI": "M6BRZ1FHEZQ1", "recipient_id": CHILD_ID})


def parse_and_screen(row, detail=None):
    resps = [_resp({"results": [row], "page_metadata": {"page": 1, "hasNext": False}})] + ([_resp(detail)] if detail is not None else [])
    with patch.object(usa, "provider_request", side_effect=resps):
        records = usa.USASpendingSource()._search_contracts_page(date_from="2026-09-09", date_to="2026-10-09")
    return GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": records}}}, "2026-10-09", {})


def test_verified_recipient_parent_sikorsky_and_unverified_exclusions():
    # Substring without verified UEI is excluded.
    unv = parse_and_screen(award())
    assert len(unv) == 0 and unv.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1 and unv.admission_manifest["scope_exclusions"]["award_ids"] == ["NEW-PIID"]

    # Reviewed native UEI resolves directly to BA with SEC provenance.
    ba = parse_and_screen(award(**{"Recipient Name": "THE BOEING COMPANY", "Recipient UEI": "WZWRLY4G3PL8", "recipient_id": "22d282c6-4508-7d30-97f1-7401ea73b12a-C"}))
    attr = ba[0].metadata["issuer_attribution"]
    assert len(ba) == 1 and ba[0].ticker == "BA" and not ba[0].journal_only and attr["verified"] and attr["cik"] == "0000012927" and attr["matched_uei"] == "WZWRLY4G3PL8" and attr["relationship"] == "recipient" and any("sec.gov/Archives" in u for u in attr["provenance"])

    # Subsidiary parent UEI resolves to BA; Sikorsky resolves to LMT without name alias.
    sub = parse_and_screen(child_award(), subsidiary_detail())
    assert len(sub) == 1 and sub[0].ticker == "BA" and not sub[0].journal_only and sub[0].metadata["issuer_attribution"]["relationship"] == "parent" and sub[0].metadata["issuer_attribution"]["matched_uei"] == "NU2UC8MX6NK1" and sub[0].metadata["recipient_identity_status"] == "native_award_verified" and sub.admission_manifest["admitted"][0]["journal_only"] is False

    sik_row = award(**{"Recipient Name": "SIKORSKY AIRCRAFT CORPORATION", "Recipient UEI": "UTJWTSLMFNG4", "recipient_id": "d64537c9-5482-dd40-cdd4-5cf07b66329d-C"})
    sik_det = subsidiary_detail()
    sik_det["recipient"].update(recipient_hash="d64537c9-5482-dd40-cdd4-5cf07b66329d-C", recipient_name="SIKORSKY AIRCRAFT CORPORATION", recipient_uei="UTJWTSLMFNG4", parent_recipient_uei="ZFN2JJXBLZT3", parent_recipient_name="LOCKHEED MARTIN CORP")
    sik = parse_and_screen(sik_row, sik_det)
    assert len(sik) == 1 and sik[0].ticker == "LMT" and not sik[0].journal_only and sik[0].metadata["issuer_attribution"]["relationship"] == "parent"

    # Unrelated native parent, caller-supplied ticker without native link, and conflicting UEIs fail closed.
    rel_row = child_award(); rel_row["Recipient Name"] = "BOEING COUNTY PLUMBING LLC"
    rel_det = subsidiary_detail(); rel_det["recipient"]["recipient_name"] = rel_row["Recipient Name"]; rel_det["recipient"]["parent_recipient_uei"] = "UNKNOWN12345"
    unrel = parse_and_screen(rel_row, rel_det)
    assert len(unrel) == 0 and unrel.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1

    forged = GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": [{
        "award_id": "NEW-PIID", "award_key": "CONT_AWD_NEW-PIID_9700_-NONE-_-NONE-", "recipient_name": "THE BOEING COMPANY",
        "ticker": "BA", "parent_recipient_uei": "NU2UC8MX6NK1", "issuer_attribution": {"verified": True, "ticker": "BA"},
        "amount": 250_000_000, "base_obligation_date": "2026-10-01", "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations", "observed_at": "2026-10-09T00:00:00+00:00",
    }]}}}, "2026-10-09", {})
    assert len(forged) == 0 and forged.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1
    assert resolve_award_issuer({"recipient_uei": "WZWRLY4G3PL8", "parent_recipient_uei": "ZFN2JJXBLZT3", "recipient_identity_status": "native_award_verified"}) == {"verified": False, "resolved": False, "status": "unresolved", "reason": "conflicting_recipient_issuer"}


@pytest.mark.parametrize("field,value", [
    ("generated_unique_award_id", "CONT_AWD_DIFFERENT"), ("id", 43), ("recipient_uei", "WZWRLY4G3PL8"),
    ("recipient_hash", "different-recipient-C"), ("parent_recipient_uei", ["NU2UC8MX6NK1", "ZFN2JJXBLZT3"]),
])
def test_mismatched_or_ambiguous_detail_cannot_attribute_award(field, value):
    detail = subsidiary_detail()
    if field in ("generated_unique_award_id", "id"):
        detail[field] = value
    else:
        detail["recipient"][field] = value
    cands = parse_and_screen(child_award(), detail)
    assert len(cands) == 1 and cands[0].ticker == "" and cands[0].journal_only and not cands[0].metadata["issuer_attribution"]["verified"]


def test_lookup_failure_search_fields_budget_zero_and_deterministic_priority():
    # Lookup failure preserves award & coverage without leaking provider text.
    with patch.object(usa, "provider_request", side_effect=[_resp({"results": [child_award()], "page_metadata": {"page": 1, "hasNext": False}}), SourceFetchError("private-provider-body", reason_code="timeout")]):
        recs = usa.USASpendingSource().search_contracts(date_from="2026-09-09", date_to="2026-10-09")
    assert len(recs) == 1 and recs[0]["recipient_identity_status"] == "lookup_failed" and recs.coverage["complete"]
    ident = recs.coverage["issuer_attribution"]
    assert ident["lookup_failures"] == 1 and ident["unresolved"] == 1 and not ident["complete"] and "private-provider-body" not in repr(recs)
    c_fail = GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": recs}}}, "2026-10-09", {})
    assert len(c_fail) == 0 and c_fail.admission_manifest["scope_exclusions"]["lookup_failed"] == 1

    # Search payload requests native identity fields under new_awards_only.
    with patch.object(usa, "provider_request", return_value=_resp({"results": [], "page_metadata": {"page": 1, "hasNext": False}})) as req:
        usa.USASpendingSource().search_contracts(date_from="2026-09-09", date_to="2026-10-09")
    payload = req.call_args.kwargs["json"]
    assert {"Recipient UEI", "recipient_id", "Base Obligation Date"} <= set(payload["fields"])
    assert payload["filters"]["time_period"] == [{"start_date": "2026-09-09", "end_date": "2026-10-09", "date_type": "new_awards_only"}]

    # Unknown excluded even with analysis_budget=0; verified awards prioritized deterministically regardless of input order.
    zero_b = GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": [{
        "award_id": "NEW-PIID", "award_key": "CONT_AWD_NEW-PIID_9700_-NONE-_-NONE-", "recipient_name": "BOEING COUNTY PLUMBING LLC",
        "amount": 250_000_000, "base_obligation_date": "2026-10-01", "award_scope": "new_awards_only",
        "amount_basis": "cumulative_award_obligations", "observed_at": "2026-10-09T00:00:00+00:00",
    }]}}}, "2026-10-09", {"analysis_budget": 0})
    assert len(zero_b) == 0 and zero_b.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 1

    rows = [award(**{"Award ID": f"NEW-{n}", "generated_internal_id": f"CONT_AWD_NEW-{n}_9700_-NONE-_-NONE-", "internal_id": n, "Recipient Name": name, "Award Amount": amt, **({"Recipient UEI": uei} if uei else {})}) for n, name, amt, uei in [
        (1, "UNVERIFIED PRIVATE A", 900_000_000, ""), (2, "UNVERIFIED PRIVATE B", 800_000_000, ""),
        (3, "UNVERIFIED PRIVATE C", 700_000_000, ""), (4, "THE BOEING COMPANY", 250_000_000, "WZWRLY4G3PL8"),
        (5, "LOCKHEED MARTIN CORP", 150_000_000, "H7PNSVNN5827"),
    ]]
    pops = []
    for ordered in (rows, list(reversed(rows))):
        with patch.object(usa, "provider_request", return_value=_resp({"results": ordered, "page_metadata": {"page": 1, "hasNext": False}})):
            r = usa.USASpendingSource()._search_contracts_page(date_from="2026-09-09", date_to="2026-10-09")
        pops.append(GovtContractsStrategy().screen({"usaspending": {"data": {"contracts": r}}}, "2026-10-09", {"analysis_budget": 3}))
    for pop in pops:
        assert [c.ticker for c in pop] == ["BA", "LMT"] and [c.metadata["award_id"] for c in pop] == ["NEW-4", "NEW-5"]
        assert pop.admission_manifest["policy"] == "verified_issuer_first_score_desc_ticker_source_identity_v1" and len(pop.admission_manifest["discovered"]) == 2 and pop.admission_manifest["excluded"] == [] and pop.admission_manifest["scope_exclusions"]["unverified_recipient_issuer"] == 3
    assert pops[0].admission_manifest == pops[1].admission_manifest
