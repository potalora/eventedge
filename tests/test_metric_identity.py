import hashlib
import json
from dataclasses import fields, replace
from datetime import UTC, date, datetime

import pytest

from tradingagents.strategies.metrics.identity import (
    event_key,
    signal_id,
)
from tradingagents.strategies.metrics.models import (
    METRIC_SCHEMA_VERSION,
    OUTCOME_WINDOWS,
    MetricEpoch,
    OutcomeRecord,
    SignalMetricRecord,
    StrategyHealthRecord,
)


def _record(direction: str) -> SignalMetricRecord:
    event = event_key(
        source="courtlistener",
        source_event_id="docket-42",
        ticker="AAPL",
        event_at=datetime(2026, 7, 30, 14, tzinfo=UTC),
        evidence_hash="abc",
    )
    return SignalMetricRecord(
        event_key=event,
        signal_id=signal_id("epoch-1", "litigation", "30d", direction, event),
        epoch_id="epoch-1",
        policy_id="30d",
        strategy="litigation",
        ticker="AAPL",
        direction=direction,
        decision_at=datetime(2026, 7, 30, 20, tzinfo=UTC),
        reference_session=date(2026, 7, 30),
    )


def test_event_key_is_generation_independent_and_stable() -> None:
    args = dict(
        source="edgar",
        source_event_id="accession-1",
        ticker="MSFT",
        event_at=datetime(2026, 7, 29, 12, tzinfo=UTC),
        evidence_hash="hash-1",
    )
    assert event_key(**args) == event_key(**dict(reversed(list(args.items()))))


@pytest.mark.parametrize(
    "record_type",
    [
        MetricEpoch,
        SignalMetricRecord,
        OutcomeRecord,
        StrategyHealthRecord,
    ],
)
def test_metric_records_are_frozen_dataclasses(record_type: type[object]) -> None:
    assert record_type.__dataclass_params__.frozen is True


def test_metric_record_fields_and_schema_constants_are_exact() -> None:
    assert METRIC_SCHEMA_VERSION == 2
    assert OUTCOME_WINDOWS == (5, 10, 20, 30)
    assert tuple(field.name for field in fields(MetricEpoch)) == (
        "epoch_id",
        "generation_id",
        "generation_commit",
        "behavior_hash",
        "config_hash",
        "metric_schema_version",
        "execution_clock_version",
        "pricing_version",
        "cost_model_version",
        "start_session",
        "end_session",
        "status",
        "boundary_reason",
    )
    assert tuple(field.name for field in fields(SignalMetricRecord)) == (
        "event_key",
        "signal_id",
        "epoch_id",
        "policy_id",
        "strategy",
        "ticker",
        "direction",
        "decision_at",
        "reference_session",
        "journal_only", "analysis_status", "analysis_valid", "analysis_admitted",
        "non_actionable_reason", "discovery_id",
    )
    assert tuple(field.name for field in fields(OutcomeRecord)) == (
        "outcome_id",
        "signal_id",
        "event_key",
        "epoch_id",
        "strategy",
        "policy_id",
        "ticker",
        "direction",
        "holding_sessions",
        "entry_session",
        "exit_session",
        "entry_price",
        "exit_price",
        "raw_return",
        "signed_return",
        "status",
        "invalid_reason",
        "return_basis",
        "journal_only", "analysis_status", "analysis_valid", "analysis_admitted",
        "non_actionable_reason", "discovery_id",
    )
    assert tuple(field.name for field in fields(StrategyHealthRecord)) == (
        "health_id",
        "epoch_id",
        "session",
        "policy_id",
        "strategy",
        "status",
        "signal_count",
        "evidence",
    )


def _expected_id(kind: str, *parts: object) -> str:
    payload = json.dumps(
        [kind, *parts], sort_keys=True, separators=(",", ":"), default=str
    )
    return f"{kind}_{hashlib.sha256(payload.encode()).hexdigest()[:24]}"


def test_event_key_normalizes_only_planned_identity_fields() -> None:
    event_at = datetime(2026, 7, 29, 12, tzinfo=UTC)
    actual = event_key(
        source="  EDGAR ",
        source_event_id=" accession-1 ",
        ticker=" msft ",
        event_at=event_at,
        evidence_hash="hash-1",
    )
    expected = _expected_id(
        "event",
        "edgar",
        "accession-1",
        "MSFT",
        event_at.isoformat(),
        "hash-1",
    )
    assert actual == expected
    assert actual.startswith("event_")


@pytest.mark.parametrize("source_event_id", ["", "   "])
def test_event_key_rejects_empty_normalized_source_event_id(
    source_event_id: str,
) -> None:
    with pytest.raises(ValueError, match="source_event_id is required"):
        event_key("edgar", source_event_id, "MSFT", None, "hash-1")


def test_signal_id_changes_for_every_semantic_identity_part() -> None:
    parts = ["epoch-1", "litigation", "30d", "long", "event-1"]
    baseline = signal_id(*parts)
    assert baseline == _expected_id("signal", *parts)
    assert baseline.startswith("signal_")
    replacements = ["epoch-2", "filing", "3m", "short", "event-2"]
    for index, replacement in enumerate(replacements):
        changed = parts.copy()
        changed[index] = replacement
        assert signal_id(*changed) != baseline
