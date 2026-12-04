"""Deterministic UEI award attribution retains unknowns without hiding provider failures."""
from copy import deepcopy
from types import SimpleNamespace

from tradingagents.strategies.data_sources.award_identity import resolve_award_issuer
from tradingagents.strategies.data_sources.evidence import CoverageRecords
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError
from tradingagents.strategies.data_sources.usaspending_source import USASpendingSource
from tradingagents.strategies.modules.govt_contracts import GovtContractsStrategy
from tradingagents.strategies.orchestration.data_acquisition import DataAcquisitionService


def records():
    return [dict(award_id=f'AWARD-{i}', award_key=f'native-award-{i}', recipient_name=f'Recipient {i}',
        recipient_uei=uei, parent_recipient_uei='', recipient_identity_status='search_recipient',
        recipient_identity_source='https://api.usaspending.gov/api/v2/search/spending_by_award/',
        award_scope='new_awards_only', amount_basis='cumulative_award_obligations',
        base_obligation_date='2026-10-01', observed_at='2026-10-10T12:00:00+00:00', amount=100_000_000)
        for i, uei in enumerate(['XMUZGJN98231', 'VMEFT5X61JT9', 'UNKNOWN00001'])]


def acquisition(rows, **changes):
    coverage = dict(mode='exhaustive_window', complete=True, returned=len(rows), pages=1,
        date_from='2026-09-09', date_to='2026-10-09', date_type='new_awards_only',
        amount_basis='cumulative_award_obligations',
        issuer_attribution=USASpendingSource._identity_coverage(rows))
    coverage.update(changes)
    return CoverageRecords(rows, coverage=coverage)


def fetch(rows):
    registry = SimpleNamespace(get=lambda _: SimpleNamespace(get_recent_large_contracts=lambda **_: rows))
    return DataAcquisitionService({}, registry=registry).fetch_usaspending_data('2026-10-09')


def test_complete_acquisition_with_unknown_issuer_returns_contracts_and_coverage():
    rows = acquisition(records())
    original = deepcopy(rows)
    original_coverage = deepcopy(rows.coverage)
    payload = fetch(rows)
    assert 'error' not in payload
    assert payload['data']['contracts'] == original
    assert payload['coverage'] == original_coverage
    assert payload['coverage']['issuer_attribution']['verified'] == 1
    assert payload['coverage']['issuer_attribution']['verified_no_listed_target'] == 1
    assert payload['coverage']['issuer_attribution']['unresolved'] == 1


def test_supplied_flags_and_conflicting_parent_do_not_expand_verified_scope():
    rows = records()
    rows[2]['issuer_attribution'] = {'verified': True, 'status': 'verified_listed_target', 'ticker': 'BA'}
    rows[0].update(parent_recipient_uei='VMEFT5X61JT9', recipient_identity_status='native_award_verified')
    assert resolve_award_issuer(rows[0])['reason'] == 'conflicting_recipient_issuer'
    assert resolve_award_issuer(rows[2])['reason'] == 'unverified_recipient_issuer'
    cov = USASpendingSource._identity_coverage(rows)
    assert cov['verified'] == 0
    assert cov['verified_no_listed_target'] == 1
    assert cov['unresolved'] == 2


def test_screen_retains_unknown_discovery_but_only_verified_is_actionable():
    payload = fetch(acquisition(records()))
    population = GovtContractsStrategy().screen({'usaspending': payload}, '2026-10-09', {'analysis_budget': 10})
    assert len(population.admission_manifest['discovered']) == 3
    assert [c.ticker for c in population if not c.journal_only] == ['UNH']
    unknown = next(c for c in population if c.metadata['award_key'] == 'native-award-2')
    assert unknown.journal_only and unknown.ticker == ''
    assert unknown.metadata['non_actionable_reason'] == 'unverified_recipient_issuer'
    assert not unknown.metadata.get('equity_universe_excluded')


def test_original_native_50_awards_remain_unchanged_with_exact_reviewed_partition():
    import hashlib
    import json
    from pathlib import Path
    from historical.replay import _decode_typed_json
    path = Path(__file__).parent / 'fixtures/usaspending-native-50-awards.json'
    original_bytes = path.read_bytes()
    document = json.loads(original_bytes)
    encoded = document['encoded_native_payload']
    native = _decode_typed_json(encoded)
    assert hashlib.sha256(encoded.encode()).hexdigest() == 'fbde445402b1db329cc6a12e8145c432a2940f0b5e445611edf9b3b74ebf696f'
    cov = USASpendingSource._identity_coverage(native['data']['contracts'])
    assert cov['verified'] == 15
    assert cov['verified_no_listed_target'] == 28
    assert cov['unresolved'] == 7
    assert path.read_bytes() == original_bytes


def test_provider_failure_surfaces_error_without_false_completeness():
    def failed(**kwargs):
        raise SourceFetchError('fixed provider failure', reason_code='http_error', http_status=503)
    registry = SimpleNamespace(get=lambda _: SimpleNamespace(get_recent_large_contracts=failed))
    payload = DataAcquisitionService({}, registry=registry).fetch_usaspending_data('2026-10-09')
    assert 'http_error' in payload['error']
    assert 'attribution_scope' not in payload
