from __future__ import annotations

from datetime import date
import sqlite3

from tradingagents.strategies.metrics.models import CandidateInputIssue
from tradingagents.strategies.metrics.store import MetricStore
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
    store = MetricStore(tmp_path / "metrics.sqlite3")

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
    store = MetricStore(tmp_path / "metrics.sqlite3")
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
    store = MetricStore(tmp_path / "metrics.sqlite3")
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
    store = MetricStore.open_existing(db.path)

    assert store.read_only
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
