from __future__ import annotations

from datetime import date
import sqlite3

from types import SimpleNamespace

import pytest

from tradingagents.strategies.metrics.models import (
    VALID_CANDIDATE_ISSUE_SEVERITIES,
    CandidateInputIssue,
    has_blocking_candidate_issues,
    infer_legacy_candidate_issue_severity,
    is_blocking_candidate_issue,
)
from tradingagents.strategies.state.generation_db import GenerationDB


def _candidate_input_issue(
    issue_id: str = "candidate-input-issue-alx-reference-bar",
    *,
    epoch_id: str = "epoch-1",
    session: date = date(2026, 8, 3),
    dependency_kind: str = "reference_bar",
    ticker: str = "ALX",
    reason_code: str = "invalid_data",
    detail: str = "",
) -> CandidateInputIssue:
    return CandidateInputIssue(
        issue_id=issue_id,
        epoch_id=epoch_id,
        session=session,
        dependency_kind=dependency_kind,
        ticker=ticker,
        reason_code=reason_code,
        created_at="2026-08-03T20:01:00+00:00",
        detail=detail,
    )


def test_candidate_input_issue_table_has_primary_key_and_unique_scope(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()

    with sqlite3.connect(store.path) as connection:
        columns = connection.execute(
            "PRAGMA table_info(candidate_input_issues)"
        ).fetchall()
        indexes = connection.execute(
            "PRAGMA index_list(candidate_input_issues)"
        ).fetchall()
        unique_index_columns = [
            [
                row[2]
                for row in connection.execute(
                    f"PRAGMA index_info({index[1]})"
                ).fetchall()
            ]
            for index in indexes
            if index[2]
        ]

    assert {column[1] for column in columns if column[5]} == {"issue_id"}
    assert any(
        cols == ["epoch_id", "session", "dependency_kind", "ticker"]
        for cols in unique_index_columns
    )


def test_candidate_input_issues_are_idempotent_by_id_and_scope(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    first = store.record_candidate_input_issue(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="reference_bar",
        ticker="alx",
        reason_code="invalid_data",
        detail="bad open",
        created_at="2026-08-03T20:01:00+00:00",
    )
    duplicate = store.record_candidate_input_issue(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="reference_bar",
        ticker="ALX",
        reason_code="missing_data",
        detail="later write ignored",
        created_at="2026-08-03T20:02:00+00:00",
    )

    assert duplicate.issue_id == first.issue_id
    loaded = store.load_candidate_input_issue(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="reference_bar",
        ticker="alx",
    )
    assert loaded == first


def test_candidate_input_issue_reads_are_bounded_and_deterministic(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    later = _candidate_input_issue(
        "issue-z", session=date(2026, 8, 4), ticker="ZKH"
    )
    first = _candidate_input_issue("issue-a", ticker="AAPL")
    other_epoch = _candidate_input_issue("issue-other", epoch_id="epoch-2", ticker="NCL")
    for issue in (later, first, other_epoch):
        store.save_candidate_input_issue(issue)

    assert store.read_candidate_input_issues("epoch-1", limit=1) == (later,)
    assert store.read_candidate_input_issues("epoch-1") == (later, first)
    assert store.read_candidate_input_issues(
        "epoch-1", session=date(2026, 8, 3)
    ) == (first,)
    assert store.read_session_candidate_input_issues("epoch-1", date(2026, 8, 3)) == (
        first,
    )


def test_readonly_generation_db_has_empty_candidate_input_issues_without_writes(
    tmp_path,
) -> None:
    db = GenerationDB.for_state_dir(tmp_path)
    store = GenerationDB.open_readonly(db.path)

    assert store.readonly
    assert store.read_candidate_input_issues("epoch-1") == ()
    assert (
        store.load_candidate_input_issue(
            epoch_id="epoch-1",
            session=date(2026, 8, 3),
            dependency_kind="reference_bar",
            ticker="ALX",
        )
        is None
    )


def test_candidate_input_issue_severity_persistence_and_validation(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()

    isolated = store.record_candidate_input_issue(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="reference_bar",
        ticker="PFX",
        reason_code="missing_data",
        detail="local_proven:missing_data",
        created_at="2026-08-03T20:01:00+00:00",
        severity="isolated",
    )
    outage = store.record_candidate_input_issue(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="volatility_history",
        ticker="NVDA",
        reason_code="provider_error",
        detail="http 503",
        created_at="2026-08-03T20:01:00+00:00",
        severity="provider_outage",
    )
    assert isolated.severity == "isolated"
    assert outage.severity == "provider_outage"

    loaded_isolated = store.load_candidate_input_issue(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="reference_bar",
        ticker="PFX",
    )
    loaded_outage = store.load_candidate_input_issue(
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="volatility_history",
        ticker="NVDA",
    )
    assert loaded_isolated == isolated
    assert loaded_outage == outage

    with sqlite3.connect(store.path) as conn:
        raw_payloads = dict(
            conn.execute(
                "SELECT ticker, payload_json FROM candidate_input_issues"
            ).fetchall()
        )
    assert '"severity":"isolated"' in raw_payloads["PFX"]
    assert '"severity":"provider_outage"' in raw_payloads["NVDA"]

    with pytest.raises(ValueError, match="invalid candidate input issue severity"):
        store.record_candidate_input_issue(
            epoch_id="epoch-1",
            session=date(2026, 8, 3),
            dependency_kind="reference_bar",
            ticker="BAD",
            reason_code="missing_data",
            severity="bogus",  # type: ignore[arg-type]
        )

    bad_record = CandidateInputIssue(
        issue_id="issue-bad",
        epoch_id="epoch-1",
        session=date(2026, 8, 3),
        dependency_kind="reference_bar",
        ticker="BAD",
        reason_code="missing_data",
        created_at="2026-08-03T20:01:00+00:00",
        severity="invalid",  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="invalid candidate input issue severity"):
        store.save_candidate_input_issue(bad_record)


def test_candidate_input_issue_decodes_legacy_rows_without_severity(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            """INSERT INTO candidate_input_issues (
                   issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "legacy-ipo",
                "epoch-legacy",
                "2026-07-01",
                "volatility_history",
                "UI",
                '{"detail":"short history","reason_code":"insufficient_history"}',
                "2026-07-01T20:00:00+00:00",
            ),
        )
        conn.execute(
            """INSERT INTO candidate_input_issues (
                   issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "legacy-missing",
                "epoch-legacy",
                "2026-07-01",
                "reference_bar",
                "ALX",
                '{"detail":"missing bar","reason_code":"missing_data"}',
                "2026-07-01T20:00:00+00:00",
            ),
        )
        conn.execute(
            """INSERT INTO candidate_input_issues (
                   issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "legacy-vol-missing",
                "epoch-legacy",
                "2026-07-01",
                "volatility_history",
                "ZKH",
                '{"detail":"no rows","reason_code":"missing_data"}',
                "2026-07-01T20:00:00+00:00",
            ),
        )

    ipo = store.load_candidate_input_issue(
        epoch_id="epoch-legacy",
        session=date(2026, 7, 1),
        dependency_kind="volatility_history",
        ticker="UI",
    )
    missing_bar = store.load_candidate_input_issue(
        epoch_id="epoch-legacy",
        session=date(2026, 7, 1),
        dependency_kind="reference_bar",
        ticker="ALX",
    )
    missing_vol = store.load_candidate_input_issue(
        epoch_id="epoch-legacy",
        session=date(2026, 7, 1),
        dependency_kind="volatility_history",
        ticker="ZKH",
    )
    assert ipo is not None and ipo.severity == "isolated"
    assert missing_bar is not None and missing_bar.severity == "provider_outage"
    assert missing_vol is not None and missing_vol.severity == "provider_outage"


@pytest.mark.parametrize(
    "tampered_payload",
    [
        '{"reason_code":"missing_data","detail":"","severity":"bogus"}',
        '{"reason_code":"insufficient_history","detail":"","severity":null}',
        '{"reason_code":"insufficient_history","detail":"","severity":123}',
        '{"reason_code":"insufficient_history","detail":"","severity":""}',
        '{"reason_code":"missing_data","detail":"","severity":"isolated","extra":"nope"}',
    ],
)
def test_candidate_input_issue_rejects_tampered_severity_payload(
    tmp_path, tampered_payload: str
) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            """INSERT INTO candidate_input_issues (
                   issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "tampered-1",
                "epoch-1",
                "2026-08-03",
                "volatility_history",
                "UI",
                tampered_payload,
                "2026-08-03T20:00:00+00:00",
            ),
        )

    with pytest.raises(ValueError, match="tampered candidate_input_issues payload"):
        store.load_candidate_input_issue(
            epoch_id="epoch-1",
            session=date(2026, 8, 3),
            dependency_kind="volatility_history",
            ticker="UI",
        )


def test_canonical_candidate_issue_severity_helpers() -> None:
    assert VALID_CANDIDATE_ISSUE_SEVERITIES == frozenset({"isolated", "provider_outage"})
    assert (
        infer_legacy_candidate_issue_severity("volatility_history", "insufficient_history")
        == "isolated"
    )
    assert (
        infer_legacy_candidate_issue_severity("reference_bar", "missing_data")
        == "provider_outage"
    )
    assert (
        infer_legacy_candidate_issue_severity("volatility_history", "invalid_data")
        == "provider_outage"
    )

    isolated_obj = CandidateInputIssue(
        issue_id="i-1",
        epoch_id="e-1",
        session=date(2026, 8, 3),
        dependency_kind="reference_bar",
        ticker="PFX",
        reason_code="missing_data",
        created_at="2026-08-03T20:00:00+00:00",
        severity="isolated",
    )
    outage_obj = CandidateInputIssue(
        issue_id="i-2",
        epoch_id="e-1",
        session=date(2026, 8, 3),
        dependency_kind="volatility_history",
        ticker="UI",
        reason_code="insufficient_history",
        created_at="2026-08-03T20:00:00+00:00",
        severity="provider_outage",
    )
    assert is_blocking_candidate_issue(isolated_obj) is False
    assert is_blocking_candidate_issue(outage_obj) is True

    # Dicts with explicit severity (including fail-closed on unknown/invalid severity).
    assert is_blocking_candidate_issue({"dependency_kind": "reference_bar", "reason_code": "missing_data", "severity": "isolated"}) is False
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history", "severity": "provider_outage"}) is True
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history", "severity": "unknown"}) is True
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history", "severity": None}) is True

    # Legacy dicts & objects lacking severity attribute.
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history"}) is False
    assert is_blocking_candidate_issue({"dependency_kind": "reference_bar", "reason_code": "missing_data"}) is True
    assert is_blocking_candidate_issue(SimpleNamespace(dependency_kind="volatility_history", reason_code="insufficient_history")) is False
    assert is_blocking_candidate_issue(SimpleNamespace(dependency_kind="reference_bar", reason_code="missing_data")) is True
    assert is_blocking_candidate_issue(SimpleNamespace(dependency_kind="volatility_history", reason_code="insufficient_history", severity="bogus")) is True

    assert has_blocking_candidate_issues([]) is False
    assert has_blocking_candidate_issues([isolated_obj, {"dependency_kind": "volatility_history", "reason_code": "insufficient_history"}]) is False
    assert has_blocking_candidate_issues([isolated_obj, outage_obj]) is True
