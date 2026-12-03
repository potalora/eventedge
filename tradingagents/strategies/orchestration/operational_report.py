"""Deterministic exact-session operational evidence, without store migrations."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any

from tradingagents.strategies.modules import get_paper_trade_strategies
from tradingagents.strategies.metrics.store import MetricStore
from tradingagents.strategies.orchestration.daily_pipeline import (
    aggregate_candidate_input_issues, canonical_candidate_input_issue_summaries,
)
from tradingagents.strategies.orchestration.run_outcome import (
    DAILY_RESULT_ENVELOPE_KEYS, DAILY_RESULT_PREFIX, DAILY_RESULT_WIRE_VERSION,
)
from tradingagents.strategies.orchestration.runtime_lock import canonical_runtime_lock_path, runtime_lock
from tradingagents.strategies.orchestration.source_coverage import (
    aggregate_source_health_failures, canonical_source_scope_limits, source_scope_limits_from_health,
)
from tradingagents.strategies.orchestration._io import (
    CANONICAL_COHORTS,
    load_json_strict,
    open_sqlite,
)
from tradingagents.strategies.state.generation_db import GENERATION_DB_FILENAME
from tradingagents.strategies.state.portfolio_ledger import LedgerConflictError, PortfolioLedger

_CONTRACT_VERSION = 1
_MAX_SOURCE_BYTES = 64 * 1024 * 1024


def _short_history_only(issues) -> bool:
    return all(
        isinstance(issue, dict)
        and issue.get("dependency_kind") == "volatility_history"
        and issue.get("reason_code") == "insufficient_history"
        for issue in issues
    )


def _configuration_fingerprint(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()

EXPECTED_COHORTS = tuple(sorted(CANONICAL_COHORTS))
_SAFE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}')
_PROVIDERS = frozenset({'edgar','fred','finnhub','congress','regulations','courtlistener',
                        'noaa','usda','drought_monitor','usaspending','cftc','yfinance','openbb'})
_HEALTHY = frozenset({'signals', 'legitimate_no_event'})
_FAILURES = frozenset({'data_failure', 'strategy_defect', 'unavailable'})
_PREFLIGHT_LABELS = {
    'screen': 'screen (source screening)',
    'governed': 'governed (price readiness)',
    'all': 'all (source screening and price readiness)',
}
_CONFIG_DIGEST = re.compile(r'[0-9a-f]{64}')


def _metrics_db_path(state: Path) -> Path:
    return state / GENERATION_DB_FILENAME


def _cohort_db_path(state: Path, cohort_name: str) -> tuple[Path, bool]:
    return state / GENERATION_DB_FILENAME, True


def _safe_id(value: Any) -> bool:
    return isinstance(value, str) and _SAFE_ID.fullmatch(value) is not None


def _load_json(path: Path) -> Any:
    return load_json_strict(path, max_bytes=32 * 1024 * 1024, reject_symlinks=False)


@contextmanager
def _database(path: Path):
    # mode=ro via _io.open_sqlite with closing() guaranteed.
    with open_sqlite(path, readonly=True) as connection:
        connection.execute('BEGIN')
        yield connection


def _wire(stdout: Any) -> dict[str, Any]:
    if not isinstance(stdout, str):
        raise ValueError('invalid stdout')
    lines = [line for line in stdout.splitlines() if line.strip()]
    marked = [line for line in lines if line.startswith(DAILY_RESULT_PREFIX)]
    if len(marked) != 1 or marked[0] != lines[-1]:
        raise ValueError('missing or ambiguous final wire')
    envelope = json.loads(marked[0].removeprefix(DAILY_RESULT_PREFIX))
    if (not isinstance(envelope, dict) or set(envelope) != DAILY_RESULT_ENVELOPE_KEYS
            or type(envelope['wire_version']) is not int
            or envelope['wire_version'] != DAILY_RESULT_WIRE_VERSION
            or not isinstance(envelope['cohort_results'], dict)):
        raise ValueError('invalid current wire')
    results = envelope['cohort_results']
    if set(results) != set(EXPECTED_COHORTS):
        raise ValueError('incomplete cohort wire')
    for result in results.values():
        if not isinstance(result, dict) or any(type(result.get(key)) is not bool for key in (
                'error', 'execution_valid', 'staging_valid', 'degraded', 'input_coverage_valid')):
            raise ValueError('invalid cohort lifecycle')
        if result['error'] and result['staging_valid']:
            raise ValueError('failed staging marked complete')
        if not result['error'] and (not result['execution_valid'] or
                                    not result['degraded'] and not result['staging_valid']):
            raise ValueError('invalid completed cohort')
    return results


def _wire_outcome(wire: dict) -> str:
    return ('failed' if any(row['error'] for row in wire.values()) else
            'degraded' if any(row['degraded'] for row in wire.values()) else 'clean')


def _preflight_failures(artifact: dict) -> list[dict]:
    if 'screen_source_failures' in artifact['result']:
        raw = artifact['result']['screen_source_failures']
        if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
            raise ValueError('invalid native preflight source diagnostics')
        return list(raw)
    failures = []
    structured = artifact['result'].get('failures', [])
    for failure in structured if isinstance(structured, list) else []:
        if not isinstance(failure, dict):
            continue
        source = failure.get('source') or str(failure.get('strategy', '')).removeprefix('source:')
        text = str(failure.get('error', ''))
        status = re.search(r'(?:http_status[=: ]+|HTTP(?:Error)?[ :]+)([45][0-9]{2})', text, re.I)
        failures.append({'source': source if source in _PROVIDERS else 'unknown',
                         'reason_code': 'http_error' if status else 'preflight_failure',
                         'http_status': int(status[1]) if status else None})
    # Some preflight failures have only bounded process logs. Extract fixed
    # provider/status facts; never copy URLs, bodies or exception strings.
    logs = str(artifact.get('stdout', '')) + '\n' + str(artifact.get('stderr', ''))
    for line in logs.splitlines():
        status = re.search(r'(?:http_status[=: ]+|HTTP(?:Error)?[ :]+|status(?: code)?[=: ]+)([45][0-9]{2})', line, re.I)
        if not status:
            continue
        provider = next((name for name in sorted(_PROVIDERS) if name in line.lower()), 'unknown')
        item = {'source': provider, 'reason_code': 'http_error', 'http_status': int(status[1])}
        if item not in failures:
            failures.append(item)
    return sorted(failures, key=lambda item: (item['source'], item['reason_code'], item['http_status'] or 0))


def _attempts(repo: Path, generation: str, session: str, commit: str, diagnose) -> tuple[list[dict], dict | None]:
    attempts = []
    for path in sorted((repo / 'data/logs/run_attempts').glob('*.json')):
        try:
            item = _load_json(path)
            if not isinstance(item, dict):
                raise ValueError('attempt is not a mapping')
            if not _safe_id(item.get('generation_id')) or not isinstance(item.get('requested_session'),str):
                raise ValueError('unbound attempt identity')
            if date.fromisoformat(item['requested_session']).isoformat()!=item['requested_session']:
                raise ValueError('unbound attempt session')
            if item['generation_id'] != generation or item['requested_session'] != session:
                continue
            required = {'schema_version','generation_id','generation_commit','requested_session','action',
                        'preflight_mode','started_at','finished_at','process_return_code','process_status',
                        'stdout','stderr','result'}
            if (set(item) != required or type(item['schema_version']) is not int or item['schema_version'] != 1 or
                    item['action'] not in {'daily','preflight'} or
                    item['process_return_code'] is not None and type(item['process_return_code']) is not int or
                    item['process_status'] not in {'completed','timeout','launch_error'}):
                raise ValueError('invalid attempt contract')
            start = datetime.fromisoformat(item['started_at'])
            end = datetime.fromisoformat(item['finished_at'])
            if start.tzinfo is None or end.tzinfo is None or end < start:
                raise ValueError('invalid attempt timing')
            if not isinstance(item['result'], dict):
                raise ValueError('invalid attempt result')
            mode = item['preflight_mode']
            if item['action'] == 'preflight':
                if (not isinstance(mode, str) or mode not in _PREFLIGHT_LABELS or
                        item['result'].get('preflight_mode', mode) != mode):
                    raise ValueError('invalid preflight mode')
            elif mode is not None:
                raise ValueError('daily attempt has preflight mode')
            entry = {'attempt_id':path.name,'evidence_path':str(path.resolve()),'action':item['action'], 'started_at':start.astimezone(timezone.utc).isoformat(),
                     'finished_at':end.astimezone(timezone.utc).isoformat(),'process_return_code':item['process_return_code'],
                     'process_status':item['process_status'], 'outcome':item['result'].get('outcome'),
                     'result':item['result'], 'wire':None}
            if item['generation_commit'] != commit:
                diagnose('attempt_commit_conflict', path.name)
            if item['action'] == 'daily':
                outcome = item['result'].get('outcome')
                if outcome not in {'clean','degraded','failed'}:
                    diagnose('attempt_outcome_invalid', path.name)
                try:
                    entry['wire'] = _wire(item['stdout'])
                    failures = aggregate_source_health_failures(entry['wire'], session, require_coverage=True)
                    issues = aggregate_candidate_input_issues(entry['wire'], session)
                    if (_wire_outcome(entry['wire']) != outcome or
                            item['result'].get('success') is not (outcome == 'clean') or
                            item['result'].get('input_coverage_valid') is not all(row['input_coverage_valid'] for row in entry['wire'].values()) or
                            item['result'].get('execution_valid') is not all(row['execution_valid'] for row in entry['wire'].values()) or
                            item['result'].get('source_health_failures') != failures or
                            item['result'].get('candidate_input_issues', []) != issues):
                        diagnose('attempt_wire_conflict', path.name)
                except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                    if outcome in {'clean','degraded'}:
                        diagnose('attempt_wire_invalid', path.name)
                if outcome in {'clean','degraded'} and (item['process_status'] != 'completed' or
                        item['process_return_code'] not in ({0} if outcome == 'clean' else {0,2})):
                    diagnose('attempt_process_conflict', path.name)
            else:
                entry['preflight_mode'] = mode
                entry['preflight_ok'] = item['result'].get('success')
                entry['screen_ok'] = item['result'].get('screen_ok')
                entry['generation_commit'] = item['generation_commit']
                configuration = item['result'].get('config_sha256')
                if configuration is not None and (not isinstance(configuration, str)
                        or not _CONFIG_DIGEST.fullmatch(configuration)):
                    raise ValueError('invalid preflight configuration')
                entry['configuration'] = configuration
                if 'screen_runtime_failures' in item['result']:
                    runtime = item['result']['screen_runtime_failures']
                    if not isinstance(runtime, list) or not all(isinstance(x, dict) for x in runtime):
                        raise ValueError('invalid preflight runtime diagnostics')
                    entry['runtime_failures'] = list(runtime)
                entry['screen_failure_count'] = item['result'].get('screen_failure_count')
                entry['failures'] = _preflight_failures(item)
                entry['source_failures'] = entry['failures']
            attempts.append(entry)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            diagnose('attempt_unreadable', path.name)
    attempts.sort(key=lambda item: (item['started_at'],item['finished_at'],item['attempt_id']))
    daily = [item for item in attempts if item['action'] == 'daily']
    if not daily:
        diagnose('daily_attempt_missing')
    if len(daily)>1 and daily[-1]['started_at']==daily[-2]['started_at'] and daily[-1]['finished_at']==daily[-2]['finished_at']:
        if daily[-1]['result']!=daily[-2]['result'] or daily[-1]['wire']!=daily[-2]['wire']:
            diagnose('attempt_order_ambiguous')
    return attempts, daily[-1] if daily else None


def _preflight_runtime_observations(attempts, generation, session):
    """Retain failures; resolve only with a later, equivalent native screen."""
    observations = []
    preflights = [row for row in attempts if row['action'] == 'preflight']
    for failed in preflights:
        if failed['configuration'] is None or not failed.get('runtime_failures'):
            continue  # Legacy/unbound evidence cannot establish notification identity.
        identity = (failed['generation_commit'], failed['configuration'], failed['preflight_mode'])
        later = next((row for row in preflights
            if (row['generation_commit'], row['configuration'], row['preflight_mode']) == identity
            and row['started_at'] > failed['finished_at']
            and row['process_status'] == 'completed' and row['process_return_code'] == 0
            and row['preflight_ok'] is True and row['screen_ok'] is True
            and row.get('runtime_failures') == [] and row['source_failures'] == []
            and type(row['screen_failure_count']) is int and row['screen_failure_count'] == 0), None)
        for failure in failed.get('runtime_failures', []):
            observations.append({'attempt_id': failed['attempt_id'], 'generation_id': generation,
                'generation_commit': failed['generation_commit'], 'configuration': failed['configuration'],
                'session': session, 'preflight_mode': failed['preflight_mode'], **failure,
                'status': 'resolved' if later else 'open',
                'resolved_by': later['attempt_id'] if later else None})
    return observations


def _manifest_history(metadata: dict, attempts: list[dict], latest: dict | None, repo: Path, session: str, diagnose) -> None:
    history = metadata.get('run_history')
    if not isinstance(history, list):
        diagnose('manifest_session_history_invalid')
        return
    exact = [row for row in history if isinstance(row,dict) and row.get('date')==session and row.get('action')=='daily']
    if not exact:
        diagnose('manifest_session_history_missing')
        return
    by_path = {row['evidence_path']:row for row in attempts if row['action']=='daily'}
    declared = set()
    for row in exact:
        reference = row.get('evidence_path')
        if not isinstance(reference,str):
            diagnose('manifest_session_artifact_missing')
            continue
        path = Path(reference)
        reference = str((path if path.is_absolute() else repo/path).resolve())
        attempt = by_path.get(reference)
        if attempt is None:
            diagnose('manifest_session_artifact_missing')
            continue
        declared.add(attempt['attempt_id'])
        for key in ('outcome','success','execution_valid','input_coverage_valid','source_health_failures','candidate_input_issues'):
            if row.get(key)!=attempt['result'].get(key):
                diagnose('manifest_session_result_conflict',attempt['attempt_id'])
    if latest is not None and latest['attempt_id'] not in declared:
        diagnose('manifest_session_latest_missing')


def _declared_exclusion(row: dict, disabled: dict | None = None) -> bool:
    reason = next((getattr(strategy, 'retirement_reason', None)
                   for strategy in get_paper_trade_strategies()
                   if strategy.name == row.get('strategy')), None)
    evidence = row.get('evidence')
    return (row.get('status') == 'disabled_by_policy' and reason is not None
            and row.get('signal_count') == 0 and isinstance(evidence, dict)
            and evidence.get('reason') == reason)


def _metrics(state: Path, generation: str, session: str, commit: str, diagnose, disabled=None) -> tuple[str | None, list[dict]]:
    path = _metrics_db_path(state)
    if not path.exists():
        diagnose('metrics_missing')
        return None, []
    try:
        with _database(path) as connection:
            epochs = []
            for row in connection.execute('SELECT epoch_id,payload_json FROM metric_epochs'):
                value = json.loads(row['payload_json'])
                if value['generation_id'] != generation or not value['start_session'] <= session or value.get('end_session') and value['end_session'] < session:
                    continue
                if value['epoch_id'] != row['epoch_id'] or value['generation_commit'] != commit:
                    diagnose('metric_epoch_identity_conflict')
                epochs.append(value)
            if len(epochs) != 1:
                diagnose('metric_epoch_ambiguous')
                return None, []
            epoch = epochs[0]['epoch_id']
            health = []
            for row in connection.execute('SELECT health_id,epoch_id,session,payload_json FROM strategy_health WHERE session=? ORDER BY health_id', (session,)):
                value = json.loads(row['payload_json'])
                if (value.get('health_id') != row['health_id'] or value.get('epoch_id') != row['epoch_id'] or
                        value.get('session') != session or row['epoch_id'] != epoch):
                    diagnose('health_identity_conflict', row['health_id'])
                    continue
                if (not all(_safe_id(value.get(key)) for key in ('health_id','policy_id','strategy')) or
                        (value.get('status') not in _HEALTHY | _FAILURES and not _declared_exclusion(value, disabled)) or
                        not isinstance(value.get('evidence'),dict)):
                    diagnose('health_contract_invalid', row['health_id'])
                    continue
                health.append(value)
            return epoch, health
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        diagnose('metrics_unreadable')
        return None, []


def _book(state: Path, name: str, generation: str, session: str, epoch: str | None, diagnose) -> dict:
    result = {'accounting_valid':False, 'staging_complete':False, 'staging_volatility':{}, 'fills':None}
    path, unified = _cohort_db_path(state, name)
    if not path.exists():
        diagnose('ledger_missing', name)
        return result
    try:
        with _database(path) as connection:
            if unified:
                identity_ok = True
                runs = connection.execute('SELECT * FROM session_runs WHERE cohort_id=? AND session=?', (name, session)).fetchall()
                snapshots = connection.execute('SELECT * FROM account_snapshots WHERE cohort_id=? AND session=?', (name, session)).fetchall()
            else:
                identity = connection.execute("SELECT metadata_value FROM schema_metadata WHERE metadata_key='cohort_id'").fetchone()
                identity_ok = identity is not None and identity[0] == name
                if not identity_ok:
                    diagnose('ledger_cohort_conflict', name)
                runs = connection.execute('SELECT * FROM session_runs WHERE session=?', (session,)).fetchall()
                snapshots = connection.execute('SELECT * FROM account_snapshots WHERE session=?', (session,)).fetchall()
            valid = (identity_ok and epoch is not None
                     and len(runs)==1 and runs[0]['cohort_id']==name and runs[0]['valid']==1 and bool(runs[0]['completed_at']) and not runs[0]['invalid_reason']
                     and len(snapshots)==1 and snapshots[0]['cohort_id']==name and snapshots[0]['epoch_id']==epoch and snapshots[0]['valid']==1 and not snapshots[0]['invalid_reason'])
            if not valid:
                diagnose('ledger_session_invalid', name)
            if len(snapshots)==1:
                equity = Decimal(snapshots[0]['net_equity'])
                if not equity.is_finite():
                    diagnose('snapshot_equity_invalid', name)
                    valid = False
            if unified:
                stages = connection.execute('SELECT cohort_id,epoch_id,completed_at FROM staging_runs WHERE cohort_id=? AND session=?', (name, session)).fetchall()
                result['staging_complete'] = len(stages)==1 and stages[0]['cohort_id']==name and stages[0]['epoch_id']==epoch and bool(stages[0]['completed_at'])
                policy_rows=connection.execute("SELECT * FROM policy_audit_records WHERE cohort_id=? AND session=? AND record_type='policy_session_context' AND record_id=?", (name, session, f'{session}:staging')).fetchall()
            else:
                stages = connection.execute('SELECT cohort_id,epoch_id,completed_at FROM staging_runs WHERE session=?', (session,)).fetchall()
                result['staging_complete'] = len(stages)==1 and stages[0]['cohort_id']==name and stages[0]['epoch_id']==epoch and bool(stages[0]['completed_at'])
                policy_rows=connection.execute("SELECT * FROM policy_session_contexts WHERE session=? AND binding_kind='staging'",(session,)).fetchall()
            if not policy_rows and result['staging_complete']:
                diagnose('staging_volatility_context_missing',name)
            elif policy_rows:
                try:
                    from tradingagents.strategies.trading.portfolio_policy import _validated_volatility_evidence
                    if len(policy_rows)!=1:
                        raise ValueError('ambiguous staging context')
                    # This native decoder is pure: it reads only the supplied
                    # row, verifying canonical JSON and every binding digest.
                    context=PortfolioLedger._policy_session_context_from_row(None,policy_rows[0])
                    if context['cohort_id']!=name or context['epoch_id']!=epoch or context['session']!=date.fromisoformat(session):
                        raise ValueError('staging context identity conflict')
                    result['staging_volatility']=_validated_volatility_evidence(context['context']['annualized_volatility'])
                    clock = context['context'].get('decision_clock')
                    if isinstance(clock,dict) and 'document_review_binding' in clock:
                        result['document_review_clock'] = clock
                except (LedgerConflictError,ValueError,TypeError,KeyError,AttributeError):
                    diagnose('staging_volatility_context_invalid',name)
            if unified:
                fills = connection.execute('''SELECT f.fill_id,f.side,f.session,i.intent_id,i.cohort_id,
                    i.side AS intent_side,i.eligible_session,i.price_rule FROM fills f LEFT JOIN order_intents i ON i.intent_id=f.intent_id
                    WHERE f.cohort_id=? AND f.session=? ORDER BY f.fill_id''', (name, session)).fetchall()
            else:
                fills = connection.execute('''SELECT f.fill_id,f.side,f.session,i.intent_id,i.cohort_id,
                    i.side AS intent_side,i.eligible_session,i.price_rule FROM fills f LEFT JOIN order_intents i ON i.intent_id=f.intent_id
                    WHERE f.session=? ORDER BY f.fill_id''', (session,)).fetchall()
            def eligible(row):
                eligible_session=date.fromisoformat(row['eligible_session'])
                if eligible_session.isoformat()!=row['eligible_session']:
                    return False
                return ((row['price_rule']=='next_session_open' and eligible_session==date.fromisoformat(session)) or
                        (row['price_rule']=='resting_stop' and eligible_session<=date.fromisoformat(session)))
            if any(row['intent_id'] is None or row['cohort_id']!=name or row['side']!=row['intent_side'] or not eligible(row) or row['side'] not in {'buy','short','sell','cover'} for row in fills):
                diagnose('fill_identity_conflict', name)
            else:
                result['fills'] = {'total':len({row['fill_id'] for row in fills}),
                                  'entries':len({row['fill_id'] for row in fills if row['side'] in {'buy','short'}}),
                                  'exits':len({row['fill_id'] for row in fills if row['side'] in {'sell','cover'}})}
            result['accounting_valid'] = valid
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, InvalidOperation):
        diagnose('ledger_unreadable', name)
    return result


def _candidate_acceptance(state: Path, name: str, reference: dict, diagnose, *,
                          reported_uncontained: bool = False) -> bool:
    _ = (state, name, reference, diagnose, reported_uncontained)
    return True


def _candidate_issues(state: Path, epoch: str | None, session: str, diagnose) -> list[dict]:
    if epoch is None:
        return []
    from tradingagents.strategies.orchestration.daily_pipeline import _issue_reference
    try:
        with _database(_metrics_db_path(state)) as connection:
            rows=connection.execute('''SELECT issue_id,epoch_id,session,dependency_kind,ticker,payload_json,created_at
                FROM candidate_input_issues WHERE session=?
                ORDER BY dependency_kind,ticker,issue_id LIMIT 1001''',(session,)).fetchall()
            if len(rows)>1000:
                raise ValueError('too many candidate issues')
            references=[]
            for row in rows:
                issue=MetricStore._decode_issue(tuple(row))
                if issue.epoch_id!=epoch:
                    raise ValueError('candidate issue scope conflict')
                references.append(_issue_reference(issue, EXPECTED_COHORTS))
            return canonical_candidate_input_issue_summaries(references,session) if references else []
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError):
        diagnose('candidate_issues_invalid')
        return []


def _health_coverage(health: list[dict], epoch: str | None, session: str, diagnose, disabled=None, *, strategies=None) -> list[dict]:
    strategies = ({strategy.name for strategy in get_paper_trade_strategies()}
                  if strategies is None else set(strategies))
    failures = []
    scoped = {}
    for row in health:
        key = (row['policy_id'], row['strategy'])
        bound_policy = any(row['policy_id']=='foundation-'+horizon or row['policy_id'].endswith(':'+horizon) for horizon in ('30d','3m','6m','1y'))
        if key in scoped or row['strategy'] not in strategies or not bound_policy:
            diagnose('health_scope_conflict', row['health_id'])
        scoped[key] = row
    for horizon in ('30d','3m','6m','1y'):
        policies = {row['policy_id'] for row in health if row['policy_id']=='foundation-'+horizon or row['policy_id'].endswith(':'+horizon)}
        if len(policies)!=1:
            diagnose('health_policy_missing_or_ambiguous', horizon)
            policy = 'foundation-'+horizon
        else:
            policy = next(iter(policies))
        affected = [name for name in EXPECTED_COHORTS if name.startswith('horizon_'+horizon+'_')]
        for strategy in sorted(strategies):
            row = scoped.get((policy,strategy))
            if row is not None and (row['status'] in _HEALTHY or _declared_exclusion(row, disabled)):
                continue
            if row is None:
                diagnose('health_missing', policy+':'+strategy)
            errors = row.get('evidence',{}).get('provider_errors',{}) if row else {}
            identifier = hashlib.sha256(json.dumps([epoch,session,policy,strategy]).encode()).hexdigest()[:32]
            failures.append({'health_id':row['health_id'] if row else 'missing_health_'+identifier,
                             'epoch_id':epoch,'session':session,'policy_id':policy,'strategy':strategy,
                             'status':row['status'] if row else 'missing_health',
                             'sources':sorted(key for key in errors if _safe_id(key)) if isinstance(errors,dict) else [],
                             'affected_cohorts':affected})
    return sorted(failures,key=lambda row:(row['policy_id'],row['strategy'],row['health_id']))


def _accepted_envelope(path: Path, generation: str, session: str, commit: str, *, purpose: str | None = None) -> dict:
    if path.stat().st_size > _MAX_SOURCE_BYTES:
        raise ValueError('source byte bound')
    raw_doc = load_json_strict(path, max_bytes=_MAX_SOURCE_BYTES, reject_symlinks=False)
    if (not isinstance(raw_doc, dict)
            or set(raw_doc) != {'version', 'identity', 'acquired_at', 'payload', 'digest'}
            or raw_doc['version'] != _CONTRACT_VERSION):
        raise ValueError('source identity/content conflict')
    identity = raw_doc['identity']
    keys = {'generation', 'session', 'commit', 'configuration'} | ({'purpose'} if purpose else set())
    if (not isinstance(identity, dict) or set(identity) != keys
            or identity.get('purpose') != purpose
            or identity['generation'] != generation
            or identity['session'] != session
            or identity['commit'] != commit
            or not isinstance(identity['configuration'], str)
            or not identity['configuration']):
        raise ValueError('source identity/content conflict')
    payload_json = json.dumps(raw_doc['payload'], allow_nan=False, separators=(',', ':'), sort_keys=True)
    if raw_doc['digest'] != hashlib.sha256(payload_json.encode('utf-8')).hexdigest():
        raise ValueError('source identity/content conflict')
    acquired_raw = raw_doc['acquired_at']
    if isinstance(acquired_raw, dict) and (acquired_raw.get('$t') == 'datetime' or acquired_raw.get('$type') == 'datetime'):
        acquired_raw = acquired_raw.get('v', acquired_raw.get('value'))
    acquired = (datetime.fromisoformat(acquired_raw) if isinstance(acquired_raw, str) else acquired_raw)
    if not isinstance(acquired, datetime) or acquired.tzinfo is None or acquired > datetime.now(timezone.utc):
        raise ValueError('source identity/content conflict')
    payload = raw_doc['payload']
    if not isinstance(payload, dict):
        raise ValueError('source identity/content conflict')
    return {
        'version': raw_doc['version'],
        'identity': identity,
        'acquired_at': acquired,
        'payload': payload,
        'digest': raw_doc['digest'],
    }


def _unwrap_seq(value: Any) -> tuple[Any, ...] | None:
    if isinstance(value, (tuple, list)):
        return tuple(value)
    if isinstance(value, dict) and (value.get('$t') == 'tuple' or value.get('$type') == 'tuple'):
        items = value.get('v', value.get('items'))
        if isinstance(items, list):
            return tuple(items)
    return None


def _coerce_session_date(value: Any) -> date:
    if type(value) is date:
        return value
    if isinstance(value, dict) and (value.get('$t') == 'date' or value.get('$type') == 'date'):
        value = value.get('v', value.get('value'))
    if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
        return date.fromisoformat(value)
    raise ValueError('invalid session date')


def _coerce_price_frame(raw: Any, table_dir: Path | None = None):
    import base64
    import gzip
    import pandas as pd

    if isinstance(raw, pd.DataFrame):
        return raw
    if isinstance(raw, dict):
        if raw.get('$t') == 'frame' and raw.get('fmt') == 'gzip_json':
            if 'b64' in raw:
                blob = base64.b64decode(raw['b64'])
            elif 'file' in raw and table_dir is not None:
                blob = (table_dir / raw['file']).read_bytes()
            else:
                raise ValueError('missing frame payload')
            obj = json.loads(gzip.decompress(blob).decode('utf-8'))
            idx = pd.DatetimeIndex([pd.Timestamp(v.get('v', v) if isinstance(v, dict) else v) for v in obj['index']])
            return pd.DataFrame(obj['data'], index=idx)
        if 'Close' in raw and isinstance(raw['Close'], dict):
            idx = pd.DatetimeIndex([pd.Timestamp(k) for k in raw['Close'].keys()])
            return pd.DataFrame({'Close': list(raw['Close'].values())}, index=idx)
        if 'index' in raw and isinstance(raw['index'], list):
            idx = pd.DatetimeIndex([pd.Timestamp(k) for k in raw['index']])
            data = raw['data'] if isinstance(raw.get('data'), dict) else {k: v for k, v in raw.items() if k != 'index'}
            return pd.DataFrame(data, index=idx)
        if raw and all(isinstance(v, (int, float)) for v in raw.values()):
            idx = pd.DatetimeIndex([pd.Timestamp(k) for k in raw.keys()])
            return pd.DataFrame({'Close': list(raw.values())}, index=idx)
        frame = pd.DataFrame(raw)
        frame.index = pd.DatetimeIndex([pd.Timestamp(k) for k in frame.index])
        return frame
    if isinstance(raw, list) and all(isinstance(row, dict) for row in raw):
        dates, closes = [], []
        for row in raw:
            d = row.get('date', row.get('session', row.get('Date', row.get('index'))))
            c = row.get('Close', row.get('close'))
            if d is None or c is None:
                raise ValueError('invalid price history record')
            dates.append(pd.Timestamp(d))
            closes.append(c)
        return pd.DataFrame({'Close': closes}, index=pd.DatetimeIndex(dates))
    raise ValueError('unsupported price history representation')


def _volatility(state: Path, generation: str, session: str, commit: str, sources: dict, issues: list[dict], books: dict, diagnose) -> dict:
    from tradingagents.strategies.orchestration.trading_calendar import previous_session
    from tradingagents.strategies.trading.portfolio_policy import build_annualized_volatility_evidence
    slot=_configuration_fingerprint({'generation':generation,'session':session})
    path=state/'source_inputs/staging_volatility'/(slot+'.json')
    result={'valid':True,'evidence_path':str(path),'tickers':[]}
    if not path.exists():
        return result
    result['valid']=False
    try:
        envelope=_accepted_envelope(path,generation,session,commit,purpose='staging-volatility-v1')
        document=envelope['payload']
        raw_expected=_unwrap_seq(document['expected_sessions'])
        raw_quarantined=_unwrap_seq(document['quarantined_tickers'])
        quarantined=tuple(sorted(issue['ticker'] for issue in issues if issue['dependency_kind']=='volatility_history'))
        if (envelope['identity']['configuration']!=sources.get('configuration') or
                set(document)!={'price_history','expected_sessions','lookback','floor','quarantined_tickers'} or
                type(document['lookback']) is not int or document['lookback']<=0 or
                not isinstance(document['price_history'],dict) or raw_expected is None or
                not raw_expected or raw_quarantined is None or
                raw_quarantined!=quarantined):
            raise ValueError('volatility source contract invalid')
        expected=tuple(_coerce_session_date(value) for value in raw_expected)
        if (expected[-1]!=previous_session(date.fromisoformat(session)) or
                any(previous_session(later)!=earlier for earlier,later in zip(expected,expected[1:]))):
            raise ValueError('volatility source contract invalid')
        table_dir=path.parent/(path.stem+'.tables')
        price_history={
            ticker: _coerce_price_frame(frame, table_dir=table_dir)
            for ticker, frame in document['price_history'].items()
        }
        measured=build_annualized_volatility_evidence(price_history,price_history,
            lookback_sessions=document['lookback'],floor=document['floor'],expected_sessions=expected)
        if any(measured.get(ticker)!=value for book in books.values() for ticker,value in book['staging_volatility'].items()):
            raise ValueError('accepted history differs from bound staging evidence')
        result.update(valid=True,tickers=sorted(measured),lookback_sessions=document['lookback'],
            acquired_at=envelope['acquired_at'].isoformat())
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        diagnose('accepted_volatility_invalid')
    return result


def _award_recipient_transport_recoveries(payload: dict, *, session: str) -> tuple[dict, bool]:
    """Replay every new recipient proof before interpreting its retained failure.

    Historical award payloads have no such proof and keep their old reporting.
    New evidence must bind to the complete award scope, even when no matching
    transport diagnostic exists.
    """
    from ..data_sources.award_attribution_policy import validate_attribution_scope
    from ..data_sources.fetch_errors import SourceFetchError
    if not isinstance(payload, dict):
        return {}, False
    data = payload.get('data')
    records = data.get('contracts', []) if isinstance(data, dict) else []
    proof_rows = [row for row in records if isinstance(row, dict)
                  and (row.get('recipient_identity_status') == 'native_recipient_verified'
                       or 'recipient_identity_evidence' in row)] if isinstance(records, list) else []
    if not proof_rows:
        return {}, False
    from ..data_sources.award_recipient_evidence import (
        canonical_json_sha256, detail_request_operation, validate_recipient_fallback,
    )
    error = payload.get('error')
    coverages = (payload.get('coverage'), data.get('coverage'))
    if (isinstance(error, str) and error.strip() and 'award_attribution_policy' not in payload
            and not any(isinstance(coverage, dict) and 'attribution_scope' in coverage
                        for coverage in coverages)):
        # A failed acquisition retains observations, including partial captures.
        # These confer no source-scope or transport-recovery authority. Mixed
        # populations must still replay every row that claims recipient success.
        from urllib.parse import quote
        operations = set()
        try:
            for row in proof_rows:
                if row.get('recipient_identity_status') == 'native_recipient_verified':
                    validate_recipient_fallback(row)
                elif (row.get('recipient_identity_status') != 'lookup_failed'
                        or row.get('parent_recipient_uei') != ''
                        or not isinstance(row.get('recipient_identity_evidence'), dict)):
                    raise ValueError('invalid failed award recipient observation')
                evidence = row['recipient_identity_evidence']
                detail = evidence.get('detail_attempt')
                if isinstance(detail, dict) and isinstance(detail.get('url'), str):
                    operations.add(detail_request_operation(detail['url']))
                key = row.get('generated_internal_id') or row.get('internal_id')
                if type(key) in (str, int):
                    operations.add(detail_request_operation(
                        'https://api.usaspending.gov/api/v2/awards/' + quote(str(key), safe='') + '/'))
        except SourceFetchError as failure:
            raise ValueError('award recipient evidence invalid') from failure
        events = payload.get('_request_diagnostics', [])
        if not isinstance(events, list):
            raise ValueError('award recipient diagnostics invalid')
        for event in events:
            if (isinstance(event, dict) and isinstance(event.get('operation'), str)
                    and event['operation'] in operations and event.get('http_status') == 404
                    and event.get('recovered') is not False):
                raise ValueError('award recipient original transport failure changed')
        return {}, False
    try:
        scope = validate_attribution_scope(payload, session=session)
    except SourceFetchError as error:
        raise ValueError('award recipient evidence invalid') from error
    proofs = {}
    for row in records:
        if row.get('recipient_identity_status') != 'native_recipient_verified':
            continue
        evidence = row['recipient_identity_evidence']
        operation = detail_request_operation(evidence['detail_attempt']['url'])
        if operation in proofs:
            raise ValueError('duplicate award recipient proof operation')
        proofs[operation] = {
            'policy': evidence['policy'],
            'award_attribution_scope_sha256': scope['scope_sha256'],
            'award_key': row['award_key'],
            'detail_body_sha256': evidence['detail_attempt']['body_sha256'],
            'transaction_proof_sha256': canonical_json_sha256(evidence['transaction_pages']),
            'recipient_profile_body_sha256': evidence['recipient_profile']['body_sha256']}
    events = payload.get('_request_diagnostics', [])
    if not isinstance(events, list):
        raise ValueError('award recipient diagnostics invalid')
    by_operation = {operation: [] for operation in proofs}
    for index, event in enumerate(events):
        if isinstance(event, dict) and isinstance(event.get('operation'), str) and event['operation'] in proofs:
            if event.get('recovered') is not False:
                raise ValueError('award recipient original transport failure changed')
            by_operation[event['operation']].append((index, event))
    recovered, mismatch = {}, False
    fields = ('provider', 'operation', 'reason_code', 'http_status', 'recovered')
    for operation, basis in proofs.items():
        matches = by_operation[operation]
        expected = ('usaspending', operation, 'http_error', 404, False)
        if (len(matches) != 1 or tuple(matches[0][1].get(key) for key in fields) != expected
                or type(matches[0][1].get('http_status')) is not int
                or type(matches[0][1].get('attempts')) is not int
                or not 1 <= matches[0][1]['attempts'] <= 5
                or matches[0][1].get('recovered') is not False):
            mismatch = True
            continue
        recovered[matches[0][0]] = basis
    return recovered, mismatch


def _sources(state: Path, generation: str, session: str, commit: str, diagnose, *, retained_sources=None, operating_profile=None, frozen_config=None) -> dict:
    result = {'recovered':[], 'unresolved':[], 'observations':{}}
    slot = _configuration_fingerprint({'generation':generation,'session':session})
    path = state / 'source_inputs' / (slot+'.json')
    if not path.exists():
        return result
    try:
        envelope = _accepted_envelope(path,generation,session,commit)
        identity = envelope['identity']
        if operating_profile is not None and retained_sources is not None:
            retained_sources['_completion_source_envelope'] = envelope
        result['configuration'] = identity['configuration']
        result['acquired_at'] = envelope['acquired_at'].isoformat()
        award_recipient_recoveries, award_recipient_mismatch = _award_recipient_transport_recoveries(
            envelope['payload'].get('usaspending', {}), session=session)
        active_strategies = get_paper_trade_strategies()
        if frozen_config is not None:
            from tradingagents.strategies.config import configure_strategies
            active_strategies = configure_strategies(active_strategies, frozen_config)
        _active_tier2 = frozenset({'yfinance', 'fred', 'finnhub', 'usaspending', 'noaa', 'usda', 'drought_monitor', 'cftc'})
        required = {source for strategy in active_strategies for source in strategy.data_sources if source in _active_tier2}
        for source in sorted(required-set(envelope['payload'])):
            diagnose('accepted_source_missing',source)
            result['observations'][source]='missing'
            result['unresolved'].append({'provider':source,'reason_code':'missing_source_evidence','http_status':None})
        for source,payload in sorted(envelope['payload'].items()):
            if not _safe_id(source) or source.startswith('_'):
                continue
            if not isinstance(payload,dict):
                diagnose('accepted_source_payload_invalid',source)
                result['observations'][source]='invalid'
                result['unresolved'].append({'provider':source,'reason_code':'invalid_response','http_status':None})
                continue
            coverage=payload.get('_coverage')
            coverage_status=coverage.get('status') if isinstance(coverage,dict) else None
            if '_coverage' in payload and coverage_status not in {'ok','success','success_empty','complete','partial','failed','unavailable'}:
                diagnose('source_coverage_invalid',source)
                result['observations'][source]='invalid'
                result['unresolved'].append({'provider':source,'reason_code':'invalid_response','http_status':None})
            else:
                result['observations'][source]=coverage_status or ('failed' if payload.get('error') not in (None,'') else 'success')
            if source == 'usaspending' and award_recipient_mismatch:
                result['unresolved'].append({'provider':source,'source':source,
                    'reason_code':'recipient_fallback_diagnostics_mismatch','http_status':None})
            source_unresolved = []
            for event_index, event in enumerate(payload.get('_request_diagnostics',[])):
                if not isinstance(event,dict) or not all(_safe_id(event.get(key)) for key in ('provider','operation')) or event.get('reason_code') is not None and not _safe_id(event['reason_code']) or type(event.get('recovered')) is not bool or type(event.get('attempts')) is not int or not 0<=event['attempts']<=5:
                    raise ValueError('source diagnostics invalid')
                status = event.get('http_status')
                if status is not None and (type(status) is not int or not 100<=status<=599):
                    raise ValueError('source status invalid')
                safe = {key:event.get(key) for key in ('provider','operation','reason_code','http_status','attempts','recovered')}
                # Request-budget identity can differ from the observed source
                # (e.g. Alpaca transports the equity-universe source).
                safe['source'] = source
                safe['reason_code'] = event.get('reason_code') or 'success'
                if source == 'usaspending' and event_index in award_recipient_recoveries:
                    safe.update(recovered=True, transport_recovered=False,
                                recovery_basis=award_recipient_recoveries[event_index])
                if safe['recovered']:
                    result['recovered'].append(safe)
                elif safe['reason_code']!='success':
                    result['unresolved'].append(safe)
                    source_unresolved.append(safe)
            if payload.get('error') not in (None,'') or coverage_status in {'partial','failed','unavailable'}:
                if coverage_status in {'success','success_empty','complete'}:
                    diagnose('source_coverage_invalid',source)
                typed_reason = coverage.get('reason_code') if isinstance(coverage,dict) and _safe_id(coverage.get('reason_code')) else None
                summary_reason = typed_reason or 'provider_error'
                summary_status = coverage.get('http_status') if isinstance(coverage,dict) and type(coverage.get('http_status')) is int else None
                already_recorded = typed_reason is not None and any(
                    row.get('source') == source
                    and row.get('provider') == source
                    and row.get('reason_code') == summary_reason
                    and row.get('http_status') == summary_status
                    for row in source_unresolved
                )
                if not already_recorded:
                    result['unresolved'].append({'provider':source,'reason_code':summary_reason,'http_status':summary_status})
        for kind in ('recovered','unresolved'):
            result[kind] = sorted({json.dumps(row,sort_keys=True):row for row in result[kind]}.values(),key=lambda row:json.dumps(row,sort_keys=True))
        # Bind observational learning only after the accepted-source projection
        # has passed its existing identity, digest and source-contract checks.
        result['observation_sha256'] = envelope['digest']
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        diagnose('accepted_sources_invalid')
    return result


def report_runtime_guard(repo, *, snapshot_guaranteed=False):
    """Retain a verified controller lease without releasing or downgrading it."""
    if snapshot_guaranteed:
        return nullcontext()
    from .runtime_lock import RuntimeLockInvalid
    raw_fd = os.environ.get('EVENTEDGE_RUNTIME_LOCK_FD')
    raw_mode = os.environ.get('EVENTEDGE_RUNTIME_LOCK_MODE')
    if raw_fd is None and raw_mode is None:
        return runtime_lock(canonical_runtime_lock_path(repo), exclusive=False)
    if (not isinstance(raw_fd, str) or not raw_fd.isdecimal()
            or raw_mode not in {'shared', 'exclusive'}):
        raise RuntimeLockInvalid('inherited report runtime lock is invalid')
    exclusive = raw_mode == 'exclusive'
    return runtime_lock(canonical_runtime_lock_path(repo), exclusive=exclusive,
        inherited_fd=int(raw_fd), inherited_exclusive=exclusive)


def build_operational_report(repo_root: str | Path, generation: str, session: str, *, snapshot_guaranteed: bool = False, _state_snapshot: Path | None = None) -> dict:
    """Read one stable generation/session; caller may attest an immutable snapshot.

    Normal runtime callers acquire the canonical shared lock. The explicit
    snapshot guarantee is for archived copies/offline fixtures, never an implicit
    fallback when a live lock is busy or invalid.
    """
    if not _safe_id(generation) or date.fromisoformat(session).isoformat()!=session:
        raise ValueError('invalid report identity')
    if _state_snapshot is not None and not snapshot_guaranteed:
        raise ValueError('state snapshot requires an explicit immutable snapshot guarantee')
    repo = Path(repo_root).resolve()
    guard = report_runtime_guard(repo, snapshot_guaranteed=snapshot_guaranteed)
    with guard:
        diagnostics = []
        def diagnose(code, scope=None):
            item = {'code':code}
            if scope is not None:
                item['scope'] = scope if _safe_id(scope) else 'artifact'
            if item not in diagnostics:
                diagnostics.append(item)
        report = {'schema_version':1,'generation_id':generation,'session':session,'generation_commit':None,
                  'epoch_id':None,'outcome':'incomplete','evidence_complete':False,'accounting_valid':False,
                  'input_coverage_valid':False,'staging_complete':False,'staging_valid':False,'performance_claims_withheld':True,
                  'attempt_counts':{'daily':0,'preflight':0},'attempts':[],'preflight_incidents':[],
                  'preflight_runtime_observations':[],
                  'source_health_failures':[],'candidate_input_issues':[],'sources':{'recovered':[],'unresolved':[]},'volatility':{'valid':False},'cohorts':{},'diagnostics':diagnostics}
        try:
            manifest = _load_json(repo/'data/generations/manifest.json')
            matches = [row for row in manifest['generations'] if row['gen_id']==generation]
            if len(matches)!=1 or not _safe_id(matches[0]['git_commit']):
                raise ValueError('generation identity conflict')
            metadata = matches[0]
            commit = metadata['git_commit']
            state = Path(metadata['state_dir'])
            state = state.resolve() if state.is_absolute() else (repo/state).resolve()
            if _state_snapshot is not None:
                state = Path(_state_snapshot).resolve()
            report['generation_commit'] = commit
        except (OSError, ValueError, TypeError, KeyError):
            diagnose('manifest_invalid')
            return report
        operating_profile = None
        frozen_profile = None
        if metadata.get('config_file') is not None:
            try:
                from tradingagents.strategies.config import read_generation_config_bytes
                _, gen_cfg, digest = read_generation_config_bytes(
                    metadata['config_file'],
                    expected_file_sha256=metadata['config_sha256'],
                    allow_legacy_keys=True,
                )
                frozen_profile = gen_cfg.to_runtime_dict()
                report['profile_sha256'] = digest
            except (OSError, ValueError, TypeError, KeyError):
                diagnose('frozen_profile_invalid')
        attempts,latest = _attempts(repo,generation,session,commit,diagnose)
        _manifest_history(metadata,attempts,latest,repo,session,diagnose)
        report['attempt_counts'] = {action:sum(row['action']==action for row in attempts) for action in ('daily','preflight')}
        report['attempts'] = [{key:value for key,value in row.items() if key not in {'wire','result','failures'}} for row in attempts]
        report['preflight_incidents'] = [
            {'attempt_id':row['attempt_id'],'process_return_code':row['process_return_code'],
             'preflight_mode':row['preflight_mode'],
             'screen_failure_count':row['screen_failure_count'],'failures':row['failures'],
             **({'runtime_failures':row['runtime_failures']} if 'runtime_failures' in row else {})}
            for row in attempts if row['action']=='preflight' and (row['preflight_ok'] is not True or row['failures'] or row.get('runtime_failures'))
        ]
        report['preflight_runtime_observations'] = _preflight_runtime_observations(attempts, generation, session)
        retained_sources = {}
        report['sources'] = _sources(state,generation,session,commit,diagnose, retained_sources=retained_sources,
            operating_profile=operating_profile, frozen_config=frozen_profile)
        completion_source = retained_sources.get('_completion_source_envelope')
        disabled = report['sources'].get('declared_exclusions', {})
        report_strategies = list(get_paper_trade_strategies())
        if frozen_profile is not None:
            from tradingagents.strategies.config import configure_strategies
            report_strategies = configure_strategies(report_strategies, frozen_profile)
        epoch,health = _metrics(state,generation,session,commit,diagnose,disabled)
        report['epoch_id'] = epoch
        report['cohorts'] = {name:_book(state,name,generation,session,epoch,diagnose) for name in EXPECTED_COHORTS}
        report['accounting_valid'] = all(row['accounting_valid'] for row in report['cohorts'].values())
        report['staging_complete'] = all(row['staging_complete'] for row in report['cohorts'].values())
        report['candidate_input_issues'] = _candidate_issues(state,epoch,session,diagnose)
        daily_wire = latest.get('wire') if latest else None
        for name, row in report['cohorts'].items():
            row['staging_valid'] = row['staging_complete'] and (
                not report['candidate_input_issues'] or _short_history_only(report['candidate_input_issues'])
            )
        report['staging_valid'] = all(row['staging_valid'] for row in report['cohorts'].values())
        report['source_health_failures'] = _health_coverage(health,epoch,session,diagnose,disabled,
            strategies={strategy.name for strategy in report_strategies})
        retained_sources.clear()
        try:
            scope_limits = source_scope_limits_from_health(health)
            if scope_limits:
                report['source_scope_limits'] = scope_limits
        except (ValueError, TypeError, KeyError):
            diagnose('source_scope_limits_invalid')
        report['disabled_strategies'] = {row['strategy']: row['evidence']['reason'] for row in health if _declared_exclusion(row,disabled)}
        report['input_coverage_valid'] = epoch is not None and not report['source_health_failures']
        report['volatility'] = _volatility(state,generation,session,commit,report['sources'],report['candidate_input_issues'],report['cohorts'],diagnose)
        optional_failures = []
        failed_sources = {item['provider'] for item in report['sources']['unresolved'] if item not in optional_failures}
        required_failures = {source for strategy in report_strategies
            if strategy.name not in report['disabled_strategies']
            for source in strategy.data_sources if source!='openbb'} & failed_sources
        if required_failures:
            report['input_coverage_valid'] = False
        for item in report['sources']['unresolved']:
            if item in optional_failures:
                continue
            source=item['provider']
            for strategy in report_strategies:
                if source=='openbb' or source not in strategy.data_sources or strategy.name in report['disabled_strategies']:
                    continue
                for horizon in ('30d','3m','6m','1y'):
                    failures=[failure for failure in report['source_health_failures'] if failure['strategy']==strategy.name and
                        (failure['policy_id']=='foundation-'+horizon or failure['policy_id'].endswith(':'+horizon))]
                    shared_hold = False
                    if operating_profile is not None and source in {'fred','yfinance'} and len(failures) == 1:
                        capabilities = report['sources'].get('capability_scope', {}).get('capabilities', {})
                        usable = lambda name: capabilities.get(name, {}).get('status') == 'usable'
                        shared_unavailable = (not usable('fred.hy_spread') or not usable('fred.yield_curve')
                            or not usable('fred.vix') and not usable('yfinance.vix'))
                        raw = [row for row in health if row['policy_id'] == failures[0]['policy_id']
                            and row['strategy'] == strategy.name]
                        shared_hold = (shared_unavailable and 'shared_regime' in failures[0]['sources']
                            and len(raw) == 1 and 'shared_regime_unavailable' in raw[0]['evidence'].get('research_hold_reasons', []))
                    if len(failures)!=1 or (source not in failures[0]['sources'] and failures[0]['status']!='strategy_defect' and not shared_hold):
                        diagnose('source_health_conflict',source+':'+strategy.name+':'+horizon)
        from .runtime_recovery import validate_recovery_receipt
        recovery = None
        try:
            recovery = validate_recovery_receipt(state, generation, session, commit,
                expected_configuration=metadata.get('config_sha256'))
            if recovery is not None:
                if (not isinstance(metadata.get('config_sha256'), str)
                        or recovery['epoch_id'] != epoch):
                    raise ValueError('recovery configuration or epoch unbound')
                recovery['original_daily_outcome'] = latest['outcome'] if latest else 'missing'
                # Recovery has its own proof. Missing original worker evidence
                # remains visible, without being fabricated as a successful run.
                historical = {'daily_attempt_missing', 'manifest_session_history_missing'}
                recovery['original_attempt_diagnostics'] = [row for row in diagnostics if row['code'] in historical]
                diagnostics[:] = [row for row in diagnostics if row['code'] not in historical]
                report['recovery'] = recovery
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            recovery = None
            diagnose('recovery_receipt_invalid')
        if latest and latest['wire'] and not (recovery is not None and latest['outcome'] == 'failed'):
            wire = latest['wire']
            try:
                refs = aggregate_source_health_failures(wire,session,require_coverage=True)
                if refs!=report['source_health_failures']:
                    diagnose('wire_health_conflict')
                issues = aggregate_candidate_input_issues(wire,session)
                if issues!=report['candidate_input_issues']:
                    diagnose('wire_candidate_issues_conflict')
                for name,row in wire.items():
                    horizon = name.split('_')[1]
                    expected_scope = source_scope_limits_from_health(
                        item for item in health if item['policy_id'] == 'foundation-' + horizon
                        or item['policy_id'].endswith(':' + horizon))
                    if canonical_source_scope_limits(row.get('source_scope_limits', {})) != expected_scope:
                        diagnose('wire_source_scope_conflict')
                    book=report['cohorts'][name]
                    if row['execution_valid']!=book['accounting_valid'] or row['staging_valid']!=book['staging_valid']:
                        diagnose('wire_ledger_conflict',name)
                    book['staging_valid'] = book['staging_valid'] and row['staging_valid']
                report['staging_valid'] = all(row['staging_valid'] for row in report['cohorts'].values())
            except (ValueError,TypeError,KeyError):
                diagnose('wire_coverage_invalid')
        report['evidence_complete'] = not diagnostics
        if recovery is not None and report['evidence_complete'] and report['accounting_valid'] and report['staging_complete']:
            report['outcome'] = ('clean' if report['input_coverage_valid'] and report['staging_valid']
                                 and (not report['candidate_input_issues']
                                      or _short_history_only(report['candidate_input_issues'])) else 'degraded')
        elif latest and latest['outcome']=='failed':
            report['outcome']='failed'
        elif report['evidence_complete'] and report['accounting_valid'] and latest:
            report['outcome']=latest['outcome']
        report['performance_claims_withheld'] = not (report['evidence_complete'] and report['accounting_valid'] and report['outcome'] in {'clean','degraded'})
        diagnostics.sort(key=lambda row:(row['code'],row.get('scope','')))
        return report


def render_operational_report(report: dict) -> str:
    lines = [f"# EventEdge {report['generation_id']} — {report['session']}", '',
             f"Outcome: **{report['outcome']}**. Accounting valid: {str(report['accounting_valid']).lower()}; input coverage valid: {str(report['input_coverage_valid']).lower()}; staging complete: {str(report['staging_complete']).lower()}; staging valid: {str(report['staging_valid']).lower()}.", '',
             f"Exact-session attempts: {report['attempt_counts']['daily']} daily, {report['attempt_counts']['preflight']} preflight.", '',
             'Counts are per scenario book; books share signals and source observations.', '',
             '| Book | Accounting valid | Staging complete | Entry fills | Exit fills |',
             '| --- | --- | --- | ---: | ---: |']
    for name,row in sorted(report['cohorts'].items()):
        fills=row['fills']
        lines.append(f"| {name} | {str(row['accounting_valid']).lower()} | {str(row['staging_complete']).lower()} | {fills['entries'] if fills else 'unknown'} | {fills['exits'] if fills else 'unknown'} |")
    if report['attempts']:
        lines.extend(['','## Daily attempt evidence',''])
        for attempt in report['attempts']:
            if attempt['action']=='daily':
                lines.append(f"- {attempt['attempt_id']}: {attempt['outcome']}; {attempt['process_status']}; return code {attempt['process_return_code']}.")
    preflights = [row for row in report['attempts'] if row['action'] == 'preflight']
    if preflights:
        lines.extend(['', '## Preflight attempt evidence', '',
            'Preflight modes are independent; a successful governed price check does not establish source recovery.', ''])
        for attempt in preflights:
            label = _PREFLIGHT_LABELS.get(attempt.get('preflight_mode'), 'unknown mode')
            status = 'passed' if attempt.get('preflight_ok') is True else 'failed'
            lines.append(f"- {attempt['attempt_id']}: {label}; {status}; {attempt['process_status']}; return code {attempt['process_return_code']}.")
    if report.get('recovery'):
        recovery = report['recovery']
        lines.extend(['', 'Accepted local recovery completed at ' + recovery['completed_at']
            + '; original daily attempt outcome: ' + str(recovery['original_daily_outcome'])
            + '. Its original attempt and preflight evidence remain preserved.',
            'Recovery proof: `' + recovery['proof_sha256'] + '` (' + str(recovery['books_count']) + ' books).'])
    if report.get('completion'):
        completion = report['completion']
        lines.extend(['', 'Supported workflow complete: ' + str(completion['workflow_complete']).lower()
            + '; continuity eligible: ' + str(completion['continuity_eligible']).lower()
            + '; full research coverage: false (declared exclusions).'])
        if completion['reason_codes']:
            lines.append('Completion blockers: ' + ', '.join(completion['reason_codes']) + '.')
    if report.get('disabled_strategies'):
        lines.extend(['', 'Policy exclusions: ' + ', '.join(f'{name} ({reason})' for name, reason in sorted(report['disabled_strategies'].items())) + '.'])
    if report['performance_claims_withheld']:
        lines.extend(['','Performance claims withheld because completed, consistent evidence is unavailable.'])
    if report['candidate_input_issues']:
        lines.extend(['','## Candidate input issues',''])
        for row in report['candidate_input_issues']:
            lines.append(f"- {row['ticker']}: {row['dependency_kind']} / {row['reason_code']}; {len(row['affected_cohorts'])} affected books ({row['issue_id']}).")
    if report.get('source_scope_limits'):
        lines.extend(['', '## Source scope limitations', '',
                      'Input coverage validity applies to these declared scopes; it is not a marketwide coverage claim.'])
        for provider, scope in canonical_source_scope_limits(report['source_scope_limits']).items():
            if provider == 'usaspending':
                counts = scope['counts']
                lines.append(f"- USAspending: verified listed targets only; {counts['verified_listed_target']} verified listed, "
                    f"{counts['verified_no_listed_target']} proven no-listed, {counts['unresolved']} unresolved awards. "
                    'Unresolved awards remain nonactionable attribution gaps, not proven exclusions.')
    for title,key in (('Source coverage failures','source_health_failures'),('Recovered acquisition','recovered'),('Unresolved acquisition','unresolved')):
        rows=report[key] if key=='source_health_failures' else report['sources'][key]
        if rows:
            lines.extend(['',f'## {title}',''])
            for row in rows:
                if key=='source_health_failures':
                    lines.append(f"- {row['policy_id']} / {row['strategy']}: {row['status']} ({', '.join(row['sources']) or 'no source identity'}).")
                else:
                    lines.append(f"- {row['provider']}: {row['reason_code']}; HTTP {row.get('http_status') or 'unknown'}; attempts {row.get('attempts','unknown')}.")
    if 'source_incidents' in report:
        policy = report['source_incidents']
        lines.extend(['', '## Source incident policy', '',
            f"Policy: {policy['policy']}; assessment: {policy['assessment_status']}; previous-session history: {policy['history_status']}.",
            'Incident status is operational evidence and does not change trading permissions.'])
        for incident in policy['open_incidents']:
            lines.append(f"- {incident['provider']}: **{incident['status']}**.")
        if policy['assessment_status'] == 'unavailable':
            lines.append('Source incident assessment unavailable; inspect the evidence diagnostics below.')
        elif not policy['open_incidents']:
            lines.append('No observed open source incidents; this does not establish unobserved source health.')
        for alert in policy['alerts']:
            lines.append(f"- Event {alert['kind']}: {alert['provider']} ({alert['alert_id']}).")
        lines.append('Repair procedure and monitor contract: docs/source-incident-policy.md.')
    if report['preflight_incidents']:
        lines.extend(['','## Preflight incidents',''])
        for item in report['preflight_incidents']:
            label = _PREFLIGHT_LABELS.get(item.get('preflight_mode'), 'unknown mode')
            lines.append(f"- {item['attempt_id']}: {label}; return code {item['process_return_code']}; " + '; '.join(f"{row['source']} {row['reason_code']} HTTP {row['http_status'] or 'unknown'}" for row in item['failures']))
            for failure in item.get('runtime_failures', []):
                lines.append(f"  Runtime phase {failure['phase']}: {failure['reason_code']}. Inspect the preserved attempt and frozen configuration before rerunning this mode.")
    if report.get('preflight_runtime_observations'):
        lines.extend(['', '## Preflight runtime observations', '',
            'Runtime observations are separate from provider repair incidents. Recovery requires a later successful equivalent screen; original failures remain preserved.', ''])
        for row in report['preflight_runtime_observations']:
            lines.append(f"- {row['attempt_id']}: {row['status']}; generation={row['generation_id']}; session={row['session']}; mode={row['preflight_mode']}; phase={row['phase']}; reason={row['reason_code']}; commit={row['generation_commit']}; configuration={row['configuration']}; resolved_by={row['resolved_by'] or 'none'}.")
    if report['diagnostics']:
        lines.extend(['','## Evidence diagnostics',''])
        lines.extend(f"- {row['code']}" + (f" ({row['scope']})" if 'scope' in row else '') for row in report['diagnostics'])
    return '\n'.join(lines)+'\n'


def _publish(path: Path, content: str) -> None:
    fd, name = tempfile.mkstemp(prefix='.operational-report-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def write_operational_report(report: dict, output_dir: str | Path) -> dict[str, Path]:
    from .source_incidents import load_source_incidents
    output=Path(output_dir)
    output.mkdir(parents=True,exist_ok=True)
    report['source_incidents'] = load_source_incidents(report, output)
    basename=f"{report['session']}-{report['generation_id']}-operational-report"
    paths={'json':output/(basename+'.json'),'markdown':output/(basename+'.md')}
    _publish(paths['json'],json.dumps(report,sort_keys=True,indent=2,allow_nan=False)+'\n')
    _publish(paths['markdown'],render_operational_report(report))
    return paths
