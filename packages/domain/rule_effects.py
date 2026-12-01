"""Observed saved-assignment changes, independent of search feasibility proof."""
from .feasibility import compare_findings
from .validation import finding_observations


def observed_effect(before, after):
    def phase(validation):
        findings = validation.get('findings', [])
        return {'status': 'requirements_conflict' if findings else 'candidate_feasible',
                'findings': findings, 'diagnostics': [], 'candidate_evidence': []}
    baseline, proposed = phase(before), phase(after)
    def delta(severities):
        forward = compare_findings(baseline, proposed, severities=severities, protect_intervals=False)
        reverse = compare_findings(proposed, baseline, severities=severities, protect_intervals=False)
        complete = forward['comparison_complete'] and reverse['comparison_complete']
        return ({'clears': sum(finding['change'] == 'new' for finding in reverse['new_or_worse_findings']) if complete else 0,
                 'adds': len(forward['new_or_worse_findings'])}, forward['recited'], complete)
    mandatory, mandatory_recited, mandatory_complete = delta(('error',))
    advisory, advisory_recited, advisory_complete = delta(('warning',))
    complete = mandatory_complete and advisory_complete and all(
        (v.get('quota_report') or {}).get('complete', True) and
        not any(f.get('implementation_error') or f.get('proven') is False for f in finding_observations(v))
        for v in (before, after))
    clears, adds = (mandatory[key] + advisory[key] for key in ('clears', 'adds'))
    return {'status': 'ready' if complete else 'unresolved', 'clears': clears, 'adds': adds,
            'mandatory': mandatory, 'advisory': advisory,
            'recited': mandatory_recited + advisory_recited,
            'effect': 'adds' if adds else 'clears' if clears else 'no_change',
            'summary': (' · '.join(f'{word} {count} problem' + ('s' if count != 1 else '')
                                   for word, count in (('Adds', adds), ('Clears', clears)) if count)
                        or 'No change') if complete else 'Check incomplete'}
