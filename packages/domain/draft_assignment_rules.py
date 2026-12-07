"""Limits that can wait for the complete check of a saved draft assignment."""

from packages.contracts.schemas import safety_rule
from .input_manifest import digest


_DEFERRED_LIMITS = {
    'max_hours': ('hours', ('MAX_HOURS',), 'maximum'),
    'max_duties': ('maximum', ('MAX_DUTIES',), 'maximum'),
    'block_quota': ('amount', ('QUOTA_ABOVE_MAXIMUM', 'QUOTA_BELOW_MINIMUM'), 'amount'),
    'max_consecutive_days': ('maximum', ('CONSECUTIVE_DAYS',), 'maximum'),
    'max_consecutive_weekends': ('maximum', ('CONSECUTIVE_WEEKENDS',), 'maximum'),
    'travel_buffer': ('minutes', ('TRAVEL_BUFFER',), 'required_hours'),
}


def defer_draft_assignment_rule(definition, *, quota_amount=None):
    """Match an effective primitive rule and leave every zero ceiling at admission."""
    rule = definition['rule']
    kind = rule.get('kind')
    limit = _DEFERRED_LIMITS.get(kind)
    if limit is None or definition.get('severity') != 'mandatory' or safety_rule(definition):
        return False
    if kind == 'max_duties' and rule.get('group_by', 'all') not in {'all', 'weekday'}:
        return False
    if kind == 'block_quota':
        # Active rules split a range into its two bounds. The evaluated amount can round to zero.
        if rule.get('comparison') not in {'minimum', 'maximum'} or (quota_amount is not None and quota_amount <= 0):
            return False
    value = rule.get(limit[0])
    return type(value) in (int, float) and value > 0


def assignment_limit_key(finding):
    """Identify the binding limit independently of which duty witnesses its breach."""
    if finding['severity'] != 'error' or not finding.get('person_id') or not finding.get('rule_id'):
        return None
    detail = finding.get('detail') or {}
    for kind, (field, codes, measured_field) in _DEFERRED_LIMITS.items():
        if finding['code'] not in codes:
            continue
        rule = {'kind': kind, field: detail.get(measured_field), 'comparison': detail.get('comparison'),
                'group_by': detail.get('group_by', 'supervisor' if detail.get('supervisor_person_id') else 'all')}
        if defer_draft_assignment_rule({'rule': rule, 'severity': 'mandatory'}):
            return digest([finding['rule_id'], finding['person_id'], finding['code'],
                           detail.get('line'), detail.get('slot'), detail.get('count_bucket')])
    return None


def retain_assignment_edit(state, people, change_id):
    return {**state, 'assignment_edits': {**state.get('assignment_edits', {}),
                                         **{digest(person): change_id for person in people}}}


def settled_assignment_limits(previous, current):
    """Keep the edit receipt while a late breach of the same obligation still exists."""
    from .validation import finding_observations
    from .proposal_reconciliation import comparison

    state = previous.get('fix_list_state') or {}
    edits, limits = state.get('assignment_edits', {}), state.get('assignment_limits', {})
    if not edits and not limits:
        return {}
    if current.get('scope'):
        return {key: state[key] for key in ('assignment_edits', 'assignment_limits') if key in state}
    observed = {key for f in finding_observations(current) if (key := assignment_limit_key(f)) is not None}
    late = {}
    if edits and observed:
        for finding in comparison({'valid': True, **previous}, current)['new_or_worse_findings']:
            if (key := assignment_limit_key(finding)) and (change := edits.get(digest(finding['person_id']))):
                late[key] = change
    tracked = {key: late.get(key) or limits[key] for key in sorted(observed) if key in late or key in limits}
    return {'assignment_limits': tracked} if tracked else {}
