"""Cohort-specific diagnostic signal eligibility from immutable observation evidence."""
from __future__ import annotations

ELIGIBILITY_FIELDS = ('journal_only', 'analysis_status', 'analysis_valid',
                      'analysis_admitted', 'non_actionable_reason', 'discovery_id')


def signal_eligibility(observation: dict | None, journal: dict | None = None) -> dict:
    """Read retained eligibility without retrospectively endorsing legacy rows."""
    signal = next((payload['signal'] for payload in (observation, journal)
                   if isinstance(payload, dict) and isinstance(payload.get('signal'), dict)), None)
    if signal is None:
        return dict(journal_only=False, analysis_status='legacy_unknown', analysis_valid=False,
                    analysis_admitted=False, non_actionable_reason='missing_eligibility_evidence', discovery_id='')
    metadata = signal.get('metadata') or {}
    required = (metadata.get('needs_llm_analysis') is True
                or metadata.get('analysis_status') in {'failed', 'unavailable'}
                or metadata.get('non_actionable_reason') == 'required_analysis_failed')
    optional = (metadata.get('analysis_type') in {'insider_activity', 'commodity_macro', 'ag_weather'}
                and metadata.get('deterministic_evidence_complete') is True)
    status = str(metadata.get('analysis_status') or ('not_required' if not required else 'unavailable'))
    return dict(journal_only=bool(signal.get('journal_only')), analysis_status=status,
                analysis_valid=(not required or optional or status == 'validated'),
                analysis_admitted=metadata.get('analysis_admitted', True) is True,
                non_actionable_reason=str(metadata.get('non_actionable_reason') or ''),
                discovery_id=str(metadata.get('discovery_id') or ''))


def is_actionable(signal: object) -> bool:
    return (getattr(signal, 'analysis_valid', False) is True
            and getattr(signal, 'analysis_admitted', False) is True
            and not getattr(signal, 'journal_only', True)
            and not getattr(signal, 'non_actionable_reason', '')
            and getattr(signal, 'direction', None) in {'long', 'short'})
