"""Candidate input issue persistence, schema, severity decoding, and tamper validation tests."""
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

S1, S2 = date(2026, 8, 3), date(2026, 8, 4)


def _issue(issue_id: str = "issue-1", *, epoch_id: str = "epoch-1", session: date = S1, dependency_kind: str = "reference_bar", ticker: str = "ALX", reason_code: str = "invalid_data", severity: str = "provider_outage") -> CandidateInputIssue:
    return CandidateInputIssue(issue_id=issue_id, epoch_id=epoch_id, session=session, dependency_kind=dependency_kind, ticker=ticker, reason_code=reason_code, created_at="2026-08-03T20:01:00+00:00", severity=severity)


def test_candidate_input_issue_schema_idempotency_reads_and_readonly(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    with sqlite3.connect(store.path) as conn:
        cols = conn.execute("PRAGMA table_info(candidate_input_issues)").fetchall()
        uniq = [[r[2] for r in conn.execute(f"PRAGMA index_info({idx[1]})").fetchall()] for idx in conn.execute("PRAGMA index_list(candidate_input_issues)").fetchall() if idx[2]]
    assert {c[1] for c in cols if c[5]} == {"issue_id"}
    assert ["epoch_id", "session", "dependency_kind", "ticker"] in uniq

    first = store.record_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="reference_bar", ticker="alx", reason_code="invalid_data", detail="bad open", created_at="2026-08-03T20:01:00+00:00")
    dup = store.record_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="reference_bar", ticker="ALX", reason_code="missing_data", detail="ignored", created_at="2026-08-03T20:02:00+00:00")
    assert dup.issue_id == first.issue_id
    assert store.load_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="reference_bar", ticker="alx") == first

    later = _issue("issue-z", session=S2, ticker="ZKH")
    other = _issue("issue-other", epoch_id="epoch-2", ticker="NCL")
    for item in (later, other):
        store.save_candidate_input_issue(item)
    assert store.read_candidate_input_issues("epoch-1", limit=1) == (later,)
    assert store.read_candidate_input_issues("epoch-1") == (later, first)
    assert store.read_candidate_input_issues("epoch-1", session=S1) == (first,)
    assert store.read_session_candidate_input_issues("epoch-1", S1) == (first,)

    ro_db = GenerationDB.for_state_dir(tmp_path / "ro")
    ro = GenerationDB.open_readonly(ro_db.path)
    assert ro.readonly and ro.read_candidate_input_issues("epoch-1") == ()
    assert ro.load_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="reference_bar", ticker="ALX") is None


def test_candidate_input_issue_severity_persistence_legacy_decoding_and_validation(tmp_path) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    iso = store.record_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="reference_bar", ticker="PFX", reason_code="missing_data", detail="local", created_at="2026-08-03T20:01:00+00:00", severity="isolated")
    out = store.record_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="volatility_history", ticker="NVDA", reason_code="provider_error", detail="503", created_at="2026-08-03T20:01:00+00:00", severity="provider_outage")
    assert (iso.severity, out.severity) == ("isolated", "provider_outage")
    assert store.load_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="reference_bar", ticker="PFX") == iso
    assert store.load_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="volatility_history", ticker="NVDA") == out

    with sqlite3.connect(store.path) as conn:
        raw = dict(conn.execute("SELECT ticker, payload_json FROM candidate_input_issues").fetchall())
    assert '"severity":"isolated"' in raw["PFX"] and '"severity":"provider_outage"' in raw["NVDA"]

    with pytest.raises(ValueError, match="invalid candidate input issue severity"):
        store.record_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="reference_bar", ticker="BAD", reason_code="missing_data", severity="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid candidate input issue severity"):
        store.save_candidate_input_issue(_issue("issue-bad", ticker="BAD", reason_code="missing_data", severity="invalid"))

    # Legacy rows lacking severity decode via canonical inference.
    legacy_rows = [
        ("legacy-ipo", "volatility_history", "UI", '{"detail":"short","reason_code":"insufficient_history"}', "isolated"),
        ("legacy-bar", "reference_bar", "ALX", '{"detail":"missing","reason_code":"missing_data"}', "provider_outage"),
        ("legacy-vol", "volatility_history", "ZKH", '{"detail":"empty","reason_code":"missing_data"}', "provider_outage"),
    ]
    with sqlite3.connect(store.path) as conn:
        for iid, kind, tkr, payload, _ in legacy_rows:
            conn.execute("INSERT INTO candidate_input_issues (issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at) VALUES (?, 'epoch-legacy', '2026-07-01', ?, ?, ?, '2026-07-01T20:00:00+00:00')", (iid, kind, tkr, payload))
    for _, kind, tkr, _, expected_sev in legacy_rows:
        loaded = store.load_candidate_input_issue(epoch_id="epoch-legacy", session=date(2026, 7, 1), dependency_kind=kind, ticker=tkr)
        assert loaded is not None and loaded.severity == expected_sev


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
def test_candidate_input_issue_rejects_tampered_severity_payload(tmp_path, tampered_payload: str) -> None:
    store = GenerationDB(tmp_path / "metrics.sqlite3")
    store.initialize()
    with sqlite3.connect(store.path) as conn:
        conn.execute("INSERT INTO candidate_input_issues (issue_id, epoch_id, session, dependency_kind, ticker, payload_json, created_at) VALUES ('t-1', 'epoch-1', '2026-08-03', 'volatility_history', 'UI', ?, '2026-08-03T20:00:00+00:00')", (tampered_payload,))
    with pytest.raises(ValueError, match="tampered candidate_input_issues payload"):
        store.load_candidate_input_issue(epoch_id="epoch-1", session=S1, dependency_kind="volatility_history", ticker="UI")


def test_canonical_candidate_issue_severity_helpers() -> None:
    assert VALID_CANDIDATE_ISSUE_SEVERITIES == frozenset({"isolated", "provider_outage"})
    assert infer_legacy_candidate_issue_severity("volatility_history", "insufficient_history") == "isolated"
    assert infer_legacy_candidate_issue_severity("reference_bar", "missing_data") == "provider_outage"
    assert infer_legacy_candidate_issue_severity("volatility_history", "invalid_data") == "provider_outage"

    iso = _issue("i-1", ticker="PFX", reason_code="missing_data", severity="isolated")
    out = _issue("i-2", dependency_kind="volatility_history", ticker="UI", reason_code="insufficient_history", severity="provider_outage")
    assert is_blocking_candidate_issue(iso) is False and is_blocking_candidate_issue(out) is True
    assert is_blocking_candidate_issue({"dependency_kind": "reference_bar", "reason_code": "missing_data", "severity": "isolated"}) is False
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history", "severity": "provider_outage"}) is True
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history", "severity": "unknown"}) is True
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history", "severity": None}) is True
    assert is_blocking_candidate_issue({"dependency_kind": "volatility_history", "reason_code": "insufficient_history"}) is False
    assert is_blocking_candidate_issue({"dependency_kind": "reference_bar", "reason_code": "missing_data"}) is True
    assert is_blocking_candidate_issue(SimpleNamespace(dependency_kind="volatility_history", reason_code="insufficient_history")) is False
    assert is_blocking_candidate_issue(SimpleNamespace(dependency_kind="reference_bar", reason_code="missing_data")) is True
    assert is_blocking_candidate_issue(SimpleNamespace(dependency_kind="volatility_history", reason_code="insufficient_history", severity="bogus")) is True
    assert has_blocking_candidate_issues([]) is False
    assert has_blocking_candidate_issues([iso, {"dependency_kind": "volatility_history", "reason_code": "insufficient_history"}]) is False
    assert has_blocking_candidate_issues([iso, out]) is True
