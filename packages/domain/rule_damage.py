"""Whether a stored rule or personal limit still matches the contract, and if not, whether this version knows it at all.

It says nothing about what the rota check does with a damaged one, changes no list or check, and never raises. A rota is not
submitted, approved or published beside one whose notice is `mandatory` (duty_relative.damaged_safety_rules)."""
from datetime import date
from functools import lru_cache
import json
from uuid import UUID

from pydantic import ValidationError

from packages.contracts.schemas import (ALWAYS_MANDATORY_KINDS, CONDITION_FIELDS, NEVER_OVERRIDDEN, PRIMITIVE_MODELS, RULE_DAMAGED, RULE_DAMAGED_FIX,
                                        RULE_UNREADABLE, RULE_UNREADABLE_CHECK, RULE_UNREADABLE_FIX, SCHEDULING_FACT_CATALOGUES, Condition, Conditions,
                                        PolicyDefinition, RuleAdjustmentInput, RuleLine, SchedulingFactInput, TargetOverrideInput)

from .rule_serialization import stored_definition

_MODELS = {model.model_fields['kind'].annotation.__args__[0]: model for model in PRIMITIVE_MODELS}
_ANY = '00000000-0000-4000-8000-000000000000'  # which rule it is does not matter to the answer
_UNREAD = (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError, RecursionError)
# What a rota keeps of each change to a rule, beside what was sent for it.
_KEPT = frozenset({'id', 'policy_name', 'policy_revision', 'by', 'at', 'inherited_from_publication_id'})
_CHANGES = ((RuleAdjustmentInput, _KEPT), (TargetOverrideInput, _KEPT | {'rule_fingerprints'}))
_FACT_KEYS = frozenset({'catalogue_id', 'catalogue_version', 'line', 'overtime_duty_cap', 'goal_ref', 'kind', 'person_id', 'calendar_entry_id',
                        'programme_id', 'exception_allowed', 'offer_source', 'offer_dates', 'interval'})


def damaged(record):
    return _verdict(record) is not None


def _verdict(record):
    """None: healthy. 'damaged', or what this version does not know of it (`_unknown`).

    What the app notes for itself (`_`) is no part of the rule. It goes before the judge looks, or it would hide a damage."""
    body = 'definition' if 'definition' in record else 'data'
    try:
        return _judged(json.dumps([body, stored_definition(record.get(body)), {key: record.get(key) for key in (
            'kind', 'person_id', 'calendar_entry_id', 'event_occurrence_id', 'starts_on', 'ends_on')}], default=str))
    except _UNREAD:
        return 'damaged'


@lru_cache(maxsize=8192)
def _judged(text):
    key, body, record = json.loads(text)
    record = {**record, 'id': _ANY, 'department_id': _ANY, 'name': '', 'revision': 1, 'status': 'active', key: body}
    try:
        differs = _rule_differs(record) if key == 'definition' else _fact_differs(record)
    except _UNREAD:
        differs = True
    return (_unknown(record) or 'damaged') if differs else None


def _rule_differs(record):
    from .conditions import active_rules
    from .rule_lines import _valid
    # A linked quota set is healthy; the contract refuses it only for new rules.
    stored = {key: value for key, value in record['definition'].items() if key not in ('authoring_set_id', 'authoring_replaces')}
    if _types(PolicyDefinition, stored) or _settings_differ(stored['rule'], *(stored['rule'].get('lines') or ())):
        return True
    if stored['rule']['kind'] == 'catalogue' and stored.get('workspace_id'):
        # The contract refuses a catalogue rule for one rota only; a stored one is checked in its rota like any other rule.
        UUID(stored['workspace_id'])
        stored = {**stored, 'workspace_id': None}
    if stored['rule'].get('id') == 'fair_share':
        # An exception takes the number away; the level beside "no number" says nothing.
        stored = json.loads(json.dumps(stored))
        for key, number in (pair for line in stored['rule'].get('lines') or () for pair in (line.get('numbers') or {}).items()):
            if key != 'apply' and number.get('value') is None:
                number['level'] = 'medium'
    if _values(lambda: _valid(json.dumps(stored), stored_goal=True, resolved_catalogue_line=False)):
        return True
    if stored['rule']['kind'] == 'catalogue':
        # Its numbers and conditions, through the entry they belong to; also of a rule that is switched off.
        active_rules([{**record, 'definition': {**stored, 'rule': {**stored['rule'], 'on': True}}}])
    return False


def _settings_differ(*parts):
    return bool(_setting_issues(*parts))


def _setting_issues(*parts):
    """The settings of a catalogue rule and its lines are parts of the older single rules: read by those, types and names.
    A weight stored as text counts as its number in all the app does, so its type alone is no damage; `_values` reads it."""
    return [issue for part in parts for kind, block in (part.get('settings') or {}).items() if kind in _MODELS
            for issue in _types(_MODELS[kind], {**block, 'kind': kind}) if issue['loc'] != ('weight',) or not isinstance(block['weight'], str)]


def _fact_differs(record):
    from .conditions import active_rules
    from .solver_rules import _fact_problem
    data = record['data']
    outer = {key: value for key, value in data.items() if key in SchedulingFactInput.model_fields and key not in ('kind', 'line')}
    if (_fact_problem(record) or data.keys() - _FACT_KEYS or _types(RuleLine, data['line']) or _settings_differ(data['line'])
            or _types(SchedulingFactInput, outer) or type(data.get('exception_allowed', False)) is not bool
            or _values(lambda: RuleLine.model_validate(data['line'], context={'historical': True}))):
        return True
    if record['kind'] != 'target':  # an amount of a goal is read as part of that goal
        active_rules([], context={'scheduling_facts': [record]})
    return False


def _errors(read):
    try:
        read()
        return []
    except ValidationError as error:
        return error.errors(include_url=False, include_context=False)


def _types(model, stored):
    """Types and names as they are stored. A date is stored as text; `_values` reads what it says."""
    return [issue for issue in _errors(lambda: model.model_validate_json(json.dumps(stored), strict=True, context={'historical': True}))
            if issue['type'].endswith('_type') and issue['type'] != 'date_type' or issue['type'] in ('extra_forbidden', 'literal_error')]


def _values(read):
    """Values, as the app reads what older releases stored. Advice whose measure is left out has a warning of its own."""
    return [issue for issue in _errors(read) if not (issue['type'] == 'missing' and 'balance_goal' in issue['loc'])]


def _unknown(record):
    """What of a rule or personal limit that does not match the contract this version does not know: its 'kind', its entry or
    version in the 'catalogue', or a 'field' or what stands in it. A newer version may have written it. None: only what is known is damaged."""
    from packages.contracts.rule_catalogue import catalogue_entry
    from .rule_lines import fact_catalogue_version
    try:
        policy = 'definition' in record
        body = record['definition'] if policy else record['data']
        rule = body['rule'] if policy else {'kind': 'catalogue', 'id': body['catalogue_id'], 'catalogue_version': fact_catalogue_version(body)}
        if isinstance(rule['kind'], str) and rule['kind'] not in (*_MODELS, 'catalogue'):
            return 'kind'
        if not policy and record['kind'] not in SCHEDULING_FACT_CATALOGUES:
            return 'catalogue'
        ident, version = rule.get('id'), rule.get('catalogue_version', 1)
        if rule['kind'] == 'catalogue' and isinstance(ident, str) and type(version) is int and version > 0 and catalogue_entry(ident, version) is None:
            return 'catalogue'
    except _UNREAD:
        pass  # beside a damage that hides which rule it is, a field may still be one of a newer version
    return 'field' if any(_quiet(look, record) for look in (_newer, _forbidden, _unknown_names, _unknown_values)) else None


def _quiet(look, record):
    try:
        return look(record)
    except _UNREAD:
        return False


def _newer(record):
    version = record['definition' if 'definition' in record else 'data']['schema_version']
    return type(version) is int and version > PolicyDefinition.model_fields['schema_version'].default


def _forbidden(record):
    """A field the contract does not have. Of a condition it answers as if it might also be a group: those names are known."""
    if 'definition' in record:
        parts = [(PolicyDefinition, {key: value for key, value in record['definition'].items() if key not in ('authoring_set_id', 'authoring_replaces')})]
    elif record['data'].keys() - _FACT_KEYS:
        return True
    else:
        parts = [(RuleLine, record['data']['line'])]
    known = {*Condition.model_fields, *Conditions.model_fields}
    return any(issue['type'] == 'extra_forbidden' and not (issue['loc'][-1] in known and 'conditions' in issue['loc'][:-1])
               for model, stored in parts for issue in _types(model, stored))


def _unknown_names(record):
    """The names no model holds: the numbers and settings of a line, and the fields of a condition."""
    from packages.contracts.rule_catalogue import catalogue_entry, entry_kinds
    from .rule_lines import fact_catalogue_version
    policy = 'definition' in record
    body = record['definition'] if policy else record['data']
    rule = body['rule'] if policy else {'kind': 'catalogue', 'id': body['catalogue_id'], 'catalogue_version': fact_catalogue_version(body), 'lines': [body['line']]}
    if any(field not in CONDITION_FIELDS for field in _condition_fields(body)):
        return True
    if rule['kind'] != 'catalogue':
        return False
    entry, lines = catalogue_entry(rule['id'], rule.get('catalogue_version', 1)), [line for line in rule.get('lines') or () if isinstance(line, dict)]
    return any(set(part) - set(names) for names, parts in (
        (entry['numbers'], [line.get('numbers') for line in lines]),
        (entry_kinds(entry), [part.get('settings') for part in (rule, *lines)])) for part in parts if isinstance(part, dict)) or any(
        issue['type'] == 'extra_forbidden' for issue in _setting_issues(rule, *lines))


def _unknown_values(record):
    """A choice or version this version does not have, such as another window of a limit. Nothing at all is no choice of a newer one."""
    if 'definition' in record:
        rule = record['definition']['rule']
        lines = [line for line in rule.get('lines') or () if isinstance(line, dict)]
        found = _types(PolicyDefinition, record['definition'])
    else:
        rule, lines = {}, [record['data']['line']]
        found = _types(SchedulingFactInput, {key: value for key, value in record['data'].items() if key != 'kind'})
    return any(map(_unknown_choice, found)) or any(map(_unknown_choice, _setting_issues(rule, *lines)))


def _unknown_choice(issue):
    return issue['type'] == 'literal_error' and issue['input'] is not None


def _condition_fields(part):
    """The field of every condition anywhere in it."""
    if isinstance(part, list):
        return [field for item in part for field in _condition_fields(item)]
    if not isinstance(part, dict):
        return []
    group = part.get('conditions')
    return [item['field'] for item in (group if isinstance(group, list) else ()) if isinstance(item, dict) and isinstance(item.get('field'), str)] + [
        field for item in part.values() for field in _condition_fields(item)]


def _protects(record):
    """Whether it is, or may be, a rule that protects someone."""
    from packages.contracts.rule_catalogue import catalogue_entry
    if 'definition' not in record:
        return record.get('kind') == 'protected_time'
    try:
        rule = record['definition']['rule']
        if rule['kind'] == 'catalogue':
            return bool(catalogue_entry(rule['id'], rule.get('catalogue_version', 1))['safety'])
        severity = record['definition'].get('severity', 'mandatory')
        advice = severity == 'advisory'  # one kind protects only when it is mandatory
        return severity is None or any(kind in ALWAYS_MANDATORY_KINDS or kind in NEVER_OVERRIDDEN and not advice for kind in (rule['kind'], record['kind']))
    except _UNREAD:
        return record.get('kind') in NEVER_OVERRIDDEN or record.get('kind') == 'catalogue'


def _switched_off(body):
    """A catalogue rule that is off applies to nothing. Only of one this version knows: what else a newer one says beside it, nobody can tell."""
    rule = body.get('rule')
    return isinstance(rule, dict) and rule.get('kind') == 'catalogue' and rule.get('on') is False


def _opens(record):
    """Whether the app's own sheet, where it is retired, can be drawn of it (tests/test_browser_rule_damage.py)."""
    try:
        if 'definition' not in record:
            return isinstance(record['data']['line'], dict)
        rule = record['definition']['rule']
        [date.fromisoformat(line.get('starts_on') or '2000-01-01') for line in rule.get('lines') or ()]
        return rule['kind'] != 'block_quota' or bool(rule['starts_on'] and rule['ends_on'])
    except _UNREAD:
        return False


def notices(record):
    """The notice of one stored rule or personal limit that is damaged, or that this version does not know. One switched off
    applies to nothing and has none. Nobody can say whether an unknown one protects someone, so it counts as if it did."""
    policy = 'definition' in record
    if record.get('active' if policy else 'on', True) is False or (verdict := _verdict(record)) is None:
        return []
    body = record['definition'] if policy and isinstance(record['definition'], dict) else {}
    unknown = verdict != 'damaged'
    return [{'rule_id': str(record.get('id') or ''), 'name': record.get('name'), 'status': record.get('status'), 'source_kind': 'policy' if policy else 'fact',
            'person_id': record.get('person_id'), 'workspace_id': body.get('workspace_id') if isinstance(body.get('workspace_id'), str) else None,
            'catalogue_id': None, 'line': None, 'line_id': None, 'effect': 'unreadable' if unknown else 'damaged',
            'mandatory': unknown or not _switched_off(body) and _protects(record), 'opens': not unknown and _opens(record),
            'starts_on': record.get('starts_on') and str(record['starts_on']), 'ends_on': record.get('ends_on') and str(record['ends_on']),
            'message': f'{RULE_UNREADABLE} {RULE_UNREADABLE_CHECK[verdict]}' if unknown else RULE_DAMAGED,
            'correction': RULE_UNREADABLE_FIX if unknown else RULE_DAMAGED_FIX}]


def change_notices(rota_id, adjustments, targets):
    """The changes a rota makes to rules for itself that this version cannot read, as notices of the rules they change: how
    such a rule applies in this rota nobody can say."""
    return [{'rule_id': str(row.get('policy_id') or ''), 'name': row.get('policy_name'), 'status': 'active', 'source_kind': 'policy',
             'person_id': row.get('person_id'), 'workspace_id': rota_id, 'catalogue_id': None, 'line': None, 'line_id': row.get('line_id'),
             'effect': 'unreadable', 'mandatory': True, 'opens': False, 'starts_on': None, 'ends_on': None,
             'message': f"{RULE_UNREADABLE} {RULE_UNREADABLE_CHECK['field']}", 'correction': RULE_UNREADABLE_FIX}
            for (model, kept), rows in zip(_CHANGES, (adjustments, targets), strict=True) for stored in rows or ()
            for row in [stored if isinstance(stored, dict) else {}] if _unread_change(model, kept, row)]


def _unread_change(model, kept, row):
    known = model.model_fields.keys()
    return (bool(row.keys() - known - kept) or 'policy_id' not in row or 'mode' in known and 'mode' not in row
            or any(issue['type'] == 'literal_error' for issue in _types(model, {key: row[key] for key in known & row.keys()})))
