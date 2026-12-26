"""The one resolver: a catalogue rule as the old-shaped rule copies every check reads.

`expand(policy)` turns each line into one copy per slot it writes: numbers of a line that write the same old kind and
fixed settings at the same level are one copy (a run's shortest and longest run are one check); a quota's minimum,
maximum and target are three, as a range always was. A copy keeps the rule's id, carries the old kind in `kind`, the
line in `template_line = {id, line, slot}`, and is built through the old schemas, so every safety validation applies.

Most specific wins only between lines with the same where (clinics, places, duty types, days, hours) and settings
whose dates overlap: a person's line (tier 3) › a rank, programme, tag, skill, rotation or cohort line (2) › everyone
(1). The losing line's copies carry the internal condition `outranked_by` (policy-namespaced source line ids), which
`conditions.rule_holds` evaluates at the moment; a quota line a person's own line outranks leaves that person out for
the whole block, as quota lines always did. Safety entries never outrank: every matching line applies.
"""
import json
import uuid
from collections import Counter
from copy import deepcopy
from functools import lru_cache

from pydantic import ValidationError
from pydantic_core import to_jsonable_python

from packages.contracts.rule_catalogue import _MODELS, CATALOGUE_BY_ID, NUMBER_ORDER, catalogue_entry, slot_for_number as _slot
from packages.contracts.schemas import DEFAULT_QUOTA_PRORATION_BASIS, BlockQuota, NEVER_OVERRIDDEN, QUOTA_PRORATION_FIELDS, SAFETY_STRICTNESS, PolicyDefinition, RANKED_TURNS, RuleLine, _canonical_tree, safety_rule
from .conditions import FLAT_ONE, INHERITED_LEVEL, OUTRANKED, OWN_LINE, absolute_values, active_rules, and_scope_conditions, covers_throughout

LEVELS = ('off', 'low', 'medium', 'high', 'critical', 'mandatory')
# Private resolver guards retained on expanded v2 copies for idempotency and mixed-source verification.
V2_RESOLVED_GUARDS = frozenset({'_v2_source', '_v2_department_lines', '_v2_policy_delta'})
# These values change how a line is applied, not the quantity it counts.  Keeping them
# out of the measure lets the normal precedence resolver select one line's dials.
FAIR_SHARE_DIALS = frozenset({'share_adjustment', 'tolerance_percent', 'tolerance_units',
                              'weight', 'optimize_greedy', 'alternation_unit', 'sequence_starts_on'})
SCORING_DEFAULT_SOURCE = 'C2 built-in defaults (owner approved 2026-10-15)'


def read_quality_for(value):
    """Use a snapshot's sidecar read store, or a private store for this read."""
    quality = getattr(value, 'read_quality', None)
    return quality if quality is not None else {}


def older_rules(policies, *, default_actor_id=None, lineage=()):
    """The active rules in the older form, which make a department author the first catalogue: switched off, ended or not
    yet begun ones too, as each can still be opened and changed. Verified default replacement lineages stay exempt."""
    policies = list(policies)
    by_id = {p['id']: p for p in [*lineage, *policies]}

    def seeded_default(policy):
        seen = set()
        while policy['id'] not in seen:
            seen.add(policy['id'])
            if (policy.get('source') == SCORING_DEFAULT_SOURCE and default_actor_id
                    and policy.get('created_by') == default_actor_id == policy.get('approved_by')):
                return True
            definition = policy['definition']
            previous = by_id.get(definition.get('replaces_id'))
            if (policy['kind'] not in {'balance_goal', 'block_quota'} or not policy.get('approved_by')
                    or definition.get('severity') != 'advisory' or definition.get('merged_ids')
                    or not previous or previous['kind'] != policy['kind']
                    or previous.get('department_id') != policy.get('department_id')
                    or previous['definition'].get('severity') != 'advisory'):
                return False
            policy = previous
        return False

    return [p for p in policies if p.get('status') == 'active'
            and (p['kind'] != 'catalogue' or p['definition']['rule'].get('catalogue_version', 1) == 1)
            and not (p['kind'] != 'catalogue' and seeded_default(p))]


def department_catalogue_version(policies, *, default_actor_id=None, lineage=()):
    """Legacy catalogues require conversion: 1 while the department has an older rule, otherwise 2."""
    return 1 if older_rules(policies, default_actor_id=default_actor_id, lineage=lineage) else 2


def scoring_default_id(department_id, key):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'fmuc:{department_id}:scoring-default:{key}'))


def _entry(rule):
    return catalogue_entry(rule['id'], rule.get('catalogue_version', 1))


def fact_catalogue_version(data):
    return data.get('catalogue_version', 2 if catalogue_entry(data['catalogue_id'], 2) else 1)


def _fact_line_people(line, people):
    """Constrain one destination group without moving authored Count paths."""
    if not people:
        return line
    named = set(named_people(line))
    if named and named <= people:
        return line
    who = line.get('who') or {}
    if named & people:
        # Narrow required predicates in place in the tree, leaving alternatives
        # and Count positions alone. Never rewrite an optional branch.
        def narrow(node):
            if 'conditions' in node:
                children = node['conditions']
                if node.get('match', 'all') != 'all' and len(children) != 1:
                    return node
                return {**node, 'conditions': [narrow(child) for child in children]}
            if node.get('field') != 'person_ids' or node.get('op', 'any') not in ('any', 'is'):
                return node
            values = absolute_values(node)
            if values is None:
                return node
            selected = [person for person in values if person in people]
            if node.get('value') is not None:
                return {**node, 'value': {'kind': 'absolute', 'value': selected}}
            return {**node, 'values': selected}
        return {**line, 'who': narrow(who)}
    subjects = {'field': 'person_ids', 'op': 'any', 'values': sorted(people)}
    if who.get('match', 'all') == 'all' and who.get('count') != 'each':
        conditions = who.get('conditions') or []
    else:
        conditions = [who]
    # Keep narrower filters, including alternatives that do not name a person.
    # A plain audience becomes a flat scope field and leaves Count trees intact.
    return {**line, 'who': {'match': 'all', 'conditions': [subjects, *conditions]}}


def fact_policy(row):
    """The same catalogue resolver reads independently approved person/calendar data."""
    data = row.get('data') or row
    line = deepcopy(data['line'])
    subjects = [('person_ids', row.get('person_id')), ('programme_ids', data.get('programme_id'))]
    extra = [{'field': field, 'op': 'any', 'values': [value]} for field, value in subjects if value]
    if extra:
        line['who'] = {'match': 'all', 'conditions': ([line['who']] if line.get('who') else []) + extra}
    catalogue_id = data['catalogue_id']
    version = fact_catalogue_version(data)
    return {'id': row['id'], 'revision': row.get('revision', 1), 'department_id': row.get('department_id'),
            **({'_protected_interval': data['interval'], 'event_occurrence_id': row['event_occurrence_id']}
               if row.get('kind') == 'protected_time' and data.get('interval') else {}),
            **({'_current_safety_scope': True} if row.get('_current_safety_scope') else {}),
            '_v2_source': True,
            '_fact_source': True,
            **({'_fact_person_id': row['person_id']} if row.get('person_id') else {}),
            **({'_overtime_fact': True, '_overtime_request': bool(row.get('request_id')),
                '_overtime_source': data.get('offer_source'), '_overtime_dates': data.get('offer_dates')}
               if row.get('kind') == 'overtime_offer' else {}),
            'name': row.get('name') or row.get('note') or _entry({'id': catalogue_id, 'catalogue_version': version})['name'],
            'status': row.get('status', 'active'), 'active': row.get('on', True),
            'kind': 'catalogue', 'starts_on': row.get('starts_on') or line.get('starts_on'),
            'ends_on': row.get('ends_on') or line.get('ends_on'),
            'definition': {'rule': {'kind': 'catalogue', 'id': catalogue_id, 'catalogue_version': version,
                                    'on': row.get('on', True), 'settings': {}, 'lines': [line]},
                           'exception_allowed': bool(data.get('exception_allowed', False))}}


def overtime_offer_quota(fact, cap):
    """One mandatory overtime-only count over the offer's scope, independent of its permission strength."""
    policy = fact_policy(fact)
    [line] = policy['definition']['rule']['lines']
    body = {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': cap,
            'overtime': 'only', 'starts_on': policy['starts_on'], 'ends_on': policy['ends_on']}
    definition = _edited_copy({'scope': scope_of(line), 'severity': 'mandatory', 'exception_allowed': False}, body)
    return {**policy, 'id': str(uuid.uuid5(uuid.NAMESPACE_URL, f"overtime-offer-cap:{fact['id']}")),
            'kind': 'block_quota', 'name': 'Overtime offer cap', 'definition': definition,
            '_overtime_cap_fact_id': fact['id'], 'template_line': {'id': line['id'], 'line': 0, 'slot': 'max'}}


def _line_identity(line, *, person=None):
    """Canonical identity for one obligation line; values and scope, never provenance, decide equality."""
    who = line.get('who')
    if person and not who:
        who = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]}
    return json.dumps([
        _canonical_tree(who),
        _canonical_tree(line.get('where')),
        sorted(line.get('weekdays') or range(7)),
        line.get('start_time') or '00:00', line.get('end_time') or '24:00',
        line.get('starts_on'), line.get('ends_on'),
        json.dumps(line.get('settings') or {}, sort_keys=True, default=str),
        sorted((key, (float(number.get('value')) if number.get('value') is not None else None),
                number.get('level') or 'mandatory')
               for key, number in (line.get('numbers') or {}).items()),
    ], sort_keys=True, default=str)


def _carrier_lines(policy):
    rule = (policy.get('definition') or {}).get('rule') or {}
    if rule.get('kind') == 'catalogue':
        return rule.get('lines') or []
    from .rule_catalogue_migration import Kept, lines_of
    try:
        return lines_of(policy)[1]
    except (Kept, KeyError, TypeError, ValueError):
        return []


def _has_identical_person_line(policy, fact):
    person = fact.get('person_id')
    if not person:
        return False
    fact_line = deepcopy((fact.get('data') or {}).get('line') or {})
    if person not in named_people(fact_line):
        fact_line = fact_policy(fact)['definition']['rule']['lines'][0]
    return any((line.get('who') is None or person in named_people(line))
               and _line_identity(line, person=person) == _line_identity(fact_line, person=person)
               for line in _carrier_lines(policy))


def _safety_number(data):
    line = data.get('line') or {}
    entry = catalogue_entry(data.get('catalogue_id'), data.get('catalogue_version', 1))
    if not entry:
        return False
    rule = {'id': data['catalogue_id'], 'catalogue_version': data.get('catalogue_version', 1)}
    return any(_slot(entry, key, rule, line, list(line.get('numbers') or {}))['kind'] in NEVER_OVERRIDDEN
               for key in line.get('numbers') or {})


def _safety_fact(data):
    return _safety_number(data) or any(binding.get('primitive_kind') in NEVER_OVERRIDDEN
                                       for binding in ((data.get('line') or {}).get('source_bindings') or {}).values())


class RuleBindingError(ValueError):
    """An approved fact or conversion cannot be resolved against its source partition."""
    def __init__(self, source, field, message, *, kind='fact'):
        super().__init__(message)
        self.source = source
        self.kind = kind
        self.field = field


def _native_facts(policies, facts, *, match_goal_sources, strict_goal_ids=frozenset()):
    """Personal Fair-share amounts amend their exact approved goal, never create another goal."""
    policies = list(policies)
    positions = {p['id']: n for n, p in enumerate(policies)}
    source_all = {}
    source_history = set()

    for fact in facts:
        if fact.get('status', 'active') != 'active' or not fact.get('on', True):
            continue
        data = fact.get('data') or {}
        pins = data.get('line', {}).get('source_bindings') or {}
        source = next(iter(pins.values()), None)
        if (source and source.get('policy_id') in positions
                and not (fact.get('kind') == 'target' and data.get('catalogue_id') == 'fair_share')):
            source_id = source['policy_id']
            if safety_rule(policies[positions[source_id]]['definition']):
                if fact.get('_current_safety_scope') or not _has_identical_person_line(policies[positions[source_id]], fact):
                    policies.append(fact_policy(fact))
                continue
            source_history.add(source_id)
            source_all.setdefault(source_id, []).append(fact)
            continue
        goal = data.get('goal_ref')
        if fact['kind'] != 'target' or data['catalogue_id'] != 'fair_share' or not goal:
            policies.append(fact_policy(fact))
            continue
        if goal.get('slot') not in (None, 'target'):
            raise RuleBindingError(fact, 'data.goal_ref', 'The personal amount must reference the target number.')
        position = positions.get(goal['policy_id'])
        # A captured basis can coexist with live amounts approved for a later goal.
        match_captured = (match_goal_sources and fact.get('id') not in strict_goal_ids
                          and goal['policy_id'] not in strict_goal_ids)
        if position is not None:
            candidate = policies[position]
            if candidate.get('status', 'active') != 'active' or not candidate.get('active', True):
                position = None
        if match_captured and (position is None or policies[position].get('revision', 1) != goal['revision']):
            continue
        if position is None:
            raise RuleBindingError(fact, 'data.goal_ref', 'Personal Fair-share target has no active source goal')
        policy = deepcopy(policies[position])
        if policy.get('revision', 1) != goal['revision']:
            raise RuleBindingError(fact, 'data.goal_ref', 'Personal Fair-share target source revision is stale')
        d, rule = policy['definition'], policy['definition']['rule']
        number = (data['line'].get('numbers') or {}).get('target')
        if not number:
            continue
        if rule['kind'] == 'catalogue' and rule.get('id', 'fair_share') == 'fair_share':
            matches = [line for line in rule.get('lines') or []
                       if line.get('_source_identity', line['id']) == goal.get('line_id')]
            if match_captured and not matches:
                continue
            if len(matches) != 1:
                raise RuleBindingError(fact, 'data.goal_ref', 'Personal Fair-share target needs one exact source line')
            [line] = matches
            body = line.setdefault('settings', {}).setdefault('balance_goal', {})
            level = (line['numbers'].get('target') or line['numbers'].get('apply') or {}).get('level', 'medium')
        elif rule['kind'] == 'balance_goal':
            if goal.get('line_id'):
                if match_captured:
                    continue
                raise RuleBindingError(fact, 'data.goal_ref', 'Personal target reference is not its original Fair-share goal')
            body = rule
            level = d.get('strength') or 'medium'
        else:
            raise RuleBindingError(fact, 'data.goal_ref', 'Personal target reference is not its original Fair-share goal')
        if number.get('level') not in (None, level):
            raise RuleBindingError(fact, 'data.goal_ref', 'A personal Fair-share amount inherits its source goal strength')
        amounts = dict(body.get('person_amounts') or {})
        if number.get('value') is None:
            amounts.pop(fact['person_id'], None)
        else:
            amounts[fact['person_id']] = number['value']
        body['person_amounts'] = amounts
        policy['_v2_source'] = True
        policies[position] = policy
    if not source_history:
        return policies
    # A projection can arrive before its conversion binding rows. Reuse the immutable
    # fact lines under the source policy id so independent bounds are not replaced by
    # the stale legacy carrier. The binding-backed path remains authoritative when present.
    for source_id in source_history:
        position = positions[source_id]
        base = policies[position]
        all_facts = source_all[source_id]
        has_default = any(next(iter((fact.get('data') or {}).get('line', {}).get('source_bindings', {}).values()), {}).get('line_index') is None
                          for fact in all_facts)
        listed = bool((base.get('definition') or {}).get('listed_only'))
        if has_default or listed:
            policies[position] = {**base, '_v2_source_projection_only': True}
        else:
            rule = base['definition']['rule']
            named, dated = _outside_own_rows(source_id, _held_days(base, *([rule] if rule['kind'] == 'block_quota' else [])), all_facts)
            outside = named + dated
            definition = deepcopy(base['definition'])
            definition['per_person'] = []
            scope = definition['scope']
            if outside:
                existing = scope.get('conditions')
                if existing and existing.get('match', 'all') == 'all':
                    scope['conditions'] = {**existing, 'conditions': [*(existing.get('conditions') or []), *outside]}
                else:
                    scope['conditions'] = {'match': 'all', 'conditions': ([existing] if existing else []) + outside}
            policies[position] = {**base, 'definition': {**definition, 'scope': scope}}
        templates = dict(enumerate(base['definition'].get('per_person') or []))
        replacements = _projected_facts(source_id, base.get('revision', 1), base.get('name'), templates, all_facts,
                                        _rule_numbers(base, all_facts))
        policies[position + 1:position + 1] = replacements
        shift = len(replacements)
        if shift:
            positions = {key: value + shift if value > position else value for key, value in positions.items()}
    return policies


def _held_days(*rows):
    """The days [first, last) on which all of these hold: a rule, its counting block and a line of it."""
    return max(str(row.get('starts_on') or '') for row in rows), min(str(row.get('ends_on') or '\uffff') for row in rows)


def _fact_days(fact):
    line = fact['data']['line']
    return _held_days(line, (line.get('settings') or {}).get('block_quota') or {})


def _outside_own_rows(source_id, days, facts):
    """Conditions that leave the people of these personal entries out of the source rule's number on the days of their own rows:
    [by name, for those whose rows cover all of its `days`], [by those rows, for the others]."""
    spans = {}
    for fact in facts:
        if fact.get('person_id'):
            spans.setdefault(fact['person_id'], []).append(_fact_days(fact))
    whole = sorted(person for person, held in spans.items() if covers_throughout(held, *days))
    return ([{'field': 'person_ids', 'op': 'none', 'values': whole}] if whole else [],
            [{'field': OWN_LINE, 'op': 'none', 'values': [source_id]}] if len(whole) < len(spans) else [])


def _row_pin(fact):
    return next(iter(((fact.get('data') or {}).get('line') or {}).get('source_bindings', {}).values()), {})


def _rule_numbers(base, facts):
    """{(row, person): (number key, number)} for the rows of an old rule that set no number: the rule's own holds on their days, as
    in the written rule and after its conversion. A person's approved entry of the rule itself comes before the stored rule.
    A rule for its listed rows only has no number of its own: one that was cleared there later means no limit."""
    from packages.contracts.schemas import line_field
    from .rule_catalogue_migration import CATALOGUE_BY_ID, entry_of, numbers_of, row_number_key

    d = base['definition']
    field = line_field(d)
    if d['rule']['kind'] == 'catalogue' or field is None:
        return {}
    entry = CATALOGUE_BY_ID[entry_of(base)]
    numbers, _ = numbers_of(entry, d['rule'], d, field)
    key = row_number_key(entry, d['rule']['kind'], numbers, field)
    if key is None:
        return {}
    approved = {fact.get('person_id'): fact['data']['line']['numbers'].get(key) for fact in facts if _row_pin(fact).get('line_index') is None}
    rows = d.get('per_person') or []
    out = {}
    for fact in facts:
        index = _row_pin(fact).get('line_index')
        if d.get('listed_only') and index is not None and (index >= len(rows) or rows[index].get('amount') is not None):
            continue
        if index is not None and (fact['data']['line']['numbers'].get(key) or {}).get('value') is None:
            own = approved.get(fact.get('person_id')) or {}
            out[index, fact.get('person_id')] = (key, own if own.get('value') is not None else numbers[key])
    return out


def _with_rule_number(fact, rule_numbers):
    held = rule_numbers.get((_row_pin(fact).get('line_index'), fact.get('person_id')))
    if held is None:
        return fact
    key, number = held
    fact = deepcopy(fact)
    numbers = fact['data']['line']['numbers']
    numbers[key] = {**number, **{k: v for k, v in (numbers.get(key) or {}).items() if v is not None}}
    return fact


def _projected_facts(source_id, revision, name, templates, all_facts, rule_numbers):
    """Project personal destinations while conversion records are still in transit."""
    replacements = []
    all_facts = [_with_rule_number(fact, rule_numbers) for fact in all_facts]
    grouped = {}
    for fact in all_facts:
        line = (fact.get('data') or {}).get('line') or {}
        # Only identical filters can share an audience. A replacement can
        # narrow one person's eligibility while retaining the same amount.
        key = json.dumps({k: v for k, v in line.items() if k not in ('id', 'source_bindings')},
                         sort_keys=True, default=str)
        pin = next(iter(line['source_bindings'].values()))
        grouped.setdefault((pin.get('line_index'), key), []).append(fact)
    facts_for_source = []
    for group in grouped.values():
        if len(group) == 1:
            facts_for_source.extend(group)
            continue
        merged = deepcopy(group[0])
        people = {fact['person_id'] for fact in group if fact.get('person_id')}
        merged['data']['line'] = _fact_line_people(merged['data']['line'], people)
        merged['person_id'] = None
        facts_for_source.append(merged)
    own_rows = [
        fact for fact in all_facts
        if next(iter((fact.get('data') or {}).get('line', {}).get('source_bindings', {}).values()), {}).get('line_index') is not None
        and not _safety_fact(fact.get('data') or {})]
    for fact in facts_for_source:
        pin = next(iter((fact.get('data') or {}).get('line', {}).get('source_bindings', {}).values()), None)
        index = pin.get('line_index') if pin else None
        fact_for_policy = fact
        named, dated = _outside_own_rows(source_id, _fact_days(fact), own_rows) if index is None and not _safety_fact(fact.get('data') or {}) else ([], [])
        if named:
            fact_for_policy = deepcopy(fact)
            line = fact_for_policy.setdefault('data', {}).setdefault('line', {})
            who = line.get('who')
            # Exclusions constrain the entire predicate, never another branch of an authored ANY.
            if who and who.get('match', 'all') == 'all' and who.get('count') != 'each':
                line['who'] = {**who, 'conditions': [*who['conditions'], *named]}
            else:
                line['who'] = {'match': 'all', 'conditions': ([who] if who else []) + named}
        replacement = {**fact_policy(fact_for_policy), **({'_v2_base_exclusions': dated} if dated else {})}
        template = templates.get(index)
        replacement['_v2_template_line'] = {**template, 'line': index} if template is not None else None
        if held := [[person, *number] for (row, person), number in rule_numbers.items() if row == index]:
            replacement['_v2_rule_numbers'] = held
        replacements.append({**replacement, 'id': source_id, 'revision': revision,
                             'name': name or replacement.get('name')})
    return replacements


def seeded_policies(policies, rows):
    """Append immutable migration defaults to their exact policy version without rewriting it."""
    by_policy = {}
    for row in rows:
        by_policy.setdefault(row['policy_id'], []).append(row)
    result = []
    for policy in policies:
        extra = [row['line'] for row in by_policy.get(policy['id'], [])
                 if row['policy_revision'] == policy.get('revision', 1)]
        rule = policy['definition']['rule']
        if extra and rule['kind'] == 'catalogue':
            existing = {line['id'] for line in rule.get('lines', [])}
            lines = rule.get('lines', []) + [line for line in extra if line['id'] not in existing]
            policy = {**policy, 'definition': {**policy['definition'], 'rule': {**rule, 'lines': lines}}}
        result.append(policy)
    return result


def _fair_share_read_quality(read_quality, findings, policies, completed, context=None):
    """Record read-only Fair-share data quality without changing stored rows."""
    if read_quality is None:
        return
    if context is not None and context.get('_catalogue_v2_materialized'):
        # Omitted goals cannot reproduce their captured warnings from the materialized policy list.
        current = {finding['rule_id'] for finding in findings}
        materialized = {policy['id'] for policy in policies}
        previous_output = read_quality.get('_fair_share_goal_completed_ids')
        if previous_output is not None and materialized == set(previous_output):
            findings = [finding for finding in read_quality.get('_fair_share_goal_findings', ())
                        if finding['rule_id'] not in current] + findings
    policy_ids = sorted({finding['rule_id'] for finding in findings})
    read_quality['_fair_share_goal_findings'] = findings
    read_quality['_fair_share_goal_completed_ids'] = sorted({policy['id'] for policy in completed})
    read_quality['_fair_share_goal_read_quality'] = {
        'count': len(policy_ids), 'policy_ids': policy_ids,
        'message': f"{len(policy_ids)} rules stored incomplete",
    }


def _complete_fair_share_goals(policies, read_quality, context=None):
    """Complete stored Fair-share goals from their own source data, or omit them read-only."""
    # shortcut: read-time completion of balance_goal.metric for rows from maintenance's conversion; remove with the fill-only backfill
    findings = []
    completed = []

    def goal_settings(policy, line=None):
        try:
            # Malformed stored goals are reported and omitted; raw precision stays for the solver's hard guard.
            goal = fair_share_goal_settings(policy['definition']['rule'], line, stored_goal=True)
        except ValidationError as error:
            issue = error.errors(include_input=False, include_url=False)[0]
            problem = ': '.join(filter(None, ('.'.join(map(str, issue['loc'])), issue['msg'])))
            findings.append({'code': 'FAIR_SHARE_GOAL_INVALID', 'severity': 'warning', 'rule_id': policy['id'],
                'message': f"Fair-share target is invalid: {problem}; open the rule ({policy['id']})",
                'detail': {'stored_invalid': True, 'policy_id': policy['id'], 'problem': problem}})
            return None
        if goal is None:
            findings.append({'code': 'FAIR_SHARE_GOAL_INCOMPLETE', 'severity': 'warning',
                             'rule_id': policy['id'],
                             'message': f"Fair-share target has no measure; open the rule ({policy['id']})",
                             'detail': {'stored_incomplete': True, 'policy_id': policy['id']}})
        return goal

    for policy in policies:
        rule = policy.get('definition', {}).get('rule', {})
        if rule.get('kind') == 'balance_goal':
            if goal_settings(policy) is not None:
                completed.append(policy)
            continue
        if rule.get('kind') != 'catalogue' or rule.get('id') != 'fair_share':
            completed.append(policy)
            continue
        lines = []
        changed = False
        for line in rule.get('lines') or []:
            goal = goal_settings(policy, line)
            if goal is None:
                continue
            existing = (line.get('settings') or {}).get('balance_goal') or {}
            if existing.get('metric') is None:
                changed = True
                lines.append({**line, 'settings': {**(line.get('settings') or {}), 'balance_goal': goal}})
            else:
                lines.append(line)
        if lines:
            if not changed and len(lines) == len(rule.get('lines') or []):
                completed.append(policy)
            else:
                completed.append({**policy, 'definition': {**policy['definition'],
                    'rule': {**rule, 'lines': lines}}})
    _fair_share_read_quality(read_quality, findings, policies, completed, context)
    return completed


def bound_policies(policies, context=None, *, read_quality=None, match_goal_sources=False, strict_goal_ids=frozenset(),
                   for_solver=False):
    read_quality = read_quality if read_quality is not None else read_quality_for(context)
    # Older fact bodies lived directly on the row. Give every binding reader the
    # same nested view, including safety classification and replacement lineage.
    facts = (context or {}).get('scheduling_facts') or ()
    if any('data' not in row for row in facts):
        context = {**context, 'scheduling_facts': [row if 'data' in row else {**row, 'data': row} for row in facts]}
    result = _bound_policies(policies, context, match_goal_sources=match_goal_sources,
                             strict_goal_ids=strict_goal_ids, for_solver=for_solver)
    if context and not context.get('_catalogue_v2_materialized'):
        present = {p['id'] for p in result}
        for fact in context.get('scheduling_facts') or ():
            if (fact.get('status') != 'active' or not fact.get('on', True)
                    or fact['kind'] != 'overtime_offer' or fact.get('request_id')):
                continue
            cap = (fact.get('data') or {}).get('overtime_duty_cap')
            if cap is None:
                continue
            quota = overtime_offer_quota(fact, cap)
            if quota['id'] not in present:
                result.append(quota)
                present.add(quota['id'])
    if for_solver and context and context.get('source_bindings') and not context.get('_catalogue_v2_materialized'):
        # Compatibility must see even a broken reconstructed goal, before
        # ordinary read projections can omit it with a quality finding.
        return result
    from .fairness import legacy_semantics
    if context is None:
        return _complete_fair_share_goals(result, read_quality)
    if not (legacy_semantics(context) or context.get('fairness_default_window')):
        return _complete_fair_share_goals(result, read_quality, context)
    # A frozen publication may have omitted defaults. Materialize its captured or legacy defaults
    # in the read projection only; issued rows and evidence remain byte-for-byte unchanged.
    frozen = []
    for policy in result:
        rule = policy['definition']['rule']
        if not legacy_semantics(context):
            from packages.contracts.schemas import BalanceGoal
            window = context['fairness_default_window']
            if rule['kind'] == 'balance_goal':
                rule = BalanceGoal.measure_defaults(rule, window=window)
            elif rule['kind'] == 'catalogue' and rule.get('id') == 'fair_share':
                parent = (rule.get('settings') or {}).get('balance_goal', {})
                rule = {**rule, 'lines': [{**line, 'settings': {**(line.get('settings') or {}),
                    'balance_goal': BalanceGoal.measure_defaults(
                        {**parent, **(line.get('settings') or {}).get('balance_goal', {})}, window=window)}}
                    for line in rule.get('lines', [])]}
            frozen.append({**policy, 'definition': {**policy['definition'], 'rule': rule}})
            continue
        if rule['kind'] == 'catalogue' and rule.get('id') == 'fair_share':
            settings = rule.get('settings') or {}
            goal = {'period': 'rota', 'share_by': 'available_days', **settings.get('balance_goal', {})}
            rule = {**rule, 'settings': {**settings, 'balance_goal': goal}}
            policy = {**policy, 'definition': {**policy['definition'], 'rule': rule}}
        frozen.append(policy)
    return _complete_fair_share_goals(frozen, read_quality, context)


def safety_display_key(policy):
    """Show the contract's strictest numeric safety obligation first; retain every copy."""
    rule = policy['definition']['rule']
    limits = SAFETY_STRICTNESS.get(rule['kind'], {})
    return (not bool(limits), rule['kind'] if limits else '', tuple(
        (rule.get(field) is None, -(rule.get(field) or 0) if direction == 'max' else rule.get(field) or 0)
        for field, direction in limits.items()))


# Numeric limits where two overlapping lines for the same person and obligation group compare on one scalar.
# Distinct-pool and duty-level staffing rules (minimum_cover, maximum_participants, team_lead_requirement,
# spread_evenly) count separate pools or intersect duty-level eligibility and stay separate.
_BINDING_STRICTNESS = {
    'min_rest': {'hours': 'max'},
    'supervision_limit': {'maximum': 'min'},
    'max_duties': {'maximum': 'min'},
    'max_hours': {'hours': 'min'},
    'max_consecutive_days': {'maximum': 'min'},
    'max_consecutive_weekends': {'maximum': 'min'},
    'travel_buffer': {'minutes': 'max'},
    'run_length': {'minimum': 'max', 'maximum': 'min'},
    'days_off_run': {'minimum': 'max'},
}


def _strictness_qualifier(kind, rule):
    """Return the hashable measure/window qualifier that must match before two copies can compare on one scalar."""
    if kind == 'block_quota':
        weekdays = rule.get('proration_weekdays')
        return (
            str(rule.get('starts_on') or ''),
            str(rule.get('ends_on') or ''),
            rule.get('window_alignment') or 'rolling',
            rule.get('window_days'),
            str(rule.get('window_anchor_on') or ''),
            bool(rule.get('repeat')),
            rule.get('metric'),
            rule.get('overtime') or 'include',
            tuple(sorted(rule.get('assignment_type_ids') or ())),
            tuple(sorted(rule.get('participation') or ())),
            bool(rule.get('prorate_partial_windows')),
            bool(rule.get('prorate_department_days')),
            rule.get('proration_basis') or DEFAULT_QUOTA_PRORATION_BASIS,
            tuple(sorted(weekdays)) if weekdays is not None else None,
            rule.get('weekend_start'),
            rule.get('weekend_days'),
            # An explicit proration policy resolves amounts differently: never one scalar with a legacy copy.
            rule.get('workload_mode'),
            rule.get('proration_bounds'),
            rule.get('rounding') if rule.get('proration_bounds') is not None else None,
        )
    if kind == 'supervision_limit':
        return (
            rule.get('mode'),
            tuple(sorted(rule.get('trainee_category_ids') or ())),
            rule.get('overflow_maximum', 0),
            tuple(sorted(rule.get('overflow_category_ids') or ())),
        )
    if kind == 'max_duties':
        return (
            rule.get('window', 'week'),
            rule.get('window_days', 7),
            bool(rule.get('include_overtime', True)),
            rule.get('group_by', 'all'),
        )
    if kind == 'max_hours':
        return (
            rule.get('window', 'week'),
            rule.get('window_days', 7),
            bool(rule.get('include_overtime', True)),
        )
    if kind == 'max_consecutive_days':
        return (bool(rule.get('include_overtime', True)), rule.get('overtime_extension_days', 0))
    if kind == 'max_consecutive_weekends':
        return (rule.get('weekend_start', 4), rule.get('weekend_days', 2), bool(rule.get('overtime_only', False)))
    if kind == 'travel_buffer':
        return (rule.get('from_location_id'), rule.get('to_location_id'))
    return ()


def binding_strictness(copy):
    """Return ``(kind, field, direction, value, qualifier)`` when an effective copy has one comparable numeric limit."""
    slot = (copy.get('template_line') or {}).get('slot') or ''
    if '+' in slot:
        return None
    rule = (copy.get('definition') or {}).get('rule') or {}
    kind = rule.get('kind')
    if kind == 'block_quota':
        if rule.get('target_amount') is not None or rule.get('maximum_amount') is not None:
            return None
        direction = {'maximum': 'min', 'minimum': 'max'}.get(rule.get('comparison'))
        value = rule.get('amount')
        if not direction or value is None:
            return None
        return (kind, 'amount', direction, value, _strictness_qualifier(kind, rule))
    limits = _BINDING_STRICTNESS.get(kind) or {}
    populated = [(field, direction, rule[field]) for field, direction in limits.items() if rule.get(field) is not None]
    if len(populated) != 1:
        return None
    field, direction, value = populated[0]
    return (kind, field, direction, value, _strictness_qualifier(kind, rule))


def strictest_copy(copies, *, tiers=None):
    """Pick the single strictest copy among comparable overlapping mandatory copies, or ``None`` when not comparable."""
    from .conditions import effective_severity

    if not copies:
        return None
    scored = []
    signature = None
    for index, copy in enumerate(copies):
        definition = copy.get('definition') or {}
        rule = definition.get('rule') or {}
        if effective_severity(
            rule.get('kind'),
            definition.get('severity', 'mandatory'),
            advisory_slot=bool(copy.get('_advisory_catalogue_slot')),
        ) != 'mandatory':
            return None
        info = binding_strictness(copy)
        if info is None:
            return None
        kind, field, direction, value, qualifier = info
        current_signature = (kind, field, direction, qualifier)
        if signature is None:
            signature = current_signature
        elif current_signature != signature:
            return None
        line_id = (copy.get('template_line') or {}).get('id')
        line_no = (copy.get('template_line') or {}).get('line', index)
        specificity = tiers.get(line_id, 0) if tiers else 0
        key = (-value if direction == 'max' else value, -specificity, line_no, index)
        scored.append((key, copy))
    return min(scored, key=lambda item: item[0])[1]


def overlapping_line_groups(policy):
    """Return ``[(number_key, group_key, line_indexes)]`` for lines that overlap under ``both_apply``."""
    rule = (policy.get('definition') or {}).get('rule') or {}
    if rule.get('kind') != 'catalogue' or len(rule.get('lines') or ()) < 2:
        return []
    pairs = set(both_apply(policy, include_safety=True))
    if not pairs:
        return []
    groups = []
    for (number_key, group_key), members in _by_number(rule).items():
        member_set = set(members)
        participating = sorted({idx for left, right in pairs if left in member_set and right in member_set
                                for idx in (left, right)})
        if len(participating) >= 2:
            groups.append((number_key, group_key, participating))
    return groups


def mandatory_safety_copies(policies):
    for copy in active_rules(policies):
        definition = copy['definition']
        if (safety_rule(definition) and definition.get('severity', 'mandatory') == 'mandatory'
                and not copy.get('_advisory_catalogue_slot')):
            yield copy


def protected_transition_sides(policies):
    """Read the configured direction of each resolved transition line."""
    sides = {}
    for policy in policies:
        rule = policy['definition']['rule']
        if rule['kind'] == 'forbidden_transition' and rule.get('protected_side') is not None:
            line = (policy.get('template_line') or {}).get('line')
            sides[policy['id'], line] = rule['protected_side']
    return sides


def protected_transition_conflicts(sides, validation):
    """Read directions only from mandatory conflicts between placements already in the rota."""
    from .validation import finding_observations

    protected = {}
    for finding in finding_observations(validation):
        if finding['code'] != 'FORBIDDEN_TRANSITION' or finding['severity'] != 'error':
            continue
        detail = finding['detail']
        side = sides.get((finding['rule_id'], detail.get('line')))
        if side is None:
            continue
        earlier, later = detail['from_shift_id'], detail['to_shift_id']
        protected.setdefault((finding['person_id'], earlier, later), set()).add(
            earlier if side == 'earlier' else later)
    return {pair: next(iter(choices)) for pair, choices in protected.items() if len(choices) == 1}


def weakens_safety_rules(before, after, *, matching_scopes_only=False, from_day=None):
    """Every effective safety obligation must still hold at least as strictly after an own decision."""
    from .rule_groups import _canonical_scope
    from .supervision_levelling import spread_gap

    def scope_key(copy):
        definition = copy['definition']
        return json.dumps([copy.get('department_id'), definition.get('workspace_id'),
                           definition['rule']['kind'], _canonical_scope(definition['scope'])], sort_keys=True)

    def obligations(policies, *, also_session=False):
        for copy in mandatory_safety_copies(policies):
            definition = copy['definition']
            rule = definition['rule']
            kind = rule['kind']
            directions = SAFETY_STRICTNESS.get(kind, {})
            if kind == 'spread_evenly':
                # Both spread modes enforce the same gap bound.
                rule = {key: value for key, value in rule.items() if key != 'mode'}
                rule['maximum_gap'] = spread_gap(copy)
                directions = {'maximum_gap': 'min'}
            first = max(str(copy.get('starts_on') or ''), from_day or '')
            last = str(copy.get('ends_on') or '\uffff')
            if from_day is None or first < last:
                required = [rule]
                if also_session and kind == 'spread_evenly' and rule.get('within') == 'calendar_week':
                    required.append({**rule, 'within': 'session'})
                for obligation in required:
                    # A transition preference has no bearing on the safety obligation.
                    shape = json.dumps({key: value for key, value in obligation.items()
                                        if key not in directions and key != 'protected_side'}, sort_keys=True)
                    yield scope_key(copy), shape, first, last, obligation, directions

    scopes = set()
    if matching_scopes_only:
        for row in after:
            definition = row['definition']
            if definition['rule']['kind'] == 'catalogue':
                definition = {**definition, 'rule': {**definition['rule'], 'on': True}}
            scopes.update(scope_key(copy) for copy in active_rules([{**row, 'definition': definition, 'active': True}])
                          if safety_rule(copy['definition']) and not copy.get('_advisory_catalogue_slot'))
    replacements = {}
    for scope, shape, first, last, rule, _ in obligations(after, also_session=True):
        replacements.setdefault((scope, shape), []).append((first, last, rule))
    for scope, shape, first, last, rule, directions in obligations(before):
        if matching_scopes_only and scope not in scopes:
            continue
        def preserves(bounds):
            start, end, replacement = bounds
            return start <= first and end >= last and all(
                rule.get(field) is None or replacement.get(field) is not None and (
                    replacement[field] >= rule[field] if direction == 'max' else replacement[field] <= rule[field])
                for field, direction in directions.items())

        if not any(map(preserves, replacements.get((scope, shape), ()))):
            return True
    return False


def weakens_scheduling_fact_safety(before, after):
    """Personal/calendar no-duties facts are restriction inputs, including bound safety primitives.

    Workload counts, personal targets and overtime offers add no mandatory safety obligation.
    """
    if not before or not _safety_fact(before['data']):
        return False
    old = fact_policy({**before, 'status': 'active'})
    new = [fact_policy({**after, 'status': 'active'})] if after else []
    return weakens_safety_rules([old], new)


def catalogue_display_policies(policies, context):
    """Join reconstructed safety lines to their edited catalogue row for rule reads."""
    from packages.contracts.rule_catalogue import CATALOGUE_MAPPING
    policies = list(policies)
    by_id = {policy['id']: policy for policy in policies}
    catalogue = {(policy.get('department_id'), policy['definition']['rule'].get('id')): policy for policy in policies
                 if policy['definition']['rule']['kind'] == 'catalogue'
                 and policy.get('status') == 'active' and policy.get('active', True)}
    merged, hidden, source_ids = {}, set(), {}
    for row in context.get('source_bindings') or []:
        binding = row.get('data', row)
        source = by_id.get(binding['source_policy_id'])
        if not source or source['definition']['rule']['kind'] not in NEVER_OVERRIDDEN:
            continue
        target = catalogue.get((source.get('department_id'), CATALOGUE_MAPPING.get(binding.get('source_catalogue_id'))))
        if not target:
            continue
        lines = source.get('_v2_source_lines') or {}
        for destination in binding['destinations']:
            if destination['kind'] != 'policy':
                continue
            index = destination['source_line_index']
            line = lines.get(index, lines.get(str(index)))
            if line is not None:
                merged.setdefault(target['id'], {})[destination['line_id']] = {
                    **line, 'id': destination['line_id']}
                source_ids.setdefault(target['id'], set()).add(source['id'])
                hidden.add(source['id'])
    result = []
    for policy in policies:
        if policy['id'] in hidden:
            continue
        if policy['id'] in merged:
            rule = policy['definition']['rule']
            lines = merged[policy['id']]
            lines.update({line['id']: line for line in rule.get('lines') or []})
            policy = {**policy, '_display_source_ids': sorted(source_ids[policy['id']]),
                      'definition': {**policy['definition'], 'rule': {**rule, 'lines': list(lines.values())}}}
        result.append(policy)
    return result


def unreadable_history(policy):
    """A damaged inactive body can still carry replacement links and revision history."""
    if policy.get('status', 'active') == 'active' and policy.get('active', True):
        return False
    definition = policy.get('definition')
    rule = definition.get('rule') if isinstance(definition, dict) else None
    if not isinstance(rule, dict) or not rule.get('kind'):
        return True
    if rule['kind'] == 'catalogue':
        lines = rule.get('lines')
        return not isinstance(lines, list) or any(not isinstance(line, dict) for line in lines)
    return False


def _binding_error(binding, field, message='The approved source binding is incomplete or inconsistent.'):
    source = binding.get('source')
    source = source if isinstance(source, dict) else {}
    ident, revision = binding.get('source_policy_id'), binding.get('source_revision')
    return RuleBindingError({
        'id': ident if isinstance(ident, str) else source.get('id'),
        'revision': revision if type(revision) is int else source.get('revision'),
    }, 'source_bindings.' + field, message, kind='policy')


def checked_bindings(rows):
    """Validate the stored conversion envelope before sorting or following any of its links."""
    if not isinstance(rows, (list, tuple)):
        raise _binding_error({}, 'data')
    for row in rows:
        if not isinstance(row, dict):
            raise _binding_error({}, 'data')
        if row.get('status', 'active') != 'active' or not row.get('active', True):
            continue
        binding = row.get('data', row)
        if not isinstance(binding, dict):
            raise _binding_error(row, 'data')
        source = binding.get('source')
        if (not isinstance(source, dict) or not isinstance(source.get('definition'), dict)
                or source.get('status') != 'active' or not source.get('active', True)):
            raise _binding_error(binding, 'source')
        if (not isinstance(binding.get('source_policy_id'), str) or not binding['source_policy_id']
                or binding['source_policy_id'] != source.get('id')):
            raise _binding_error(binding, 'source_policy_id')
        if (type(binding.get('source_revision')) is not int or binding['source_revision'] < 1
                or binding['source_revision'] != source.get('revision', 1)):
            raise _binding_error(binding, 'source_revision')
        if type(binding.get('source_order')) is not int or binding['source_order'] < 0:
            raise _binding_error(binding, 'source_order')
        kind = binding.get('source_kind')
        if not isinstance(kind, str) or kind != source.get('kind', kind):
            raise _binding_error(binding, 'source_kind')
        shape = binding.get('rule_shape')
        if not isinstance(shape, dict) or shape.get('kind') != kind:
            raise _binding_error(binding, 'rule_shape')
        if kind == 'catalogue':
            if (not isinstance(shape.get('id'), str) or type(shape.get('catalogue_version', 1)) is not int
                    or not _entry(shape)):
                raise _binding_error(binding, 'rule_shape.id')
        elif (not isinstance(binding.get('source_catalogue_id'), str)
              or binding['source_catalogue_id'] not in CATALOGUE_BY_ID):
            raise _binding_error(binding, 'source_catalogue_id')
        if not isinstance(binding.get('destinations'), list):
            raise _binding_error(binding, 'destinations')
        lines = {}
        for link in binding['destinations']:
            if not isinstance(link, dict) or link.get('kind') not in ('fact', 'policy'):
                raise _binding_error(binding, 'destinations.kind')
            for key in ('id', 'source_line_id', 'line_id'):
                # Early unpinned personal links identified the fact alone.
                if key == 'line_id' and link['kind'] == 'fact' and key not in link:
                    continue
                if not isinstance(link.get(key), str) or not link[key]:
                    raise _binding_error(binding, 'destinations.' + key)
            index = link.get('source_line_index')
            if type(index) is not int or index < (0 if kind == 'catalogue' else -1):
                raise _binding_error(binding, 'destinations.source_line_index')
            if lines.setdefault(index, link['source_line_id']) != link['source_line_id']:
                raise _binding_error(binding, 'destinations.source_line_id')
        yield binding


def _bound_fact_line(row, binding, destination):
    data = row['data']
    line = data['line']
    if destination.get('person_id') != row.get('person_id'):
        raise RuleBindingError(row, 'person_id', 'The approved source names another person.')
    pins = line.get('source_bindings') or {}
    index = destination['source_line_index']
    if pins and 'line_id' not in destination:
        raise _binding_error(binding, 'destinations.line_id')
    if ('line_id' in destination and destination['line_id'] != line['id']
            or pins and set(pins) != set(line['numbers'])
            or any(pin.get('policy_id') != binding['source_policy_id']
                   or pin.get('revision') != binding['source_revision']
                   or pin.get('line_id') != destination['source_line_id']
                   or pin.get('line_index') != (None if index == -1 else index)
                   or pin.get('number_key') != key
                   or pin.get('slot') != key
                   for key, pin in pins.items())):
        raise RuleBindingError(row, 'data.line.source_bindings', 'The line names another source rule or line.')
    if data.get('catalogue_id') == 'fair_share' or destination.get('role') == 'personal_amount':
        # A replacement inherits the original reference. Revision deltas update the
        # reconstructed policy, never the approved identity stored on the fact.
        goal = data.get('goal_ref')
        catalogue = binding['source_kind'] == 'catalogue'
        fair_share = binding['rule_shape'].get('id') == 'fair_share' if catalogue else binding['source_kind'] == 'balance_goal'
        if (not fair_share or not isinstance(goal, dict) or not pins
                or destination.get('role') == 'personal_amount' and 'target' not in pins
                or goal.get('policy_id') != binding['source_policy_id']
                or goal.get('revision') != binding['source_revision']
                or goal.get('line_id') != (destination['source_line_id'] if catalogue else None)
                or goal.get('slot') != 'target'):
            raise RuleBindingError(row, 'data.goal_ref', 'The personal amount must name its exact approved goal.')
    return line


def check_policy_envelope(row):
    """Check the record before review and solver admission index or filter it."""
    if not isinstance(row, dict):
        raise RuleBindingError({}, 'policy', 'The policy needs a record.', kind='policy')
    if not isinstance(row.get('id'), str) or not row['id']:
        raise RuleBindingError(row, 'id', 'The policy needs a valid record identity.', kind='policy')
    if row.get('status') not in ('active', 'proposed', 'retired'):
        raise RuleBindingError(row, 'status', 'The policy needs a valid status.', kind='policy')
    if type(row.get('revision')) is not int or row['revision'] < 1:
        raise RuleBindingError(row, 'revision', 'The policy needs a valid revision.', kind='policy')
    if not isinstance(row.get('active', True), bool):
        raise RuleBindingError(row, 'active', 'The policy needs a valid active flag.', kind='policy')


def _check_row_ids(rows, bindings, *, fact=False):
    """Identity is needed even on retired links whose bodies are no longer readable."""
    for row in rows:
        if isinstance(row.get('id'), str) and row['id']:
            continue
        ident = None
        if fact:
            body = row.get('data', row)
            line = body.get('line') if isinstance(body, dict) else None
            if isinstance(line, dict) and line.get('id'):
                ids = {link['id'] for binding in bindings for link in binding['destinations']
                       if link['kind'] == 'fact' and link.get('line_id') == line['id']
                       and link.get('person_id') == row.get('person_id')}
                if len(ids) == 1:
                    ident = ids.pop()
        raise RuleBindingError({**row, 'id': ident}, 'id', 'The source needs a valid record identity.',
                               kind='fact' if fact else 'policy')


def _assembled_sources(policies):
    assembled = {}
    for policy in policies:
        if not policy.get('_v2_source') or policy.get('status', 'active') != 'active' or not policy.get('active', True):
            continue
        lines = policy.get('_v2_source_lines', {})
        variants = policy.get('_v2_base_variants', [])
        if not isinstance(lines, dict) or any(not isinstance(line, dict) for line in lines.values()):
            raise RuleBindingError(policy, '_v2_source_lines', 'Invalid resolved source lines.', kind='policy')
        if not isinstance(variants, list) or any(not isinstance(v, dict) or not isinstance(v.get('line'), dict)
                                                or not isinstance(v.get('rule'), dict) for v in variants):
            raise RuleBindingError(policy, '_v2_base_variants', 'Invalid resolved source variants.', kind='policy')
        if not isinstance(policy.get('template_line') or {}, dict):
            raise RuleBindingError(policy, 'template_line', 'Invalid resolved source identity.', kind='policy')
        assembled.setdefault(policy['id'], []).append(policy)
    return assembled


def _check_personal_copies(expected, supplied, facts, context):
    """Compare the operative multiset, including split bounds, dates, selectors and revisions."""
    from .conditions import with_tags
    from .rule_map import adjusted_rules
    from .validation import named_people as scope_people

    try:
        if context.get('_catalogue_v2_materialized'):
            adjustments = (context.get('workspace') or {}).get('rule_adjustments') or ()
            if adjustments:
                if any(not entry.get('line_id') and any(entry.get(k) for k in ('number', 'person_id', 'starts_on', 'ends_on'))
                       for entry in adjustments if entry.get('policy_id') in {source['id'] for source in expected}):
                    raise ValueError('A scoped adjustment needs a source line.')
                expected = [p for source in expected if (p := adjusted_rules(source, adjustments)) is not None]
            expected = with_tags({'policies': expected, 'tags': context.get('tags'),
                                  '_current_safety_scope_inputs': context.get('_current_safety_scope_inputs'),
                                  '_catalogue_v2_materialized': True})['policies']
        required = active_rules(expected)
        actual = active_rules(supplied)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as error:
        raise RuleBindingError(facts[0][1], 'data.line.source_bindings',
                               'Cannot verify the resolved personal obligations.') from error

    def signature(policy):
        fields = ('id', 'revision', 'department_id', '_source_policy_id', 'starts_on', 'ends_on', 'template_line',
                  'definition', '_quota_full_window', '_protected_interval', 'event_occurrence_id')
        return json.dumps([policy.get(key) for key in fields], sort_keys=True, default=str)

    counts = Counter(map(signature, actual))
    missing = None
    for policy in required:
        key = signature(policy)
        if not counts[key]:
            missing = policy
            break
        counts[key] -= 1
    if missing is None and not any(counts.values()):
        # Catalogue applicability is shared by every emitted copy. Check the
        # line map separately so a missing sibling is attributed to its own fact.
        def source_maps(copies):
            maps = {id(p['_catalogue_sources']): p['_catalogue_sources']
                    for p in copies if '_catalogue_sources' in p}
            return {json.dumps(value, sort_keys=True, default=str) for value in maps.values()}
        if source_maps(required) == source_maps(actual):
            return
    fact = facts[0][1]
    if missing:
        index = (missing.get('template_line') or {}).get('line', -1)
        people = scope_people(missing['definition']['scope'])
        fact = next((row for link, row in facts if link.get('source_line_index', -1) == index
                     and (not people or row.get('person_id') in people)), fact)
    raise RuleBindingError(fact, 'data.line.source_bindings',
                           'The resolved personal obligations do not match their approved source.')


def _department_inputs(binding, supplied, revision):
    """Recover department lines before tags and adjustments, including from expanded copies."""
    links = {str(link['source_line_index']): link for link in binding['destinations'] if link['kind'] == 'policy'}
    error = _binding_error(binding, 'destinations', 'The department lines are incomplete. Start a fresh run.')
    if not supplied:
        raise error
    carrier = supplied[0]
    if '_v2_department_lines' in carrier:
        lines = carrier['_v2_department_lines']
        delta = carrier.get('_v2_policy_delta')
        if any(p.get('_v2_department_lines') != lines or p.get('_v2_policy_delta') != delta for p in supplied):
            raise error
    else:
        # Older unsplit wrappers retained complete, indexed lines and the aggregate revision.
        # A fragment cannot establish the original number, audience or dates.
        if len(supplied) != 1 or carrier.get('rota_adjusted'):
            raise error
        rule = carrier['definition']['rule']
        original = (rule.get('lines', ()) if binding['source_kind'] == 'catalogue'
                    else carrier.get('_v2_source_lines', {}).values())
        lines = {}
        for line in original:
            index = str(line.get('_source_index'))
            if index in links:
                if index in lines or line.get('id') != links[index]['source_line_id']:
                    raise error
                lines[index] = line
        delta = carrier.get('_v2_policy_delta', carrier['revision'] - revision)
    if (not isinstance(lines, dict) or lines.keys() != links.keys()
            or any(line is not None and not isinstance(line, dict) for line in lines.values())):
        raise error
    if type(delta) is not int or delta < 0:
        raise _binding_error(binding, 'destinations.revision')
    return [(links[index], line) for index, line in lines.items() if line is not None], delta


def _whole_pause(context, binding):
    if not context.get('_catalogue_v2_materialized') or safety_rule({'rule': binding['rule_shape']}):
        return False
    entries = (context.get('workspace') or {}).get('rule_adjustments') or ()
    return any(entry.get('policy_id') == binding['source_policy_id'] and entry.get('mode') == 'off'
               and not any(entry.get(k) for k in ('line_id', 'number', 'person_id', 'starts_on', 'ends_on'))
               for entry in entries)


def _check_personal_amounts(sources, amounts, *, captured=False):
    """A sibling goal cannot stand in for the line that owns an approved personal amount."""
    goals = {}
    for source in sources:
        rule = source['definition']['rule']
        if rule['kind'] == 'balance_goal':
            goals[(source.get('template_line') or {}).get('id')] = rule
        elif rule.get('id') == 'fair_share':
            for line in rule.get('lines') or ():
                goals[line.get('_source_identity', line['id'])] = _settings(rule, line).get('balance_goal', {})
    for fact in amounts:
        data = fact['data']
        goal = goals.get(data['goal_ref'].get('line_id'))
        if captured and goal is None:
            # The exact line may have been approved after the captured version.
            continue
        value = data['line']['numbers']['target'].get('value')
        if goal is None or (goal.get('person_amounts') or {}).get(fact['person_id']) != value:
            raise RuleBindingError(fact, 'data.goal_ref', 'The personal amount is missing from its approved goal.')


def _bound_policies(policies, context, *, match_goal_sources, strict_goal_ids, for_solver):
    """Reassemble approved source partitions from their current destinations, never retired policy definitions."""
    history, readable = [], []
    for policy in policies:
        (history if unreadable_history(policy) else readable).append(policy)
    if context and (for_solver or context.get('source_bindings')):
        _check_row_ids([*history, *readable], ())
    policies = seeded_policies(readable, (context or {}).get('policy_seed_lines', []))
    materialized = (context or {}).get('_catalogue_v2_materialized')
    if not context or (materialized and not for_solver):
        return list(policies)
    from .rule_catalogue_migration import source_policy
    bindings = list(checked_bindings(context.get('source_bindings', [])))
    facts = context.get('scheduling_facts') or []
    _check_row_ids(facts, bindings, fact=True)
    assembled = _assembled_sources(policies)
    repeated = bool(assembled or materialized)
    if not bindings and not repeated:
        return _native_facts(policies, facts, match_goal_sources=match_goal_sources, strict_goal_ids=strict_goal_ids)
    # Current safety copies already carry an independent scope. Treating them as
    # additional lineage successors can make one approved replacement ambiguous.
    original_policies = policies
    safety_scopes = [policy for policy in policies if policy.get('_current_safety_scope')]
    policies = [policy for policy in policies if not policy.get('_current_safety_scope')]
    later_goals = {}

    def versions(rows, fact=False):
        by_id, successors = {r['id']: r for r in rows}, {}
        for row in rows:
            previous = [row.get('replaces_id')]
            if not fact and isinstance(definition := row.get('definition'), dict):
                previous.append(definition.get('replaces_id'))
                if isinstance(definition.get('merged_ids'), list):
                    previous.extend(definition['merged_ids'])
            for parent in previous:
                if parent is not None and not isinstance(parent, str):
                    raise RuleBindingError(row, 'replaces_id', 'Invalid source replacement.',
                                           kind='fact' if fact else 'policy')
                if parent:
                    successors.setdefault(parent, []).append(row['id'])

        resolved = {}

        def current(key, binding):
            if key in resolved:
                return resolved[key]
            found = None
            visited, path, total, queue = set(), set(), 0, [(key, False)]
            while queue:
                item, leaving = queue.pop()
                if leaving:
                    path.remove(item)
                    visited.add(item)
                    continue
                if item in path:
                    raise _binding_error(binding, 'destinations.replaces_id', 'Cyclic catalogue source replacement')
                if item in visited:
                    continue
                path.add(item)
                queue.append((item, True))
                row = by_id.get(item)
                active = row and row.get('status', 'active') == 'active'
                if active and (row.get('on', True) if fact else not unreadable_history(row)):
                    if found is not None:
                        raise _binding_error(binding, 'destinations.replaces_id', 'Ambiguous catalogue source replacement')
                    found = row
                if active or row and row.get('status') == 'retired' and (item == key or row.get('approved_by')):
                    revision = row.get('revision', 1)
                    if type(revision) is not int or revision < 1:
                        raise _binding_error(binding, 'destinations.revision')
                    total += revision - 1
                # After Undo the restored policy owns the goal, but its approved
                # retired successors still contribute to the captured revision.
                for successor in successors.get(item, ()):
                    if (match_goal_sources and not fact and found is not None and found['id'] in path
                            and by_id[successor].get('status', 'active') == 'active'
                            and successor not in path):
                        if by_id[successor]['definition']['rule'].get('id') == 'fair_share':
                            later_goals.setdefault(key, set()).add(successor)
                        continue
                    queue.append((successor, False))
            resolved[key] = found, total
            return resolved[key]
        return current

    retired_policies = {row['id'] for row in [*history, *policies] if row.get('status') == 'retired'}
    fact_by_id = {row['id']: row for row in facts}
    active_by_id = {}
    if repeated:
        for policy in original_policies:
            if policy.get('status') == 'active' and policy.get('active', True):
                active_by_id.setdefault(policy['id'], []).append(policy)
    policy_version, fact_version = versions([*history, *policies]), versions(facts, True)
    used_lines, used_facts, sources, line_indexes = {}, set(), [], {}
    strict_sources = set(strict_goal_ids)
    for binding in sorted(bindings, key=lambda b: b['source_order']):
        if check := context.get('_check_budget'):
            check()
        roots = {}
        destinations = []
        bound_facts, obligations, ended, amounts = set(), [], [], []
        source_id = binding['source_policy_id']
        supplied = assembled.get(source_id, [])
        retired = set()
        skip_safety = []
        for destination in binding['destinations']:
            lookup = fact_version if destination['kind'] == 'fact' else policy_version
            row, delta = lookup(destination['id'], binding)
            roots[destination['kind'], destination['id']] = delta
            if destination['id'] in strict_goal_ids or row is not None and row['id'] in strict_goal_ids:
                strict_sources.add(binding['source_policy_id'])
            if row is None:
                if destination['kind'] == 'policy' and destination['id'] in retired_policies:
                    retired.add(destination['source_line_index'])
                if destination['kind'] == 'fact' and (prior := fact_by_id.get(destination['id'])):
                    if prior.get('kind') in ('workload', 'protected_time'):
                        ended.append((destination, prior))
                continue
            if row.get('department_id') != binding['source'].get('department_id'):
                raise _binding_error(binding, 'destinations.department_id', 'The destination belongs to another department.')
            if destination['kind'] == 'fact':
                if (_safety_fact(row.get('data') or {})
                        and (row.get('kind') != 'protected_time'
                             or row.get('_current_safety_scope')
                             or any(item['kind'] == 'policy' for item in binding['destinations']))):
                    # A fact that binds on current authority keeps its own scope.
                    continue
                line = _bound_fact_line(row, binding, destination)
                bound_facts.add(row['id'])
                if row['kind'] in ('workload', 'protected_time'):
                    obligations.append((destination, row))
                if destination.get('role') == 'personal_amount':
                    amounts.append((destination, row))
                    used_facts.add(row['id'])
            else:
                # A later live goal must not reappear as an unbound second goal.
                # Keep unrelated lines in the same carrier, including live safety.
                for successor in later_goals.get(destination['id'], ()):
                    used_lines.setdefault(successor, set()).add(destination['line_id'])
                if row['id'] not in line_indexes:
                    line_indexes[row['id']] = {line['id']: line for line in row['definition']['rule'].get('lines') or []}
                line = line_indexes[row['id']].get(destination['line_id'])
                if line is None:
                    continue
                rule = row['definition']['rule']
                line = {**line, 'settings': _settings(rule, line)}
                if line.get('source_default'):
                    default = line['source_default']
                    line['source_default'] = {**default, 'settings': _settings(rule, default)}
                if not row.get('active', True) or not row['definition']['rule'].get('on', True):
                    line = {**line, '_source_default_only': True}
                used_lines.setdefault(row['id'], set()).add(line['id'])
            destinations.append((destination, line))
            skip_safety.append(bool(row.get('_skip_safety_scope')))
        amounts = [row for link, row in amounts if link['source_line_index'] not in retired]
        evidence = obligations or ended
        department_links = [link for link in binding['destinations'] if link['kind'] == 'policy']
        mixed = bool(evidence and department_links)
        revision = binding['source_revision'] + sum(v for (kind, _), v in roots.items()
                                                    if kind == 'fact' or not (mixed and repeated))
        if repeated:
            used_facts.update(bound_facts)
            if _whole_pause(context, binding):
                if evidence:
                    _check_personal_copies([], supplied, evidence, context)
                continue
            if amounts:
                _check_personal_amounts(supplied, amounts)
            if not evidence:
                continue
            if mixed:
                department, delta = _department_inputs(binding, supplied, revision)
                destinations.extend(department)
                revision += delta
        source = None
        if destinations or not binding['destinations']:
            try:
                source = source_policy(binding, destinations)
            except (KeyError, IndexError, TypeError, AttributeError, ValueError) as error:
                if isinstance(error, ValidationError) and not for_solver:
                    raise
                raise _binding_error(binding, 'rule_shape', 'Cannot reconstruct the approved rule from its lines.') from error
            if source is not None:
                if skip_safety and all(skip_safety):
                    source['_skip_safety_scope'] = True
                source['revision'] = revision
                if mixed and not repeated:
                    # Preserve the department half before adjustment can split or erase its lines.
                    by_index = {link['source_line_index']: line for link, line in destinations if link['kind'] == 'policy'}
                    source['_v2_department_lines'] = {str(index): by_index.get(index)
                        for index in (link['source_line_index'] for link in department_links)}
                    source['_v2_policy_delta'] = sum(v for (kind, _), v in roots.items() if kind == 'policy')
                sources.append(source)
                used_facts.update(bound_facts)
        if repeated:
            if source is None and any(key == 'apply' or number.get('value') is not None for _, row in obligations
                                      for key, number in row['data']['line']['numbers'].items()):
                raise RuleBindingError(obligations[0][1], 'data.line.source_bindings',
                                       'The personal obligation has no resolved source.')
            _check_personal_copies([source] if source else [], supplied, evidence, context)
        elif amounts:
            _check_personal_amounts([source] if source else [], amounts)
            used_facts.update(bound_facts)

    native, projections = [], {}
    for fact in facts:
        if fact.get('status', 'active') != 'active' or not fact.get('on', True) or fact['id'] in used_facts:
            continue
        data = fact['data']
        line = data['line']
        pins = line.get('source_bindings')
        if fact['kind'] == 'target' and pins and bindings:
            raise RuleBindingError(fact, 'data.goal_ref', 'The personal amount has no active source binding.')
        if repeated:
            if fact['kind'] == 'target' and data.get('goal_ref'):
                ref = data['goal_ref']
                goals = [p for p in active_by_id.get(ref['policy_id'], ()) if p['revision'] == ref['revision']]
                if any(p.get('department_id') != fact.get('department_id') for p in goals):
                    raise RuleBindingError(fact, 'data.goal_ref', 'The goal belongs to another department.')
                _check_personal_amounts(goals, [fact], captured=True)
                continue
            if fact['kind'] == 'protected_time':
                copies = assembled.get(fact['id'], [])
                if pins and not copies and not fact.get('_current_safety_scope'):
                    source_id = next(iter(pins.values()))['policy_id']
                    if any(p.get('department_id') == fact.get('department_id') and safety_rule(p['definition'])
                           and _has_identical_person_line(p, fact) for p in active_by_id.get(source_id, ())):
                        continue
                _check_personal_copies([fact_policy(fact)], copies, [({}, fact)], context)
                continue
            if fact['kind'] == 'workload':
                if pins and not bindings and fact['id'] not in assembled:
                    pin = next(iter(pins.values()))
                    projections.setdefault((pin['policy_id'], pin['revision']), []).append(fact)
                else:
                    _check_personal_copies([fact_policy(fact)], assembled.get(fact['id'], []), [({}, fact)], context)
                continue
            if fact['id'] in assembled or materialized and not pins:
                continue
        elif not pins or _safety_fact(data):
            native.append(fact)
            continue
        if any(number.get('level') in (None, 'mandatory') and (number.get('value') is not None or key == 'apply')
               for key, number in line['numbers'].items()):
            raise RuleBindingError(fact, 'data.line.source_bindings',
                                   'The mandatory personal amount has no active source binding.')
    if repeated:
        for (ident, revision), rows in projections.items():
            supplied = assembled.get(ident, [])
            templates, rule_numbers = {}, {}
            for policy in supplied:
                template = policy.get('_v2_template_line') or policy.get('template_line')
                if template and isinstance(template, dict) and type(template.get('line')) is int:
                    templates[template['line']] = template
                    for person, *number in policy.get('_v2_rule_numbers') or ():
                        rule_numbers[template['line'], person] = number
            expected = _projected_facts(ident, revision, None, templates, rows, rule_numbers)
            _check_personal_copies(expected, supplied, [({}, row) for row in rows], context)
        return original_policies
    remaining = []
    old_ids = {b['source_policy_id'] for b in bindings}
    for policy in policies:
        if policy['id'] in old_ids:
            continue
        if policy['id'] in used_lines:
            rule = policy['definition']['rule']
            lines = [line for line in rule.get('lines') or [] if line['id'] not in used_lines[policy['id']]]
            if lines:
                remaining.append({**policy, 'definition': {**policy['definition'], 'rule': {**rule, 'lines': lines}}})
        else:
            remaining.append(policy)
    return _native_facts([*sources, *remaining, *safety_scopes], native,
                         match_goal_sources=match_goal_sources, strict_goal_ids=strict_sources)


def source_edits(copies):
    """Apply approved destination scopes and per-number strengths to legacy-shaped source copies."""
    from .conditions import INTERNAL, _parts, and_scope_conditions, effective_severity
    partitioned = []
    for copy in copies:
        variants = copy.get('_v2_base_variants') if not copy.get('template_line') else None
        if not variants:
            partitioned.append(copy)
            continue
        for variant in variants:
            line = variant['line']
            if not any(number.get('value') is not None or key == 'apply'
                       for key, number in (line.get('numbers') or {}).items()):
                continue
            # Keep the default copy's exclusions; only its approved subjects and values fan out.
            partitioned.append({**copy,
                'definition': {**copy['definition'], 'rule': deepcopy(variant['rule'])},
                '_v2_source_lines': {**copy['_v2_source_lines'], -1: line}, '_v2_source_default': line,
                '_v2_changed_scope': [*copy.get('_v2_changed_scope', ()), -1],
                '_v2_changed_dates': [*copy.get('_v2_changed_dates', ()), -1],
                '_v2_setting_edits': {n: edit for n, edit in (copy.get('_v2_setting_edits') or {}).items()
                                      if n not in (-1, '-1')}})
    out = []
    for copy in _parts(partitioned):
        lines = copy.get('_v2_source_lines')
        if lines is None:
            out.append(copy)
            continue
        n = (copy.get('template_line') or {}).get('line', -1)
        original_n = (copy.get('_v2_row_indices') or [])[n] if n >= 0 and copy.get('_v2_row_indices') else n
        line = lines.get(n, lines.get(str(n)))
        if line is None:
            continue
        if line.get('_source_default_only'):
            continue
        kind = copy['definition']['rule']['kind']
        pins = line.get('source_bindings') or (copy.get('_v2_source_default') or {}).get('source_bindings') or {}
        keys = [key for key, pin in pins.items() if pin['primitive_kind'] == kind]
        if kind == 'block_quota':
            comparison = copy['definition']['rule']['comparison']
            keys = [{'minimum': 'min', 'maximum': 'max', 'target': 'target'}[comparison]]
        numbers = {**(copy.get('_v2_source_default') or {}).get('numbers', {}), **(line.get('numbers') or {})}
        if kind == 'block_quota':
            number = numbers.get(keys[0])
            if n >= 0 and copy.get('_v2_source_default') and (not number or number.get('value') is None):
                number = copy['_v2_source_default'].get('numbers', {}).get(keys[0])
            if not number or number.get('value') is None:
                continue
        levels = {numbers[key].get('level') for key in keys if key in numbers and numbers[key].get('level') is not None}
        original = 'mandatory' if copy['definition']['severity'] == 'mandatory' else copy['definition'].get('strength') or 'medium'
        levels = levels or {original}
        # A converted cover target retains its explicit advisory-only slot through legacy-shaped projection.
        advisory_slot = (keys == ['target'] and kind == 'minimum_cover')
        levels = {effective_severity(kind, level, advisory_slot=advisory_slot) for level in levels}
        for level in LEVELS:
            if level not in levels:
                continue
            item = {k: v for k, v in copy.items() if k not in ('_v2_source_lines', '_v2_source_default', '_v2_changed_scope', '_v2_changed_dates', '_v2_row_indices', '_v2_row_templates', '_v2_setting_edits', '_v2_validation_definition', '_v2_base_variants', '_v2_base_exclusions')}
            if copy.get('template_line'):
                item['template_line'] = {**copy['template_line'], 'line': original_n}
            d = item['definition']
            edits = copy.get('_v2_setting_edits') or {}
            changed = edits.get(n, edits.get(str(n)))
            if changed:
                d = _edited_copy(d, {**d['rule'], **changed})
            if level != original:
                d = {**d, 'severity': 'mandatory' if level == 'mandatory' else 'advisory',
                     'strength': 'medium' if level == 'mandatory' else level}
            if len(levels) > 1:
                body = dict(d['rule'])
                entry = _entry({'id': next(iter(pins.values()))['catalogue_id']})
                for key in keys:
                    if key in numbers and numbers[key].get('level') != level:
                        slot = _slot(entry, key, {}, line, keys)
                        if slot['field']:
                            body[slot['field']] = None
                d = {**d, 'rule': body}
            if n in copy.get('_v2_changed_scope', ()):
                def internals(tree):
                    return [leaf for child in tree.get('conditions') or []
                            for leaf in (internals(child) if 'conditions' in child else [child] if child.get('field') in INTERNAL else [])]
                held = internals(d['scope'].get('conditions') or {})
                held += [leaf for leaf in copy.get('_v2_base_exclusions', ()) if leaf.get('field') not in INTERNAL]
                d = {**d, 'scope': and_scope_conditions(scope_of(line), held)}
                if authored := line.get('_authored_selectors'):
                    item['_authored_scope'] = and_scope_conditions(scope_of({**line, **authored}), held)
                else:
                    item.pop('_authored_scope', None)
                item.update(starts_on=line.get('starts_on'), ends_on=line.get('ends_on'))
            if kind == 'block_quota' and n in copy.get('_v2_changed_dates', ()):
                body = dict(d['rule'])
                body['starts_on'] = _later(body['starts_on'], line.get('starts_on'))
                body['ends_on'] = _earlier(body['ends_on'], line.get('ends_on'))
                if body.get('ends_on') and str(body['starts_on']) >= str(body['ends_on']):
                    continue
                d = _edited_copy(d, body)
            if kind == 'block_quota':
                # These copies are already split into bounds/targets; schema normalization can re-add empty fields.
                d = {**d, 'rule': {k: v for k, v in d['rule'].items() if k not in ('target_amount', 'target_strength')}}
                # Destination lines reach here unchecked when unedited; no quota is read past its authoring bounds.
                BlockQuota.model_validate(d['rule'])
            item['definition'] = d
            if _has_apply_limit(d['rule'], level, line):
                item['_apply_quality'] = _apply_quality_line(copy, line)
            if advisory_slot:
                item['_advisory_catalogue_slot'] = True
            out.append(item)
    return out


def _edited_copy(definition, rule):
    # Resolved listed-only copies have no authoring rows; their narrowed scope already selects the row.
    scope = definition['scope']
    # Quota scopes are checked before resolution; a generated person intersection can exceed authoring group depth.
    checked_scope = {**scope, 'conditions': None} if rule['kind'] == 'block_quota' else scope
    valid = _valid(json.dumps({**definition, 'listed_only': False, 'scope': checked_scope, 'rule': rule}, sort_keys=True, default=str))
    return {**valid, 'scope': scope, 'listed_only': definition.get('listed_only', False)}

# A top-level "any of" line an old flat scope field can hold is written there (as the old rules and their lines did):
# lists, and single values. Applicability and qualification share dated evaluation in conditions.py.
FLAT_MANY = {'person_ids': 500, 'category_ids': 100, 'service_ids': 32}


def tier(line):
    """How specific a line's who is: a person 3, any other who 2, everyone 1."""
    if '_source_tier' in line:
        return line['_source_tier']  # Rota projections retain the binding line's precedence.
    from .validation import named_people as scope_people
    who = line.get('who')
    if not who or not who.get('conditions'):
        return 1
    if line.get('who_group'):  # people named by a tag (conditions.with_tags)
        return 2
    return 3 if scope_people({'conditions': who}) else 2


def named_people(line):
    """The people required by a person line, using the shared scope shortcut."""
    from .validation import named_people as scope_people
    return sorted(scope_people({'conditions': line.get('who')}) or ())


def unconditional_people(line):
    """Only an unconditional person list can replace a broader quota for that person for good (`_replaced_throughout`)."""
    who = line.get('who') or {}
    while len(who.get('conditions') or []) == 1 and 'conditions' in who['conditions'][0]:
        who = who['conditions'][0]
    conditions = who.get('conditions') or []
    return (not line.get('who_group') and len(conditions) == 1 and conditions[0].get('field') == 'person_ids'
            and conditions[0].get('op', 'any') == 'any')


def scope_of(line):
    """A line's who, where, days and hours as an old rule scope."""
    scope = {'weekdays': list(line.get('weekdays') or range(7)), 'start_time': line.get('start_time') or '00:00',
             'end_time': line.get('end_time') or '24:00'}
    rest = []
    for tree in (line.get('who'), line.get('where')):
        if not tree or not tree.get('conditions'):
            continue
        if tree.get('count') == 'each' or tree.get('match', 'all') != 'all' and len(tree['conditions']) > 1:
            rest.append(tree)
            continue
        for c in tree['conditions']:
            field = c.get('field')
            if 'conditions' not in c and c.get('value') is None and c.get('count') != 'each' and c.get('op', 'any') == 'any':
                values = absolute_values(c)
                if values is not None and len(set(values)) == len(values):
                    if field in FLAT_MANY and not scope.get(field) and len(values) <= FLAT_MANY[field]:
                        scope[field] = list(values)
                        continue
                    if field in FLAT_ONE and not scope.get(FLAT_ONE[field]) and len(values) == 1:
                        scope[FLAT_ONE[field]] = values[0]
                        continue
            rest.append(c)
    if len(rest) == 1 and 'conditions' in rest[0]:
        scope['conditions'] = rest[0]
    elif rest:
        scope['conditions'] = {'match': 'all', 'conditions': rest}
    return scope


def trainee_place_settings(settings):
    """Read the old first-place switch as the first ordinal without changing the stored rule."""
    preference = settings.get('allocation_preference') or {}
    if 'first_trainee_places' not in preference:
        return settings
    values = dict(preference)
    first = values.pop('first_trainee_places')
    values.setdefault('trainee_place', 1 if first else None)
    return {**settings, 'allocation_preference': values}


def trainee_place_editor_definition(definition):
    rule = definition['rule']
    if (rule.get('id'), rule.get('catalogue_version')) != ('allocation_order', 2):
        return definition

    def normalize(row):
        settings = row.get('settings') or {}
        canonical = trainee_place_settings(settings)
        return {**row, 'settings': canonical} if canonical is not settings else row

    return {**definition, 'rule': {**normalize(rule), 'lines': [normalize(line) for line in rule['lines']]}}


def _settings(rule, line):
    parent = trainee_place_settings(rule.get('settings') or {})
    own = trainee_place_settings(line.get('settings') or {})
    return {k: {**parent.get(k, {}), **own.get(k, {})} for k in parent.keys() | own.keys()}


def fair_share_goal_settings(rule, line=None, *, stored_goal=False):
    """Resolve a Fair-share goal from its parent and line, never from catalogue defaults."""
    line = line or {}
    if rule.get('kind') == 'balance_goal':
        settings = {key: value for key, value in rule.items() if key != 'kind'}
    elif rule.get('id') == 'fair_share':
        settings = dict((rule.get('settings') or {}).get('balance_goal') or {})
    else:
        return None
    settings.update((line.get('settings') or {}).get('balance_goal') or {})
    metric = settings.get('metric')
    if not metric:
        return None
    target = (line.get('numbers') or {}).get('target') or {}
    if settings.get('amount') is None and target.get('value') is not None:
        settings['amount'] = target['value']
    from packages.contracts.schemas import BalanceGoal
    resolved = BalanceGoal.model_validate(BalanceGoal.measure_defaults(
        {'kind': 'balance_goal', **settings}), context={'stored_goal': stored_goal}).model_dump(mode='json', exclude={'kind'})
    if target.get('value') is not None:
        resolved.pop('amount', None)  # the target number is the canonical amount on a line
    return resolved


def _later(a, b):
    return b if a is None or b is not None and str(b) > str(a) else a


def _earlier(a, b):
    return b if a is None or b is not None and str(b) < str(a) else a


def _overlap(x, y):
    start, end = _later(x[0], y[0]), _earlier(x[1], y[1])
    return start is None or end is None or str(start) < str(end)


def _spans(rule, lines, policy=None):
    """Comparable effective dates; a policy envelope cannot grant precedence to an inactive line."""
    out = []
    for line in lines:
        a, b = when(rule, line)
        if policy is not None:
            a, b = _later(policy.get('starts_on'), a), _earlier(policy.get('ends_on'), b)
        out.append(('' if a is None else str(a), '￿' if b is None else str(b)))
    return out


def _meets(x, y):
    return max(x[0], y[0]) < min(x[1], y[1])


def _pairs(members, spans):
    """(k, n), k before n in `members`, whose dates overlap: a sweep by start date, so members on dates that never meet
    are never compared (shortcut: members that all overlap still make every pair — that many pairs is the answer)."""
    at, active, out = {m: i for i, m in enumerate(members)}, [], []
    for m in sorted(members, key=lambda m: spans[m][0]):
        active = [a for a in active if spans[a][1] > spans[m][0]]  # ended before m starts: meets nothing later either
        out += [(a, m) if at[a] < at[m] else (m, a) for a in active if _meets(spans[a], spans[m])]
        active.append(m)
    return out


@lru_cache(maxsize=8192)
def _valid(text, stored_goal=True, *, resolved_catalogue_line=True):
    """A stored definition through the old schemas, including historical zero prohibitions."""
    definition = json.loads(text)
    rule = definition.get('rule') if isinstance(definition, dict) else None
    rule = rule if isinstance(rule, dict) else {}
    consecutive = ('max_consecutive_days', 'max_consecutive_weekends')
    legacy_zero = rule.get('kind') in consecutive and rule.get('maximum') == 0
    zero_lines = []
    if legacy_zero:
        rule['maximum'] = 1  # Stored zero prohibitions remain readable; authored consecutive limits stay positive.
    if rule.get('kind') == 'catalogue' and isinstance(rule.get('id'), str) and isinstance(rule.get('catalogue_version', 1), int):
        entry = _entry(rule)
        lines = rule.get('lines')
        if entry and 'max' in entry['numbers'] and isinstance(lines, list):
            for n, line in enumerate(lines):
                numbers = line.get('numbers') if isinstance(line, dict) else None
                maximum = numbers.get('max') if isinstance(numbers, dict) else None
                if not isinstance(maximum, dict) or maximum.get('value') != 0:
                    continue
                try:
                    slot = _slot(entry, 'max', rule, line, list(numbers))
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue  # The schema still reports malformed definitions below.
                if slot['kind'] in consecutive:
                    maximum['value'] = 1
                    zero_lines.append(n)
    valid = PolicyDefinition.model_validate(definition, context={
        'historical': True, 'resolved_catalogue_line': resolved_catalogue_line, 'stored_goal': stored_goal}).model_dump(mode='json')
    if legacy_zero:
        valid['rule']['maximum'] = 0
    for n in zero_lines:
        valid['rule']['lines'][n]['numbers']['max']['value'] = 0
    return valid


@lru_cache(maxsize=len(_MODELS))
def _defaults(kind):
    """The settings an old kind's schema writes when they are left out: a setting left out and its default are equal.
    Shared: never changed."""
    defaults = to_jsonable_python({f: i.get_default(call_default_factory=True) for f, i in _MODELS[kind].model_fields.items()
                               if not i.is_required()})
    if kind == 'allocation_overtime':
        defaults['volunteer_required'] = False
    return defaults


def resolved_settings(kind, configured):
    if kind == 'balance_goal':
        configured = _MODELS[kind].measure_defaults(configured)
    return {**_defaults(kind), **configured}


def _kinds(rule, line):
    entry = _entry(rule)
    keys = [k for k in (line.get('numbers') or {}) if k in entry['numbers']]
    return sorted({_slot(entry, k, rule, line, keys)['kind'] for k in keys})


def preserve_maximum_kind(rule, source, fragment):
    """Keep the source maximum's kind when a split removes a number that selected it."""
    if 'max' not in fragment['numbers']:
        return
    entry = _entry(rule)
    slots = entry['numbers']['max']
    if len(slots) < 2:
        return
    kind = _slot(entry, 'max', rule, source, source['numbers'])['kind']
    if _slot(entry, 'max', rule, fragment, fragment['numbers'])['kind'] == kind:
        return
    # Local settings select the source slot during validation and expansion.
    settings = fragment.setdefault('settings', {})
    for slot in slots:
        if slot['kind'] != kind:
            settings.pop(slot['kind'], None)
    settings.setdefault(kind, {})


def _measure_settings(entry, kind, settings, *, block=False, maximum=False):
    fields = entry['line_settings'][kind]
    if kind == 'allocation_preference':
        fields = [f for f in fields if f != 'count']
    if kind == 'balance_goal':
        fields = [f for f in fields if f not in FAIR_SHARE_DIALS]
    if kind == 'block_quota':
        omitted = set() if block else {'starts_on', 'ends_on'}
        if settings.get('metric') != 'weekends':
            omitted.update(('weekend_start', 'weekend_days'))
        legacy_maximum = maximum and settings.get('proration_bounds') is None
        if legacy_maximum or settings.get('proration_basis') == DEFAULT_QUOTA_PRORATION_BASIS:
            omitted.add('proration_basis')
        if legacy_maximum or settings.get('proration_weekdays') is None:
            omitted.add('proration_weekdays')
        # Opt-in settings (never line settings in the catalogue): absent, a legacy line measures exactly what it
        # measured before they existed.
        omitted.update(f for f in QUOTA_PRORATION_FIELDS if settings.get(f) is None)
        fields = [f for f in [*fields, *QUOTA_PRORATION_FIELDS] if f not in omitted]
    return {f: settings.get(f) for f in fields}


def measure(rule, line, block=False):
    """What a line counts: the settings (the defaults, the rule's, then the line's) of the old kinds its numbers write —
    a window, a metric, overtime, participation... Two lines measure the same thing only when these are equal. A quota's
    block is when it counts, like the line's dates, so it is left out unless `block`."""
    entry, settings = _entry(rule), _settings(rule, line)
    out = {}
    for k in _kinds(rule, line):
        given = resolved_settings(k, settings.get(k, {}))
        out[k] = _measure_settings(entry, k, given, block=block)
    return out


def when(rule, line):
    """(starts_on, ends_on) a line counts in: its dates, within its block when it is a quota."""
    start, end = line.get('starts_on'), line.get('ends_on')
    if 'block_quota' in _kinds(rule, line):
        block = _settings(rule, line).get('block_quota', {})
        start, end = _later(start, block.get('starts_on')), _earlier(end, block.get('ends_on'))
    return start, end


def line_validity(policy, line, day):
    """Counting validity within its source row; reach and lifecycle authority are separate facts."""
    start, end = when(policy['definition']['rule'], line)
    start, end = _later(start, policy.get('starts_on')), _earlier(end, policy.get('ends_on'))
    effective = 'ended' if end and str(end) <= str(day) else 'future' if start and str(start) > str(day) else 'active'
    return {'effective': effective, 'starts_on': start, 'ends_on': end}


def _where(rule, line):
    return [_canonical_tree(line.get('where')), sorted(line.get('weekdays') or range(7)), line.get('start_time') or '00:00',
            line.get('end_time') or '24:00', measure(rule, line)]


def duplicates(rule):
    """[(k, n)]: line indexes that are the same line — the same measure and numbers (which ones), who, where, days and
    hours, on overlapping dates. Lines measuring different things (a day, a week, a block; other days or hours, which
    change what a count counts) are never the same: they all apply."""
    lines, seen = rule.get('lines') or [], {}
    for n, line in enumerate(lines):
        partitions = sorted({b['precedence_partition'] for b in (line.get('source_bindings') or {}).values()})
        key = json.dumps([partitions, _canonical_tree(line.get('who')), sorted(line.get('numbers') or {}), *_where(rule, line), measure(rule, line, block=True)],
                         sort_keys=True, default=str)
        seen.setdefault(key, []).append(n)
    spans = _spans(rule, lines)
    return sorted((p for same in seen.values() if len(same) > 1 for p in _pairs(same, spans)), key=lambda p: (p[1], p[0]))


_LEAD_RULE_FIELDS = frozenset({'kind', 'id', 'catalogue_version', 'on', 'settings', 'lines'})
# Compared by meaning in `team_lead_line_keys`, or saying nothing about what the line requires.
_LEAD_LINE_FIELDS = frozenset({'id', 'who', 'where', 'weekdays', 'start_time', 'end_time', 'numbers', 'settings', 'starts_on', 'ends_on',
                               'note', 'source_bindings', 'source_default'})


def team_lead_line_keys(policy):
    """One key per line of a Team leads rule. Equal keys are one obligation: the same duties, people, dates, hours,
    settings and kinds of limit, so only the numbers can differ. The order of eligible groups is left out. Whatever else
    is written, such as a field of a newer version, is part of the key. Raises for a rule this version cannot read."""
    def rest(values, known):
        return {key: value for key, value in values.items()
                if key not in known and not key.startswith('_') and value not in (None, {}, [])}

    rule = policy['definition']['rule']
    if _entry(rule) is None:
        raise ValueError('This version does not know this rule')
    lines = rule.get('lines') or []
    keys = []
    for line, dates in zip(lines, _spans(rule, lines, policy)):
        settings, numbers = _settings(rule, line), line.get('numbers') or {}
        if any(not isinstance(number.get('value'), (int, float, type(None))) for number in numbers.values()):
            raise ValueError('A team lead limit needs a number')
        lead = resolved_settings('team_lead_requirement', settings.pop('team_lead_requirement', {}))
        lead.pop('selection_order', None)
        keys.append((_canonical_tree(line.get('who')), _where(rule, line)[:-1], dates, lead, settings,
                     [key for key in ('min', 'max') if has_value(line, key)],
                     rest({key: number if key not in ('min', 'max') else rest(number, ('value', 'level'))
                           for key, number in numbers.items()}, ()),
                     rest(line, _LEAD_LINE_FIELDS), rest(rule, _LEAD_RULE_FIELDS)))
    return keys


def has_value(line, key):
    """Whether a line sets this number: a value (or `apply`); a number with no value is an explicit None."""
    number = (line.get('numbers') or {}).get(key)
    return number is not None and (key == 'apply' or number.get('value') is not None)


def _weekly_workload(kind, settings):
    """Match the basic calendar-week workload measures across limit and quota slots."""
    if kind in ('max_duties', 'max_hours'):
        if settings['window'] == 'week' and settings.get('group_by', 'all') == 'all':
            metric = 'duties' if kind == 'max_duties' else 'scheduled_hours'
            return metric, 'include' if settings['include_overtime'] else 'exclude'
    elif kind == 'block_quota' and settings['window_alignment'] == 'calendar_week':
        metric = settings.get('metric')
        if (metric in ('duties', 'scheduled_hours') and not settings['assignment_type_ids']
                and not settings['participation'] and not settings['prorate_partial_windows']
                and not settings['prorate_department_days']
                and settings.get('workload_mode') is None and settings.get('proration_bounds') is None
                and (settings.get('comparison') == 'maximum'
                     or (settings.get('proration_basis') == DEFAULT_QUOTA_PRORATION_BASIS
                         and settings.get('proration_weekdays') is None))):
            return metric, settings['overtime']
    return None


def _group(rule, line, k, keys, *, default_partition=None):
    """A number's group key: the line's where, days, hours and what number `k` counts there (the old kind it writes
    beside `keys` and that kind's settings, a quota's block aside). Lines share a number only within one group."""
    entry = _entry(rule)
    slot = _slot(entry, k, rule, line, keys)
    kind = slot['kind']
    settings = _settings(rule, line)
    given = resolved_settings(kind, settings.get(kind, {}))
    counts = _measure_settings(entry, kind, given, maximum=k == 'max')
    if kind == 'allocation_overtime':
        counts.pop('volunteer_required', None)  # Volunteering changes permission, not the duty a line applies to.
    bindings = line.get('source_bindings') or {}
    partition = (bindings.get(k) or {}).get('precedence_partition')
    weekly = _weekly_workload(kind, {**given, **slot['fixed']})
    numbers = line.get('numbers') or {}
    if (weekly is None and kind == 'block_quota' and k not in numbers
            and 'max' in numbers and not settings.get('block_quota')):
        limit = _slot(entry, 'max', rule, line, list(numbers))
        limit_kind = limit['kind']
        weekly = _weekly_workload(limit_kind, resolved_settings(
            limit_kind, {**settings.get(limit_kind, {}), **limit['fixed']}))
    if weekly is not None:
        kind, counts = 'weekly_workload', weekly
        if k not in numbers:
            partitions = {pin['precedence_partition'] for key, pin in bindings.items() if key in numbers}
            if len(partitions) == 1:
                partition = next(iter(partitions))
    if partition is None:
        partition = default_partition
    return json.dumps([partition, _canonical_tree(line.get('where')), sorted(line.get('weekdays') or range(7)), line.get('start_time') or '00:00',
                       line.get('end_time') or '24:00', kind, counts], sort_keys=True, default=str)


def _by_number(rule):
    """{(number, group key): [line indexes]}: the lines that set a number (a value or an explicit None) with the same
    where, days, hours and what it counts (`_group`)."""
    entry, out = _entry(rule), {}
    for n, line in enumerate(rule.get('lines') or []):
        keys = [k for k in (line.get('numbers') or {}) if k in entry['numbers']]
        for k in keys:
            out.setdefault((k, _group(rule, line, k, keys)), []).append(n)
    return out


def strength_of(number):
    """A number's own strength: blank is None, one left out or unknown is a must, never advice."""
    level = number.get('level', 'mandatory')
    return level if level is None or level in LEVELS else 'mandatory'


def _strength_takes_over(policy, entry, by_number=None):
    """takes_over(number, broad line, narrow line): whether their strengths let the narrower line replace the number.
    A must and advice never replace each other. A strength left blank counts as what the line can take from its broader
    lines (`_levels`), never as equal to any: nothing that can only be advice replaces what can only be a must."""
    rule = policy['definition']['rule']
    lines, shared, known = rule.get('lines') or [], {}, {}

    def strengths(n, k):
        if (n, k) not in known:
            level = strength_of(lines[n]['numbers'][k])
            if level is None:
                if not shared:
                    shared.update(broader=_broader_levels(lines, by_number or _by_number(rule)), sources=_source_lines(policy),
                                  keys=[source_key(policy, line) for line in lines], groups={})
                slot = _slot(entry, k, rule, lines[n], list(lines[n]['numbers']))
                known[n, k] = {found for found, _ in _levels(lines, n, k, shared['broader'], entry, slot, shared['sources'],
                                                             shared['keys'], shared['groups'])}
            else:
                known[n, k] = {level}
        return known[n, k]

    def takes_over(k, broad, narrow):
        level, higher = (strength_of(lines[n]['numbers'][k]) for n in (broad, narrow))
        if level is not None and higher is not None:
            return (level == 'mandatory') == (higher == 'mandatory')
        return strengths(broad, k) != {'mandatory'} or 'mandatory' in strengths(narrow, k)
    return takes_over


def outranking_by_number(policy):
    """{(line index, number): [winning line indexes]} — blank inherits reviewed: a more specific line
    replaces a broader line's number only when it sets that number itself (a value, or None to remove it), with the same
    where, days, hours and measure on overlapping dates and a strength that lets it (`_strength_takes_over`); a number it
    leaves blank stays the broader line's, from the nearest tier that sets it. A strength that differs from person to
    person is decided at the moment (`_expand`). Safety entries: none (every line applies, the strictest binds)."""
    rule = policy['definition']['rule']
    entry = _entry(rule)
    lines = rule.get('lines') or []
    if len(lines) < 2:
        return {}
    tiers = [tier(line) for line in lines]
    if len(set(tiers)) < 2:
        return {}
    spans, out, by_number = _spans(rule, lines, policy), {}, _by_number(rule)
    takes_over = _strength_takes_over(policy, entry, by_number)
    for (k, _), group in by_number.items():
        if _slot(entry, k, rule, lines[group[0]], list(lines[group[0]].get('numbers') or {}))['kind'] in NEVER_OVERRIDDEN:
            continue
        for n, w in _pairs(group, spans):
            if tiers[n] == tiers[w]:
                continue
            if tiers[n] > tiers[w]:
                n, w = w, n
            if entry['id'] == 'allocation_order' and k == 'session_priority' or takes_over(k, n, w):
                out.setdefault((n, k), []).append(w)
    return {key: sorted(winners) for key, winners in sorted(out.items())}


def winning_today(policy, would, by_number=None, *, always=False):
    """{(line index, number): {winning line index: the people it takes the number from today}}: `outranking_by_number` says
    which line can win, this who does, as `_expand` decides it at the moment. `would`: the people each line holds for today
    alone (line id -> set). A must gives way only to a line that is a must for that person today; `always`: only to one that
    is a must whichever broader line it takes its strength from, on any date and for anyone."""
    rule = policy['definition']['rule']
    entry, lines = _entry(rule), rule.get('lines') or []
    beaten = outranking_by_number(policy) if by_number is None else by_number
    broader = (_broader_levels(lines, _by_number(rule)) if any(strength_of(number) is None for line in lines
               for number in (line.get('numbers') or {}).values()) else {})

    def fallback(n, k):
        slot = _slot(entry, k, rule, lines[n], list(lines[n]['numbers']))
        return not slot['advisory'] and 'mandatory' in entry['levels']

    def must(n, k, person, loser=False):
        level = strength_of(lines[n]['numbers'][k])
        if level is not None:
            return level == 'mandatory'
        if always:
            found = {strength_of(lines[w]['numbers'][k]) == 'mandatory' for w in broader.get((n, k), ())}
            return (True in found or fallback(n, k)) if loser else False not in found and fallback(n, k)
        above = [w for w in broader.get((n, k), ()) if person in would.get(lines[w]['id'], ())]
        if above:
            nearest = max(tier(lines[w]) for w in above)
            return any(strength_of(lines[w]['numbers'][k]) == 'mandatory' for w in above if tier(lines[w]) == nearest)
        return fallback(n, k)
    out = {}
    for (n, k), winners in beaten.items():
        decided = entry['id'] == 'allocation_order' and k == 'session_priority'
        for w in winners:
            shared = would.get(lines[n]['id'], set()) & would.get(lines[w]['id'], set())
            if not decided and None in (strength_of(lines[n]['numbers'][k]), strength_of(lines[w]['numbers'][k])):
                shared = {person for person in shared if must(w, k, person) or not must(n, k, person, loser=True)}
            out.setdefault((n, k), {})[w] = shared
    return out


def outranking(policy, *, by_number=None):
    """{line index: [winning line indexes]} — the lines a more specific line takes at least one number from."""
    out = {}
    for (n, _), wins in (outranking_by_number(policy) if by_number is None else by_number).items():
        out.setdefault(n, set()).update(wins)
    return {n: sorted(w) for n, w in sorted(out.items())}


def line_relations(policy, would=None):
    """Editor provenance from the same groups, date spans and expansion used by active_rules."""
    rule = policy['definition']['rule']
    lines = rule.get('lines') or []
    tiers = [tier(line) for line in lines]
    if len(set(tiers)) < 2:
        return {}
    takes_over = _strength_takes_over(policy, _entry(rule))
    broader = [[] for _ in lines]
    for left, right in _pairs(range(len(lines)), _spans(rule, lines, policy)):
        if tiers[left] < tiers[right]:
            broader[right].append(left)
        elif tiers[right] < tiers[left]:
            broader[left].append(right)
    out, groups = {}, {}
    def group(n, key):
        if (n, key) not in groups:
            line = lines[n]
            groups[n, key] = _group(rule, line, key, list(line['numbers']))
        return groups[n, key]
    for n, line in enumerate(lines):
        candidates = []
        strictest = {}
        for k in broader[n]:
            other = lines[k]
            if would is not None and not (would.get(line['id'], set()) & would.get(other['id'], set())):
                continue
            shared = set(line['numbers']) & set(other['numbers'])
            if not shared:
                continue
            same_where = (_canonical_tree(line.get('where')) == _canonical_tree(other.get('where'))
                and sorted(line.get('weekdays') or range(7)) == sorted(other.get('weekdays') or range(7))
                and line.get('start_time', '00:00') == other.get('start_time', '00:00')
                and line.get('end_time', '24:00') == other.get('end_time', '24:00'))
            same_settings = all(group(n, key) == group(k, key) for key in shared)
            strength = {key: other['numbers'][key].get('level', 'mandatory') for key in shared}
            same_strength = all(takes_over(key, k, n) for key in shared)
            safety = any(_slot(_entry(rule), key, rule, line, list(line['numbers']))['kind'] in NEVER_OVERRIDDEN for key in shared)
            reason = ('safety' if safety else 'where_differs' if not same_where else
                      'settings_differ' if not same_settings else 'strength_differs' if not same_strength else None)
            effective = {}
            for key in shared:
                values = [source['numbers'][key].get('value') for source in (line, other)
                          if source['numbers'][key].get('value') is not None]
                if key == 'max' and values and reason is not None:
                    effective[key] = min(values)
                elif key == 'min' and values and reason is not None:
                    effective[key] = max(values)
                else:
                    effective[key] = line['numbers'][key].get('value')
                    if effective[key] is None and values:
                        effective[key] = values[0]
                if reason is not None and key in {'min', 'max'}:
                    strictest.setdefault(key, []).extend(values)
            candidates.append((reason is None, same_where, same_settings, tiers[k], -k,
                {'line_id': other['id'], 'line_no': k + 1, 'overrides': reason is None, 'reason': reason,
                 'fix': 'match_strength' if reason == 'strength_differs' else 'match_settings' if reason == 'settings_differ' and same_where else None,
                 'default_settings': deepcopy(_settings(rule, other)), 'default_severity': strength,
                 'effective_numbers': effective, 'both_apply': reason is not None}))
        if candidates:
            relation = max(candidates, key=lambda x: x[:-1])[-1]
            if relation['reason'] is not None:
                for key, values in strictest.items():
                    if key == 'max' and values:
                        relation['effective_numbers'][key] = min(values)
                    elif key == 'min' and values:
                        relation['effective_numbers'][key] = max(values)
            out[line['id']] = relation
    return out


def default_line_strengths(rule, given, previous_ids=(), would=None):
    """New lines inherit omitted settings and levels; explicit measures and historical lines keep their meaning."""
    lines = deepcopy(given)
    normalized = [RuleLine.model_validate(line).model_dump(mode='json') for line in lines]
    policy = {'id': 'preview', 'definition': {'rule': {**rule, 'lines': normalized}},
              'starts_on': None, 'ends_on': None}
    relations = line_relations(policy, would)
    changed = False
    for n, line in enumerate(lines):
        relation = relations.get(line['id'])
        if (line['id'] not in previous_ids and not line.get('settings')
                and line.get('measure') is None and line.get('period') is None and relation
                and relation['reason'] in (None, 'settings_differ', 'strength_differs')):
            line['settings'] = deepcopy(relation['default_settings'])
            if line['settings'] != normalized[n]['settings']:
                normalized[n] = RuleLine.model_validate(line).model_dump(mode='json')
                changed = True
    if changed:
        relations = line_relations(policy, would)
    for line in lines:
        relation = relations.get(line['id'])
        if line['id'] in previous_ids or not relation or relation['reason'] not in (None, 'strength_differs'):
            continue
        for key, number in line['numbers'].items():
            if number.get('level') is None and key in relation['default_severity']:
                number['level'] = relation['default_severity'][key]
    return lines


def both_apply(policy, *, same=None, include_safety=False):
    """[(k, n)]: lines of equal tier that set the same number (with a value) with the same where and measure on
    overlapping dates — neither is more specific, so both apply to anyone both name (a rank and a #tag). The same line
    twice aside (`duplicates`). Include safety to report matching numbers that bind across tiers too."""
    rule = policy['definition']['rule']
    lines = rule.get('lines') or []
    same = set(duplicates(rule) if same is None else same)
    tiers, spans, out = [tier(line) for line in lines], _spans(rule, lines, policy), set()
    entry = _entry(rule)
    for (number, _), group in _by_number(rule).items():
        first = lines[group[0]]
        if include_safety and _slot(entry, number, rule, first, list(first['numbers']))['kind'] in NEVER_OVERRIDDEN:
            out.update(p for p in _pairs([n for n in group if has_value(lines[n], number)], spans) if p not in same)
            continue
        together = {}  # person lines only meet lines naming one of their people; other lines meet their own tier
        for n in group:
            if has_value(lines[n], number):
                for key in named_people(lines[n]) if tiers[n] == 3 else [tiers[n]]:
                    together.setdefault(key, []).append(n)
        out.update(p for members in together.values() for p in _pairs(members, spans) if p not in same)
    return sorted(out)


def weaker_lines(policy, would):
    """[(n, k, numbers)]: a more specific safety line that allows more than a broader one counting the same, for somebody both
    reach today (`would`: line id → people). Safety lines all apply, so the broader number holds there. The one reading, for
    Needs attention and the check as you edit."""
    from packages.contracts.schemas import line_key
    rule = policy['definition']['rule']
    entry, lines = _entry(rule), rule.get('lines') or []
    tiers = [tier(line) for line in lines]
    if not entry['safety'] or len(set(tiers)) < 2:
        return []
    # Where, days, hours and what a line counts; how specific its who is.
    same = {}
    for n, line in enumerate(lines):
        counted = line_key(rule['id'], {**line, 'who': None}), json.dumps(measure(rule, line), sort_keys=True, default=str)
        same.setdefault(counted, {}).setdefault(tiers[n], []).append(n)
    kinds = [{key: _slot(entry, key, rule, line, line['numbers'])['kind'] for key in ('min', 'max') if has_value(line, key)} for line in lines]
    dates, out = {}, []

    def on(n):
        if n not in dates:
            dates[n] = when(rule, lines[n])
        return dates[n]
    for by_tier in same.values():
        for own, members in by_tier.items():
            broader = sorted(k for t, others in by_tier.items() if t < own for k in others)
            for n, k in ((n, k) for n in members for k in broader):
                # A more specific minimum cover counts a different pool, so it is a separate requirement.
                numbers = [key for key, kind in kinds[n].items() if kind in NEVER_OVERRIDDEN and kind == kinds[k].get(key)
                           and (lines[n]['numbers'][key]['value'] > lines[k]['numbers'][key]['value'] if key == 'max' else
                                kind != 'minimum_cover' and lines[n]['numbers'][key]['value'] < lines[k]['numbers'][key]['value'])]
                if numbers and would.get(lines[n]['id'], set()) & would.get(lines[k]['id'], set()) and _overlap(on(n), on(k)):
                    out.append((n, k, numbers))
    return sorted(out)


def inherited(policy, would=None):
    """{line id: {number: {value, level, from}}} — the numbers a line leaves blank and takes from a broader line that
    counts the same thing there (`_group`: where, days, hours and the measure the number would write on this line; the
    nearest tier that sets it, covering its people today when `would` — line id → people — is given), as the resolver
    applies them. A broader explicit None leaves nothing to take; a broader line measuring something else (a daily
    limit beside a block quota) is not inherited — it applies on its own. So does a number beside a line that only
    applies something else, such as "no duties before leave": that line has no such number to leave blank."""
    from .conditions import effective_severity

    rule = policy['definition']['rule']
    entry = _entry(rule)
    lines = rule.get('lines') or []
    tiers = [tier(line) for line in lines]
    if len(set(tiers)) < 2:
        return {}
    numbers = [set(line.get('numbers') or {}) for line in lines]
    differing = set.union(*numbers) - set.intersection(*numbers)
    possible = [key for key in entry['numbers'] if key != 'apply' and key in differing]
    if not possible:
        return {}
    spans, out, sets, held = _spans(rule, lines, policy), {}, {}, {}
    for (k, group), members in _by_number(rule).items():  # (group, number, tier): the lines that set it, in order
        for w in members:
            sets.setdefault((group, k, tiers[w]), []).append(w)

    def holding(bucket, mine):
        """The lines of a bucket holding for at least one of `mine` today, in order (by person, built once)."""
        if bucket not in held:
            held[bucket] = {}
            for w in sets[bucket]:
                for p in would.get(lines[w]['id'], ()):
                    held[bucket].setdefault(p, []).append(w)
        return sorted({w for p in mine for w in held[bucket].get(p, ())})
    for n, line in enumerate(lines):
        mine = (would or {}).get(line['id'])
        keys = [k for k in (line.get('numbers') or {}) if k in entry['numbers']]
        only = _slot(entry, 'apply', rule, line, keys)['kind'] if keys == ['apply'] else None
        for k in possible:
            if k in (line.get('numbers') or {}) or only and _slot(entry, k, rule, line, keys + [k])['kind'] != only:
                continue
            group = _group(rule, line, k, keys + [k])  # what this number would count on this line
            for t in range(tiers[n] - 1, 0, -1):  # the nearest tier that sets it; within it, the first line
                bucket = (group, k, t)
                if bucket not in sets:
                    continue
                src = next((w for w in (holding(bucket, mine) if mine else sets[bucket]) if _meets(spans[n], spans[w])), None)
                if src is not None:
                    if has_value(lines[src], k):
                        source = lines[src]
                        number = source['numbers'][k]
                        slot = _slot(entry, k, rule, source, source['numbers'])
                        level = effective_severity(slot['kind'], number.get('level', 'mandatory'), advisory_slot=slot['advisory'])
                        out.setdefault(line['id'], {})[k] = {**number, 'level': level, 'from': source['id']}
                    break
    return out


def contradictions(policy, would=None):
    """[(line index, the inherited numbers at fault, inherited(…) of that line)]: a blank number taken from a broader
    line that contradicts the line's own, min ≤ target ≤ max read on effective numbers (a "max 0" taking a minimum).
    The one reading, for Needs attention and the check as you edit. Safety numbers are never taken over: every line holds
    as it stands, so "no maximum" on one changes nothing (rule_conflicts.cannot_be_met names the pairs that clash)."""
    from packages.contracts.rule_catalogue import number_range_errors
    rule = policy['definition']['rule']
    entry, lines, out = _entry(rule), rule.get('lines') or [], []
    by_id = {line['id']: line for line in lines}
    got_all = inherited(policy, would)
    for n, line in enumerate(lines):
        got = {k: v for k, v in got_all.get(line['id'], {}).items()
               if _slot(entry, k, rule, by_id[v['from']], list(by_id[v['from']]['numbers']))['kind'] not in NEVER_OVERRIDDEN}
        numbers = {**{k: v['value'] for k, v in got.items()}, **{k: v['value'] for k, v in line['numbers'].items() if has_value(line, k)}}
        bad = sorted(k for k in got if k in ('min', 'target', 'max'))
        if bad and number_range_errors(numbers):
            out.append((n, bad, got))
    return out


def _broader_levels(lines, by_number):
    """Shared explicit-level candidates per blank number/group/tier; the evaluator resolves dated membership."""
    tiers, out = [tier(line) for line in lines], {}
    for (k, _), group in by_number.items():
        first = {}
        for w in group:
            if has_value(lines[w], k) and lines[w]['numbers'][k].get('level', 'mandatory') is not None:
                first.setdefault(tiers[w], []).append(w)
        candidates = {t: tuple(w for lower in sorted(first, reverse=True) if lower < t for w in first[lower]) for t in (2, 3)}
        for n in group:
            if lines[n]['numbers'][k].get('level', 'mandatory') is not None:
                continue
            below = [t for t in first if t < tiers[n]]
            if below:
                out[(n, k)] = candidates[tiers[n]]
    return out


def _levels(lines, n, k, broader, entry, slot, sources, keys, groups):
    """Fixed-level copies, selected at evaluation time from matching, dated source lines."""
    from .conditions import effective_severity

    if effective_severity(slot['kind'], None, advisory_slot=slot['advisory']) == 'mandatory':
        return [('mandatory', None)]
    number = lines[n]['numbers'][k]
    if strength_of(number) is not None:
        return [(strength_of(number), None)]
    fallback = 'medium' if slot['advisory'] or 'mandatory' not in entry['levels'] else 'mandatory'
    if entry['id'] == 'allocation_order' and k == 'session_priority':
        fallback = entry['default_line']['numbers'][k]['level']
    mine = sources[keys[n]]
    group_key = (id(broader.get((n, k))), mine['starts_on'], mine['ends_on'])
    if group_key not in groups:
        candidates = tuple(w for w in broader.get((n, k), ()) if _overlap((mine['starts_on'], mine['ends_on']),
                                                                       (sources[keys[w]]['starts_on'], sources[keys[w]]['ends_on'])))
        groups[group_key] = (candidates, tuple(keys[w] for w in candidates))
    candidates, references = groups[group_key]
    levels = {strength_of(lines[w]['numbers'][k]) for w in candidates}
    # An everyone line covering this line's complete dates guarantees that fallback cannot be reached.
    covers = any(not (lines[w].get('who') or {}).get('conditions')
                 and (not sources[keys[w]]['starts_on'] or mine['starts_on'] and sources[keys[w]]['starts_on'] <= mine['starts_on'])
                 and (not sources[keys[w]]['ends_on'] or mine['ends_on'] and mine['ends_on'] <= sources[keys[w]]['ends_on']) for w in candidates)
    if not covers:
        levels.add(fallback)
    if len(levels) == 1:
        return [(next(iter(levels)), None)]
    mine.setdefault('inherit', {})[k] = {'sources': references, 'fallback': fallback}
    return [(level, f'{keys[n]}#{k}#{level}') for level in LEVELS if level in levels]


def source_key(policy, line):
    return f"{policy.get('_catalogue_source_id', policy['id'])}:{line['id']}"


def source_lines(policy):
    """Original line applicability, including None-only lines; shared once across all numeric copies."""
    if '_catalogue_sources' in policy:
        return policy['_catalogue_sources']
    text = json.dumps(policy, sort_keys=True, default=str)
    copies = _expanded(text)
    return copies[0]['_catalogue_sources'] if copies else _sources(text)


@lru_cache(maxsize=64)
def _sources(text):
    policy = json.loads(text)
    return _source_lines(policy)


def _source_lines(policy):
    rule = policy['definition']['rule']
    out = {}
    for n, line in enumerate(rule.get('lines') or []):
        a, b = when(rule, line)
        out[source_key(policy, line)] = {'id': line.get('_source_identity', line['id']), 'policy_id': policy['id'],
            'line': line.get('_source_index', n), 'tier': tier(line),
            'starts_on': _later(policy.get('starts_on'), a), 'ends_on': _earlier(policy.get('ends_on'), b),
            'definition': {'scope': scope_of(line)}, 'numbers': line.get('numbers') or {},
            'whole_person': unconditional_people(line)}
    return out


def expand(policy, outrank=True, *, stored_goal=True):
    """The copies a catalogue rule's lines make, in the order checks read them (minimums, maximums, targets, …).
    Each call gets its own copies (definition, scope and rule dicts); equal rules are built once. `outrank=False`:
    each line as it would read alone (what a more specific line takes from it)."""
    out = []
    for c in _expanded(json.dumps(policy, sort_keys=True, default=str), outrank, stored_goal):
        d = c['definition']
        has_template = '_v2_template_line' in c
        template = c.get('_v2_template_line')
        item = {k: v for k, v in c.items() if k not in ('_v2_template_line', '_v2_base_exclusions')}
        scope = and_scope_conditions(d['scope'], policy.get('_v2_base_exclusions') or [])
        out.append({**item, 'template_line': (deepcopy(template) if template is not None else {}) if has_template else dict(c['template_line']),
                    **({'_apply_quality': dict(c['_apply_quality'])} if '_apply_quality' in c else {}),
                    'definition': {**d, 'scope': scope, 'rule': dict(d['rule'])}})
    return out


def prepare_catalogue_rule(policy):
    # Cross-tier overlap can be quadratic. Prime its primitive definitions without computing precedence.
    lines = policy['definition']['rule'].get('lines') or []
    outrank = len({tier(line) for line in lines}) <= 1
    _expanded(json.dumps(policy, sort_keys=True, default=str), outrank, True)


@lru_cache(maxsize=64)
def _expanded(text, outrank=True, stored_goal=True):
    return tuple(_expand(json.loads(text), outrank, stored_goal))


def _expand(policy, outrank=True, stored_goal=True):
    d = policy['definition']
    rule = d['rule']
    if not rule.get('on', True):
        return []
    entry = _entry(rule)
    lines = rule.get('lines') or []
    sources = _source_lines(policy)
    source_keys = [source_key(policy, line) for line in lines]
    level_groups = {}
    beaten = outranking_by_number(policy) if outrank else {}
    blank = any(v.get('level', 'mandatory') is None for line in lines for v in (line.get('numbers') or {}).values())
    broader = _broader_levels(lines, _by_number(rule)) if blank else {}
    # A must gives way only to a line whose strength, its own or the one it takes at that moment, is a must too.
    # Allocation order still lets advice replace a place.
    keeps_must = {k for _, k in beaten if blank and not (entry['id'] == 'allocation_order' and k == 'session_priority')}
    winner_levels = {(w, k): dict(_levels(lines, w, k, broader, entry,
        _slot(entry, k, rule, lines[w], list(lines[w]['numbers'])), sources, source_keys, level_groups))
        for w, k in sorted({(w, k) for (_, k), winners in beaten.items() if k in keeps_must for w in winners
                            if lines[w]['numbers'][k].get('level', 'mandatory') is None})}
    live_zero_lines = set(policy.get('_live_zero_line_ids', ()))
    plans = []  # per line: {(kind, fixed, level, winners): [first key, [(slot, value, key)]]}
    for n, line in enumerate(lines):
        settings, groups, keys = _settings(rule, line), {}, list(line.get('numbers') or {})
        lead_bounds = policy.get('_lead_count_sources', {}).get(line.get('_source_identity', line['id']), {})
        # Two bounds that cannot both hold need a copy each: one rule cannot state a minimum above its maximum.
        split_bounds = ({'min', 'max'} <= lead_bounds.keys()
                        and lead_bounds['min']['bound']['value'] > lead_bounds['max']['bound']['value'])
        for key in NUMBER_ORDER:
            if not has_value(line, key):  # blank inherits; an explicit None writes nothing (and outranks the number)
                continue
            number = line['numbers'][key]
            slot = _slot(entry, key, rule, line, keys)
            for level, selector in _levels(lines, n, key, broader, entry, slot, sources, source_keys, level_groups):
                if policy.get('_zero_max_projection') and (key != 'max' or level != 'mandatory'):
                    continue
                if key == 'max' and level == 'mandatory' and line['id'] in live_zero_lines:
                    continue
                bg = settings.get('balance_goal') or {}
                mandatory_share_cap = (slot['kind'] == 'balance_goal'
                                       and bg.get('distribution') == 'share'
                                       and bg.get('share_bound') == 'maximum')
                if slot['advisory'] and level == 'mandatory' and not mandatory_share_cap:
                    raise ValueError(f"{entry['name']}: a {key.replace('_', ' ')} here is a preference, not mandatory")
                winners = tuple((w, None) for w in beaten.get((n, key), ()))
                if level == 'mandatory' and key in keeps_must:
                    winners = tuple((w, winner_levels.get((w, key), {}).get('mandatory')) for w, _ in winners
                                    if 'mandatory' in winner_levels.get((w, key), (strength_of(lines[w]['numbers'][key]),)))
                bound = lead_bounds.get(key)
                group = groups.setdefault((slot['kind'], json.dumps(slot['fixed'], sort_keys=True), level, winners, selector,
                                           key if split_bounds else None), [key, []])
                group[1].append((slot, bound['bound']['value'] if bound else number.get('value'), key))
        plans.append((settings, groups))
    if blank:  # a limit per calendar week takes one strength in each week (conditions._inherited_level)
        for n, line in enumerate(lines):
            for k, number in (line.get('numbers') or {}).items():
                if strength_of(number) is None and (inherit := sources[source_keys[n]].get('inherit', {}).get(k)):
                    kind = _slot(entry, k, rule, line, list(line['numbers']))['kind']
                    if (kind in ('max_duties', 'max_hours')
                            and resolved_settings(kind, _settings(rule, line).get(kind, {})).get('window') == 'week'):
                        inherit.update(window='week', hours=kind == 'max_hours')
    out = []
    for key in NUMBER_ORDER:
        for n, (line, (settings, groups)) in enumerate(zip(lines, plans)):
            for (kind, _, level, winners, selector, _), (first, numbers) in groups.items():
                if first == key:
                    copy = _copy(policy, line, n, kind, level, numbers, settings, winners, lines, sources, selector, stored_goal)
                    if copy is not None:
                        out.append(copy)
    return out


def _has_apply_limit(rule, level, line):
    return (line.get('apply_max_deficit') is not None and level != 'mandatory'
            and (rule['kind'] == 'block_quota' or rule['kind'] == 'allocation_preference' and rule.get('session_priority')))


def _apply_quality_line(policy, line):
    return {'policy_id': policy['id'], 'policy_revision': policy['revision'], 'policy_name': policy['name'],
            'line_id': line.get('_source_identity', line['id']), 'apply_max_deficit': line['apply_max_deficit']}


def _replaced_throughout(direct, lines, sources, policy, line):
    """The person lines of `direct` that replace `line` on every day it holds, alone or one after the other, and their people.
    A person line with other dates replaces it on its own days only: before and after them the broader number still holds."""
    def held(row):
        source = sources[source_key(policy, row)]
        return str(source['starts_on'] or ''), str(source['ends_on'] or '\uffff')

    first, last = held(line)
    named, spans = {w: named_people(lines[w]) for w in direct}, {}
    for w in direct:
        for person in named[w]:
            spans.setdefault(person, []).append(held(lines[w]))

    people = {person for person, days in spans.items() if covers_throughout(days, first, last)}
    return {w for w in direct if people.issuperset(named[w])}, sorted(people)


def _copy(policy, line, n, kind, level, numbers, settings, winners, lines, sources, selector, stored_goal=True):
    from .conditions import and_scope_conditions, effective_severity

    if line.get('_source_default_only') and (kind != 'block_quota' or not selector):
        return None
    d = policy['definition']
    advisory = any(slot['advisory'] for slot, _, _ in numbers)
    defaults = _entry(d['rule'])['default_settings'].get(kind, {}) if d['rule'].get('catalogue_version', 1) == 2 else {}
    body = {**defaults, **settings.get(kind, {}), 'kind': kind}
    if kind == 'allocation_overtime':
        body.setdefault('volunteer_required', False)  # Missing persisted settings retain pre-volunteer behaviour.
        if pins := line.get('overtime_pins'):
            # A grouped holder is a reference for editing. Permission is
            # still conditional on the original limits of this particular line.
            required = body.get('required_policy_ids', [])
            body['required_policy_ids'] = list(dict.fromkeys(
                [pin for pin, holder in pins.items() if holder in required]
                + [i for i in required if i not in pins.values()]))
    for slot, value, _ in numbers:
        body.update(slot['fixed'])
        if slot['field']:
            body[slot['field']] = int(value) if float(value).is_integer() else value
    if (body.get('strict_weekly_group') is not None and has_value(line, 'session_priority')
            and not any(key == 'session_priority' for _, _, key in numbers)):
        del body['strict_weekly_group']
    if (body.get('order_scope') and body.get('order_scope') != 'location' and has_value(line, 'session_priority')
            and not any(key == 'session_priority' for _, _, key in numbers)):
        del body['order_scope']
    if (body.get('trainee_place') is not None and has_value(line, 'session_priority')
            and not any(key == 'session_priority' for _, _, key in numbers)):
        # A separately scored personal priority does not carry the supervised places.
        del body['trainee_place']
        body.pop('count', None)
    if not stored_goal and body.get('trainee_place') is not None and level == 'mandatory':
        raise ValueError('Ranked trainee rounds are scored in order. Choose an advisory strength.')
    if kind == 'balance_goal' and body.get('aim') == RANKED_TURNS:
        # A strict order has no strength: any level it inherits becomes the order itself, never a weighted score.
        if level == 'off':
            raise ValueError('Ranked fair turns are a strict order and cannot be turned off by strength')
        level = 'mandatory'
    starts_on, ends_on = _later(policy.get('starts_on'), line.get('starts_on')), _earlier(policy.get('ends_on'), line.get('ends_on'))
    if kind == 'block_quota':
        # Validate the configured block before intersection: an inactive line cannot hide a malformed quota.
        body['starts_on'] = body.get('starts_on') or line.get('starts_on') or policy.get('starts_on')
        body['ends_on'] = body.get('ends_on') or line.get('ends_on') or policy.get('ends_on')
    definition = {'scope': scope_of(line), 'severity': 'mandatory' if level == 'mandatory' else 'advisory',
                  'strength': 'medium' if level == 'mandatory' else level,
                  'balance_between_people': d.get('balance_between_people', True),
                  'exception_allowed': bool(d.get('exception_allowed')) and not advisory, 'rule': body,
                  'merged_ids': list(d.get('merged_ids') or []), 'calendar_entry_id': line.get('calendar_entry_id')}
    valid = _valid(json.dumps(definition, sort_keys=True, default=str), stored_goal)
    quota_window = None
    if kind == 'block_quota':
        block = valid['rule']
        quota_window = (block['starts_on'], block['ends_on'])
        a, b = _later(block['starts_on'], starts_on), _earlier(block['ends_on'], ends_on)
        if b is not None and str(a) >= str(b):
            return None  # Valid ranges with no shared day impose no quota; their source records remain available.
        # A nonempty clipped period must still contain its configured complete rolling window.
        valid = _valid(json.dumps({**valid, 'rule': {**block, 'starts_on': a, 'ends_on': b}}, sort_keys=True, default=str))
        if selector and b is not None:
            sources[source_key(policy, line)]['inherit'][numbers[0][2]]['block'] = (a, b)
    if line.get('_source_default_only'):
        return None
    if (kind == 'block_quota' and valid['rule'].get('workload_mode') == 'exact'
            and (policy.get('_zero_max_projection') or line['id'] in policy.get('_live_zero_line_ids', ()))
            and all((line['numbers'].get(side) or {}).get('value') == 0 for side in ('min', 'max'))):
        # A delegated live zero deliberately projects just one side of the validated pair.
        # Enforce that side without claiming it establishes both bounds by itself.
        valid = {**valid, 'rule': {k: v for k, v in valid['rule'].items() if k != 'workload_mode'}}
    scope = valid['scope']
    authored = line.get('_authored_selectors')
    display_scope = scope_of({**line, **authored}) if authored else None
    if winners:
        direct = {w for w, guard in winners if kind == 'block_quota' and guard is None and unconditional_people(lines[w])
                  and _slot(_entry(d['rule']), numbers[0][2], d['rule'], lines[w], list(lines[w]['numbers']))['kind'] == kind}
        direct, people = _replaced_throughout(direct, lines, sources, policy, line)
        dynamic = [guard or source_key(policy, lines[w]) for w, guard in winners if w not in direct]
        extra = ([{'field': 'person_ids', 'op': 'none', 'values': people}] if people else []) + (
            [{'field': OUTRANKED, 'op': 'none', 'values': dynamic}] if dynamic else [])
        scope = and_scope_conditions(scope, extra)
        if display_scope is not None:
            display_scope = and_scope_conditions(display_scope, extra)
    if selector:
        extra = [{'field': INHERITED_LEVEL, 'op': 'any', 'values': [selector]}]
        scope = and_scope_conditions(scope, extra)
        if display_scope is not None:
            display_scope = and_scope_conditions(display_scope, extra)
    return {**policy, 'kind': kind, 'starts_on': starts_on, 'ends_on': ends_on,
            **({'_authored_scope': display_scope} if display_scope is not None else {}),
            **({'_overtime_holders': settings[kind]['required_policy_ids']}
               if kind == 'allocation_overtime' and line.get('overtime_pins') and settings.get(kind, {}).get('required_policy_ids') else {}),
            **({'_quota_full_window': quota_window} if quota_window else {}),
            **({'_apply_quality': _apply_quality_line(policy, line)}
               if policy.get('id') and _has_apply_limit(valid['rule'], level, line) else {}),
            '_catalogue_sources': sources,
            **({'_advisory_catalogue_slot': True} if advisory and effective_severity(kind, 'advisory') == 'mandatory' else {}),
            # Conversion makes the original policy partition explicit; keep grouping metadata identical.
            **({'_fair_share_group': {'where': _group(d['rule'], line, numbers[0][2], list(line['numbers']),
                                                     default_partition=policy['id']),
                'who': _canonical_tree(line.get('who')), 'tier': tier(line),
                'source': source_key(policy, line)}} if kind == 'balance_goal' else {}),
            # A quota copy is one bound or one target, as `_parts` reads a range: no target fields of its own.
            'definition': {**valid, 'scope': scope, 'rule': {k: v for k, v in valid['rule'].items()
                                                             if kind != 'block_quota' or k not in ('target_amount', 'target_strength')}},
            'template_line': {'id': line.get('_source_identity', line['id']), 'line': line.get('_source_index', n),
                              'slot': '+'.join(k for _, _, k in numbers)}}


def unlimited_copies(policy, seen):
    """Reach only: a line that sets no limit (every number an explicit None) writes no copy for checks, yet it names
    people and sessions. One copy without a number for each line of `policy` whose id is not in `seen`."""
    rule = policy['definition']['rule']
    return [{**policy, 'starts_on': _later(policy.get('starts_on'), line.get('starts_on')),
             'ends_on': _earlier(policy.get('ends_on'), line.get('ends_on')), '_unlimited': True,
             'definition': {**policy['definition'], 'scope': scope_of(line), 'rule': {
                 'kind': next(iter(sorted(_kinds(rule, line))), 'catalogue')}},
             'template_line': {'id': line['id'], 'line': n, 'slot': '+'.join(line.get('numbers') or {})}}
            for n, line in enumerate(rule.get('lines') or []) if line['id'] not in seen]


def overtime_offer_context(data):
    """Prepare request-local rule copies and limits once for a batch of availability reads."""
    from .conditions import active_rules, tagged_rule_inputs
    from .generation import _overtime_limits, overtime_authority

    prepared = {key: value for key, value in data.items() if not key.endswith('_cache')}
    prepared.update(_qualification_cache={}, _person_dates_cache={}, _scope_interval_cache={}, _line_index_cache={})
    prepared['policies'] = bound_policies(prepared.get('policies') or [], context=prepared)
    prepared['_catalogue_v2_materialized'] = True
    prepared = tagged_rule_inputs(prepared)
    materialized = dict(prepared)
    prepared['_overtime_originals'] = {p['id']: p for p in prepared.get('policies') or []}
    prepared['policies'] = active_rules(prepared.get('policies') or [], context=prepared)
    if '_overtime_authority' not in prepared:
        departments = {p['department_id'] for p in prepared['policies']}
        prepared['_overtime_authority'] = [row for department in sorted(departments)
            for row in overtime_authority(materialized, data, department, ())[0]]
    standing = {}
    for policy in prepared['policies']:
        if policy['definition']['rule']['kind'] != 'allocation_overtime' or policy.get('_overtime_request'):
            continue
        standing.setdefault(('policy', policy['id']), []).append(policy)
        if line_id := (policy.get('template_line') or {}).get('id'):
            standing.setdefault(('line', line_id), []).append(policy)
    prepared['_overtime_standing'] = standing
    prepared['_overtime_offer_limits'] = _overtime_limits(prepared)
    return prepared


def resolved_overtime_offers(data, person_id, start, end, shift=None, *, prepared=None):
    """Eligibility reads the same dated, ranked lines as scheduling, before the volunteer gate.

    Without a duty, discover overlapping line windows; with a duty, require complete coverage. Request-generated
    offers cannot become a new eligibility source. Ordinary approved offers and converted source lines remain valid.
    """
    from .generation import allocation_policy_matches, overtime_requirement_windows, overtime_requirements_cover
    from .time import aware
    start, end = aware(start), aware(end)
    if prepared is None:
        prepared = overtime_offer_context(data)
    limits, out = prepared['_overtime_offer_limits'], []
    for policy in prepared['policies']:
        if policy['definition']['rule']['kind'] != 'allocation_overtime' or policy.get('_overtime_request'):
            continue
        if shift is not None:
            duty = {**shift, 'start': start.isoformat(), 'end': end.isoformat()}
            if (not allocation_policy_matches(prepared, policy, duty, person_id)
                    or not overtime_requirements_cover(prepared, limits, policy, duty, person_id)):
                continue
            windows = [(start, end)]
        else:
            windows = overtime_requirement_windows(prepared, limits, policy, person_id, start, end)
            if not windows:
                continue
        source = prepared['_overtime_originals'][policy['id']]
        template, rule = policy.get('template_line') or {}, source['definition']['rule']
        if rule['kind'] == 'catalogue':
            line = next((line for line in rule['lines'] if line.get('_source_identity', line['id']) == template.get('id')), None)
            if line is None:
                continue
        elif source.get('_v2_source_lines'):
            n = template.get('line', -1)
            indices = source.get('_v2_row_indices') or []
            index = indices.index(n) if n >= 0 and indices else n
            line = source['_v2_source_lines'].get(index, source['_v2_source_lines'].get(str(index)))
        else:
            from .rule_catalogue_migration import Kept, NAMESPACE, lines_of
            try:
                _, lines = lines_of(source)
                n = template.get('line')
                index = n + (0 if source['definition'].get('listed_only') else 1) if n is not None else 0
                line = lines[index]
            except Kept:
                import uuid
                # A mixed legacy OR cannot split into who/where; the frozen request retains its exact source gate.
                scope, body = policy['definition']['scope'], policy['definition']['rule']
                line = {'id': str(uuid.uuid5(NAMESPACE, f"{policy['id']}:{template.get('line', -1)}")),
                        'numbers': {'apply': {'level': policy['definition'].get('strength', 'medium')}},
                        'settings': {'allocation_overtime': {k: v for k, v in body.items() if k != 'kind'}},
                        'weekdays': scope.get('weekdays', list(range(7))), 'start_time': scope.get('start_time', '00:00'),
                        'end_time': scope.get('end_time', '24:00'), 'starts_on': policy.get('starts_on'), 'ends_on': policy.get('ends_on')}
        out.append({**policy, '_overtime_windows': windows,
                    '_overtime_line': {k: deepcopy(v) for k, v in line.items() if k in RuleLine.model_fields}})
    return out


# Needs attention: what the checks above find in the rules in force, with fixes. ------

ATTENTION = ('impossible', 'inherits', 'shadowed', 'both', 'weaker', 'duplicate', 'ending', 'counting_ends', 'calendar_day', 'nobody', 'blocks')


def counting_attention(policy):
    """Finite counting ends that leave later effective validity without an obligation."""
    rule = policy['definition']['rule']
    out = []
    for n, line in enumerate(rule.get('lines') or []):
        if 'block_quota' not in _kinds(rule, line):
            continue
        block = _settings(rule, line).get('block_quota', {})
        end = block.get('ends_on')
        validity_end = _earlier(policy.get('ends_on'), line.get('ends_on'))
        if end and (not validity_end or str(end) < str(validity_end)):
            out.append({'kind': 'counting_ends', 'line': n, 'line_id': line['id'],
                        'counting_end': str(end), 'validity_end': str(validity_end) if validity_end else None})
    return out


def _fix(kind, recommended=False, ops=(), **more):
    """One way to settle an issue: `ops` change lines ({line_id, remove}, {line_id, split}: its maximum on a line of its own,
    or {line_id, numbers / ends_on}); none = keep."""
    return {'kind': kind, 'recommended': recommended, 'ops': list(ops), **more}


def _ranked(fixes):
    """The recommended fix first. A mandatory limit the app ends has none: a person decides."""
    return sorted(fixes, key=lambda f: not f['recommended'])


ENDING_DAYS = 30


def ending_facts(line, day):
    """A line's last day, and the days from `day` until then: negative once it is over."""
    from datetime import date, timedelta
    last = date.fromisoformat(str(line['ends_on'])) - timedelta(days=1)
    return {'last_day': str(last), 'days': (last - date.fromisoformat(str(day))).days}


def attention(rows, would, today, findings=(), soon=ENDING_DAYS, planned=None, data=None):
    """Issues in the catalogue rules in force, each with a recommended fix and alternatives, in a stable order (kind,
    then the rule's catalogue order, then its lines). Read through the same checks as propose: `both_apply`,
    `duplicates`; `would` is the people each line holds for today alone (line id → set). Kinds:
    impossible (two staffing lines no session can meet together; `data`: the places and date sets they name),
    shadowed (every number replaced for everyone today), both (equal tiers both apply), weaker (a safety line that allows
    more than a broader one, which holds all the same; `covers`: the strictest such line for each number and, where it is
    shorter, its dates; `always`: for all of the line's people on every day; `today`: for how many of them today), duplicate,
    ending (its last day within `soon` days; also a mandatory limit the app ends that is over, or that a rota being
    planned outlasts: `planned`, the day after the last of them), calendar_day (a mandatory maximum of hours or duties
    in one day beside a minimum or target: it counts from midnight to midnight, not any 24 hours), nobody (valid today, holds for no one: keep, as dated memberships may change),
    blocks (mandatory lines have errors in rotas being planned, one issue per set of lines with
    the drafts inside: `findings` carry `workspace_id`, `workspace` and the validator's `rule_id`, `detail.line`).
    Words are the client's: an issue carries facts and line ids only."""
    from datetime import date, timedelta
    from .rule_conflicts import cannot_be_met
    from .validation import finding_observations
    order = {e: n for n, e in enumerate(CATALOGUE_BY_ID)}
    today = date.fromisoformat(str(today))
    out = []
    for row in sorted(rows, key=lambda r: order.get(r['definition']['rule']['id'], 0)):
        rule = row['definition']['rule']
        if not rule.get('on', True):
            continue
        entry, lines = _entry(rule), rule.get('lines') or []
        counting_ends = {warning['line']: warning for warning in counting_attention(row)}
        ids = [line['id'] for line in lines]
        index = {i: n for n, i in enumerate(ids)}
        people = [would.get(i, set()) for i in ids]
        active = [line_validity(row, line, today)['effective'] == 'active' for line in lines]
        running_out = limits_running_out(row, today, max(today + timedelta(days=soon + 2), planned or today))

        def issue(kind, at, facts=None, fixes=(), count=None, key=''):
            return {'id': f"{kind}:{row['id']}:{key or '+'.join(ids[n] for n in at)}", 'kind': kind, 'rule_id': row['id'],
                    'catalogue_id': rule['id'], 'lines': list(at), 'line_ids': [ids[n] for n in at], 'people': count,
                    'facts': facts or {}, 'fixes': _ranked(list(fixes))}
        for x in cannot_be_met(row, data or {}, today):
            # A person decides which number is right, so neither is recommended.
            at = [x['line'], *(o['line'] for o in x['others'])]
            out.append(issue('impossible', at, {'number': x['number'], 'need': x['need'], 'limits': [o['limit'] for o in x['others']], **({'from': x['first_day']} if x['later'] else {})}, fixes=[
                _fix(c['kind'], False, [{'line_id': ids[l['line']], 'numbers': l['numbers']} for l in c['lines']],
                     lines=[{'line_id': ids[l['line']], **{k: l[k] for k in ('number', 'from', 'to')}} for l in c['lines']])
                for c in x['choices']] or [_fix('change', line_id=ids[x['line']])]))
        for n, bad, got in contradictions(row, would):
            line = lines[n]
            none = {**line['numbers'], **{k: {'value': None, 'level': got[k].get('level', 'mandatory')} for k in bad}}
            out.append(issue('inherits', [n, *sorted({index[got[k]['from']] for k in bad})], {'line': ids[n], 'inherited': {k: got[k] for k in bad}},
                             count=len(people[n]), fixes=[_fix('none', True, [{'line_id': ids[n], 'numbers': none}], numbers=bad), _fix('acknowledge')]))
        outranked = winning_today(row, would, always=True)  # said, with an offer to remove the line, only where it holds on every date
        for n, line in enumerate(lines):
            keys = sorted(line.get('numbers') or {})
            if active[n] and people[n] and keys and all(
                    people[n] <= set().union(*(found for w, found in outranked.get((n, key), {}).items() if active[w]))
                    for key in keys):
                winners = sorted({w for key in keys for w, found in outranked[(n, key)].items() if active[w] and found})
                out.append(issue('shadowed', [n], {'winners': [ids[w] for w in winners], 'numbers': keys}, count=len(people[n]),
                                 fixes=[_fix('acknowledge', True), _fix('remove', False,
                                     [{'line_id': ids[n], 'remove': True}], line_id=ids[n])]))
        for k, n in both_apply(row):
            met = people[k] & people[n]
            if not met:
                continue
            same = lines[k]['numbers'] == lines[n]['numbers']
            # Today's people subset proves no coverage of future dates, memberships or duty conditions.
            fixes = [_fix('remove', False, [{'line_id': ids[x], 'remove': True}], line_id=ids[x]) for x in (k, n)]
            out.append(issue('both', [k, n], {'same_numbers': same, 'covered': False}, count=len(met),
                             fixes=fixes + [_fix('acknowledge', True)]))
        weaker = {}
        for n, k, numbers in weaker_lines(row, would):
            for key in numbers:
                value, held = lines[k]['numbers'][key]['value'], weaker.setdefault(n, {}).get(key)
                if held is None or (value < held[0] if key == 'max' else value > held[0]):
                    weaker[n][key] = value, k
        if weaker:
            from .rule_no_effect import Selector, without_effect
            # Nobody's groups are known to stay as they are today, so only what holds for anybody on any day counts as proof.
            idle, spans, who = without_effect(row, would, same_groups=frozenset(), only=weaker), _spans(rule, lines, row), {}
        for n, held in weaker.items():
            # Removing the line is offered only where the rota check says the same without it, for everybody and every day.
            idle_here = idle.get(n) if held.keys() == lines[n]['numbers'].keys() else None
            held = {key: (lines[idle_here[key][0]]['numbers'][key]['value'], idle_here[key][0]) for key in held} if idle_here else held
            covers, always, reach = [], True, []
            for key, (value, k) in sorted(held.items()):
                for x in (n, k):
                    who.setdefault(x, Selector(lines[x].get('who')))
                shorter = spans[k][0] > spans[n][0] or spans[k][1] < spans[n][1]
                always = always and not shorter and who[n].inside(who[k])
                reach.append(len(people[n] & people[k]))
                covers.append({'number': key, 'value': value, 'line_id': ids[k],
                               **({edge: str(day) for edge, day in zip(('starts_on', 'ends_on'), when(rule, lines[k])) if day} if shorter else {})})
            at = sorted({k for _, k in held.values()})
            gone = [_fix('remove', False, [{'line_id': ids[n], 'remove': True}], line_id=ids[n])] if idle_here else []
            out.append(issue('weaker', [n, *at], {'covers': covers, 'always': always, 'today': {'reach': reach, 'of': len(people[n])}},
                             count=len(people[n] & set().union(*(people[k] for k in at))), fixes=[_fix('acknowledge', True), *gone]))
        for k, n in duplicates(rule):
            out.append(issue('duplicate', [k, n], fixes=[_fix('remove', True, [{'line_id': ids[n], 'remove': True}], line_id=ids[n]),
                                                       _fix('remove', False, [{'line_id': ids[k], 'remove': True}], line_id=ids[k])]))
        for n, line in enumerate(lines):
            start, end = line.get('starts_on'), line.get('ends_on')
            if n in counting_ends:
                out.append(issue('counting_ends', [n], {key: counting_ends[n][key] for key in ('counting_end', 'validity_end')},
                                 fixes=[_fix('acknowledge', True)]))
            block, most = _settings(rule, line).get('block_quota', {}), (line.get('numbers') or {}).get('max') or {}
            # Not of a maximum of 0: any work breaks it, however its day is counted, so there is nothing to ask.
            if (active[n] and most.get('value') not in (None, 0) and most.get('level', 'mandatory') in (None, 'mandatory') and _kinds(rule, line) == ['block_quota']
                    and block.get('window_days') == 1 and block.get('window_alignment', 'rolling') == 'rolling' and block.get('metric') in ('duties', 'scheduled_hours')):
                out.append(issue('calendar_day', [n], {'max': most['value'], 'metric': block['metric']}, fixes=[
                    _fix('own_line', False, [{'line_id': ids[n], 'split': True}], line_id=ids[n]), _fix('acknowledge')]))
            end = end and date.fromisoformat(str(end))
            soon_over = end and today < end and (end - today).days - 1 <= soon
            if n in running_out or soon_over and not (one_block(rule, line) and _continued(lines, n, today)):
                if one_block(rule, line):  # a block is a year at most, so its end cannot move: the limit goes on in a new line
                    # From the day it ended, so no day is left out; a year that would be over by now begins today.
                    first = end if (today - end).days < BLOCK_YEAR else today
                    more = _fix('renew', False, [{'line_id': ids[n], 'renew': {'starts_on': str(first), 'ends_on': str(first + timedelta(days=BLOCK_YEAR))}}])
                else:
                    more = _fix('extend', False, [{'line_id': ids[n], 'ends_on': str(end + timedelta(days=365))}])
                keep = _fix('acknowledge', n not in running_out)
                out.append(issue('ending', [n], ending_facts(line, today), fixes=[more, keep]))
            valid = (not start or str(start) <= str(today)) and (not end or today < end)
            if valid and within(row, today) and not people[n]:
                # Named people may join or return later, just as a group can gain members after today.
                out.append(issue('nobody', [n], {'group': tier(line) != 3}, fixes=[
                    _fix('remove', False, [{'line_id': ids[n], 'remove': True}], line_id=ids[n]), _fix('acknowledge', True)]))
        mine = {}
        for f in findings:
            if f.get('rule_id') == row['id'] and f.get('severity') == 'error':
                mine.setdefault((f.get('workspace') or '', f['workspace_id']), []).append(f)
        mandatory = [any(v.get('level', 'mandatory') == 'mandatory' for v in line['numbers'].values()) for line in lines]
        blocked = {}  # the lines that block → the drafts they block: one issue per set of lines, its drafts inside
        for (name, workspace), found in sorted(mine.items()):
            observations = list(finding_observations({'findings': found}))
            at = sorted({x for f in observations if f.get('rule_id') == row['id'] and f.get('severity') == 'error'
                         and isinstance(x := (f.get('detail') or {}).get('line'), int) and 0 <= x < len(lines)})
            if not at:  # shortcut: most findings name the rule, not the line; the mandatory lines holding for their people today
                named = {f.get('person_id') for f in observations if f.get('rule_id') == row['id'] and f.get('severity') == 'error'} - {None}
                at = [n for n in range(len(lines)) if mandatory[n] and people[n] & named]
            blocked.setdefault(tuple(at), []).append({'workspace_id': workspace, 'workspace': name, 'count': len(found),
                                                      'message': found[0].get('message'), 'person_id': found[0].get('person_id')})
        for at, drafts in sorted(blocked.items()):
            hard = [n for n in at if mandatory[n]]
            soften = [{'line_id': ids[n], 'numbers': {k: {**v, 'level': 'medium'} if v.get('level', 'mandatory') == 'mandatory' else v
                                                      for k, v in lines[n]['numbers'].items()}} for n in hard]
            advisory = soften and 'medium' in entry['levels'] and not entry['safety']  # safety stays mandatory
            out.append(issue('blocks', list(at), {'drafts': drafts, 'workspace_ids': sorted(d['workspace_id'] for d in drafts),
                                                  'count': sum(d['count'] for d in drafts)},
                             fixes=[_fix('resolve', n == 0, workspace_id=d['workspace_id'], workspace=d['workspace']) for n, d in enumerate(drafts)]
                             + ([_fix('advisory', False, soften)] if advisory else [])))
    return sorted(out, key=lambda x: ATTENTION.index(x['kind']))  # stable: within a kind, catalogue order and lines


# Facts that move with the day or a rota, not with the rule: they never expire an acknowledgement.
_VOLATILE = frozenset({'days', 'count', 'drafts', 'covered', 'today'})


def fingerprint(issue, lines):
    """What an acknowledgement of an issue holds for: its kind, rule, the involved lines as stored (`lines`: line id →
    line, before tags are read as their members, so a tag gaining a member keeps it) and its effective numbers (what
    gives way, what is inherited). Any change to them is a new fingerprint: the acknowledgement expires. The version
    id, who it reaches today and the days left are not part of it."""
    import hashlib
    body = [issue['kind'], issue['catalogue_id'], [lines.get(i) for i in issue['line_ids']],
            {k: v for k, v in issue['facts'].items() if k not in _VOLATILE}]
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def within(row, day):
    """Whether a rule row holds on a day (its own dates)."""
    return (not row.get('starts_on') or str(row['starts_on']) <= str(day)) and (not row.get('ends_on') or str(day) < str(row['ends_on']))


def undated_quota(rule, line):
    """Whether a line counts as a quota (a minimum, target, or a maximum the settings make a quota) with no block: no
    dates of its own and no block dates in its settings."""
    entry = _entry(rule)
    keys = [k for k in (line.get('numbers') or {}) if k in entry['numbers']]
    block = _settings(rule, line).get('block_quota', {})
    if block.get('repeat'):
        return False
    return (any(_slot(entry, k, rule, line, keys)['kind'] == 'block_quota' for k in keys)
            and not (line.get('starts_on') and line.get('ends_on')) and not (block.get('starts_on') and block.get('ends_on')))


BLOCK_YEAR = 365  # days a limit counted over one block holds when nobody gives it an end


def _quota_block(rule, line):
    return {**catalogue_entry(rule['id'], rule.get('catalogue_version', 1))['default_settings'].get('block_quota', {}),
            **_settings(rule, line).get('block_quota', {})}


def _repeats(block):
    return block.get('window_alignment', 'rolling') in ('fixed', 'calendar_week', 'calendar_month') or bool(block.get('window_days'))


def one_block(rule, line):
    """Whether a line is a quota counted over its own dates, once, instead of over weeks, months or runs of days."""
    return undated_quota(rule, {**line, 'ends_on': None}) and not _repeats(_quota_block(rule, line))


def ends_after_block_year(rule, line):
    """Whether a line has the end `with_blocks` writes when nobody gives one. A person can choose the same dates, and nothing
    stored tells the two apart."""
    from datetime import date
    start, end = line.get('starts_on'), line.get('ends_on')
    return bool(start and end) and (date.fromisoformat(str(end)) - date.fromisoformat(str(start))).days == BLOCK_YEAR and one_block(rule, line)


def _continued(lines, n, day):
    """Whether another line sets the same limit (for whom, where, when and what it counts; its number may differ) after line n
    ends, from that day or `day`, the later one."""
    def same(line):
        settings = {**(line.get('settings') or {})}
        if 'block_quota' in settings:  # the dates of a block belong to its own line
            settings['block_quota'] = {key: value for key, value in settings['block_quota'].items() if key not in ('starts_on', 'ends_on')}
        return [line.get(key) for key in ('who', 'where', 'weekdays', 'start_time', 'end_time')], settings
    line, end = lines[n], str(lines[n]['ends_on'])
    return any(k != n and same(other) == same(line) and _binding(line) <= _binding(other)
               and (not other.get('ends_on') or str(other['ends_on']) > end)
               and (not other.get('starts_on') or str(other['starts_on']) <= max(end, str(day))) for k, other in enumerate(lines))


def _binding(line):
    return {key for key, number in (line.get('numbers') or {}).items() if number.get('value') is not None and number.get('level', 'mandatory') == 'mandatory'}


def limits_running_out(row, day, until):
    """The places of a rule's mandatory lines that the app itself ends, before `until`, with nothing to take over from them on
    `day`. A line that a person ended on another day is that person's decision, as is the end of the whole rule. A damaged
    rule is not judged here, and never stops the pages that list the others."""
    try:
        rule = row['definition']['rule']
        if rule['kind'] != 'catalogue' or not rule.get('on', True) or row['definition'].get('workspace_id'):
            return []  # one of a single rota has no place under Needs attention, where a limit is renewed or let go
        lines = rule.get('lines') or []
        return [n for n, line in enumerate(lines) if line.get('ends_on') and str(line['ends_on']) < str(until) and _binding(line)
                and ends_after_block_year(rule, line) and not (row.get('ends_on') and str(row['ends_on']) <= str(line['ends_on']))
                and not _continued(lines, n, day)]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return []


def issues(definition):
    """Why a catalogue rule's lines cannot be checked (each line through the old schemas), as solver issues."""
    from pydantic import ValidationError
    found, lines = [], definition['rule'].get('lines') or []
    rule = definition['rule']
    for n, line in enumerate(lines):
        numbers = line.get('numbers') or {}
        groups = {}
        for key in ('min', 'target', 'max'):
            if has_value(line, key):
                groups.setdefault(_group(rule, line, key, list(numbers)), []).append(numbers[key]['value'])
        if any(values != sorted(values) for values in groups.values()):
            found.append({'field': f'definition.rule.lines.{n}.numbers', 'code': 'INVALID_RULE_DEFINITION',
                          'message': f'Line {n + 1}: minimum must not exceed target or maximum of the same measure'})
    if found:
        return found
    try:  # usually every line is fine: one expansion; otherwise line by line, to name each
        expand({'id': '', 'definition': {**definition, 'rule': {**definition['rule'], 'on': True}}}, outrank=False, stored_goal=False)
        return []
    except (ValidationError, ValueError):
        pass
    for n, line in enumerate(lines):
        try:
            expand({'id': '', 'definition': {**definition, 'rule': {**definition['rule'], 'on': True, 'lines': [line]}}}, stored_goal=False)
        except (ValidationError, ValueError) as error:
            message = error.errors()[0]['msg'] if isinstance(error, ValidationError) else str(error)
            field = f'definition.rule.lines.{n}'
            if isinstance(error, ValidationError):
                detail = error.errors()[0]
                if detail['type'] == 'missing' and detail['loc']:
                    label = _entry(rule).get('setting_labels', {}).get(detail['loc'][-1])
                    if label:
                        message = f'choose {label.lower()}'
                        field += '.settings.' + '.'.join(map(str, detail['loc'][1:]))
            found.append({'field': field, 'code': 'INVALID_RULE_DEFINITION',
                          'message': f"Line {n + 1}: {message.removeprefix('Value error, ')}"})
    return found
