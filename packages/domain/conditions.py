"""The one condition evaluator: rule scopes, the solver, quotas, the rule preview and announcement audiences.

A tree is `{match: all|any, conditions: [line | group]}`; a line has a field, operator and legacy `values` or `value` operand.
Person fields are what a person holds at that moment (dated ranks, skills, programmes, rotations, cohorts) plus
tags; session fields (clinic, place with everything inside it, duty type, frozen usual people) come from the session.
"""
from bisect import bisect_left, bisect_right
from calendar import month_abbr, month_name, monthrange
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import json
import math
import re
from functools import lru_cache
from itertools import combinations, product
from urllib.parse import quote, unquote
from weakref import ref
from packages.contracts.condition_limits import check_count_bucket_budget
from packages.contracts.rule_catalogue import PRIMITIVE_CONDITION_FIELDS
from packages.contracts.schemas import (ALWAYS_MANDATORY_KINDS, CONDITION_FIELD_DEFINITIONS, GENERATION_SCOPE_FIELDS,
                                        SCOPE_FIELDS, SESSION_SCOPE_FIELDS)
from .time import aware, local_midnight, parse_date, zone_info


_ALL_WEEKDAYS = frozenset(range(7))
_KNOWN_SCOPE_KEYS = frozenset({
    'rotation_type_id', 'person_id', 'person_ids', 'category_id', 'category_ids',
    'service_id', 'service_ids', 'location_id', 'programme_id', 'assignment_type_id',
    'tags', 'capability_ids', 'weekdays', 'start_time', 'end_time', 'conditions',
})
_SNAPSHOT_FACT_KEYS = (
    'organisation', 'workspace', 'people', 'memberships', 'grants', 'rotations',
    'programme_memberships', 'eligibilities', 'availability', 'categories', 'capabilities',
    'programmes', 'cohorts', 'rotation_types',
    'locations', 'types', 'services', 'date_sets', 'tags', 'mentorships', 'policies',
    '_duty_categories', '_duty_capabilities', '_duty_programmes', '_duty_places', '_current_safety_scope_inputs',
    'generation_role_bindings', '_safety_person_tags', '_project_clinic_skills',
)
_FACT_KEY_SET = frozenset(_SNAPSHOT_FACT_KEYS)


def _fact_token(data):
    """Identity-and-size token of immutable snapshot facts; invalidates when any fact is replaced or resized."""
    return tuple(
        (id(v), len(v)) if isinstance(v, (list, dict, set, tuple)) else id(v)
        for v in (data.get(k) for k in _SNAPSHOT_FACT_KEYS)
    )


class EvaluationSnapshot(dict):
    """The working copy one validation.evaluate() call owns. Its facts are fixed for that call, so their token and
    the session answers below are worked out once and end with it. A copy ({**data}) is a plain dict without them."""
    __slots__ = ('fact_token', 'session_selectors', 'scope_answers', 'session_kinds', 'safety_view')

    def __init__(self, facts):
        super().__init__(facts)
        self.fact_token = _fact_token(self)
        self.session_selectors, self.scope_answers, self.session_kinds = {}, {}, {}
        self.safety_view = None

    def __reduce_ex__(self, protocol):
        return dict, (dict(self),)  # copy, deepcopy and pickle also give a plain dict

    def view(self, **private):
        """The same facts beside other private keys, so the answers stay shared."""
        if not _FACT_KEY_SET.isdisjoint(private):
            raise ValueError('A view keeps the facts of its evaluation')
        view = EvaluationSnapshot({**self, **private})
        view.session_selectors, view.scope_answers, view.session_kinds = (
            self.session_selectors, self.scope_answers, self.session_kinds)
        return view


def bound_fact_cache(cache, data):
    """Return *cache* only when bound to *data*'s immutable facts; never reuse across modified copies."""
    if cache is None:
        return None
    tok = data.fact_token if type(data) is EvaluationSnapshot else _fact_token(data)
    owner = cache.get('__fact_owner__')
    if owner is None:
        if not cache:
            cache['__fact_owner__'] = tok
            return cache
        return None
    return cache if owner == tok else None


def is_universal_scope(scope) -> bool:
    """True iff this scope places zero restrictions on person, session, clock, or conditions (matches any a < b)."""
    if not scope:
        return True
    for k, v in scope.items():
        if k not in _KNOWN_SCOPE_KEYS:
            return False
        if k == 'weekdays':
            if v is not None and (len(v) != 7 or set(v) != _ALL_WEEKDAYS):
                return False
        elif k == 'start_time':
            if v is not None and v != '00:00':
                return False
        elif k == 'end_time':
            if v is not None and v != '24:00':
                return False
        elif k == 'conditions':
            if v is not None:
                return False
        elif v:
            return False
    return True


def freeze_key(value):
    """Fast structural immutable key for dicts/lists/primitives without json.dumps overhead."""
    t = type(value)
    if t is str or t is int or t is float or value is None:
        return value
    if t is bool:
        return ('bool', value)
    if t is dict:
        return ('dict', tuple(sorted((k, freeze_key(v)) for k, v in value.items())))
    if t is list or t is tuple:
        return ('seq', tuple(freeze_key(v) for v in value))
    if t is set or t is frozenset:
        return ('set', tuple(sorted((freeze_key(v) for v in value), key=repr)))
    return ('other', str(value))


COVER_DUTY_AUTHORITY_KEYS = ('_duty_categories', '_duty_capabilities', '_duty_programmes')
COVER_AUTHORITY_KEYS = (*COVER_DUTY_AUTHORITY_KEYS, '_current_safety_scope_inputs')


@dataclass
class EvaluationContext:
    """One request's calendar and already-authorized viewer facts; no database reads in the evaluator."""
    timezone: str
    week_start: int
    today: date | None = None
    as_of: date | None = None
    duty_day: date | None = None
    values: dict = field(default_factory=dict)
    allowed_tokens: frozenset | None = None
    context: str = 'filter'
    table_key: str | None = None
    metrics: dict = field(default_factory=dict)
    _resolved: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        from . import time
        if self.week_start not in range(7):
            raise ValueError('The department week start must be between Monday (0) and Sunday (6)')
        zone = zone_info(self.timezone)
        if self.today is None:
            self.today = time.now().astimezone(zone).date()
        if self.as_of is None:
            self.as_of = self.today


def _month_shift(day, months):
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def _date_range(token, n, unit, context):
    duty = token in {'duty_day', 'duty_week', 'duty_month', 'days_before_duty', 'days_after_duty'}
    day = context.duty_day if duty else context.today
    if day is None:
        raise ValueError('A duty-relative date needs the duty day')
    if token in {'today', 'duty_day', 'yesterday', 'tomorrow'}:
        day += timedelta(days={'yesterday': -1, 'tomorrow': 1}.get(token, 0))
        return day, day
    if token in {'days_before_duty', 'days_after_duty'}:
        return (day - timedelta(days=n), day) if token == 'days_before_duty' else (day, day + timedelta(days=n))
    if token in {'last_n', 'next_n'}:
        if unit == 'months':
            return (_month_shift(day, -n) + timedelta(days=1), day) if token == 'last_n' else (day, _month_shift(day, n) - timedelta(days=1))
        width = n * (7 if unit == 'weeks' else 1) - 1
        return (day - timedelta(days=width), day) if token == 'last_n' else (day, day + timedelta(days=width))
    which, period = token.split('_', 1)
    offset = {'last': -1, 'next': 1}.get(which, 0)
    if period == 'week':
        start = day - timedelta(days=(day.weekday() - context.week_start) % 7) + timedelta(weeks=offset)
        return start, start + timedelta(days=6)
    months = {'month': 1, 'quarter': 3, 'year': 12}[period]
    start = date(day.year, ((day.month - 1) // months) * months + 1, 1)
    start = _month_shift(start, offset * months)
    return start, _month_shift(start, months) - timedelta(days=1)


def _date_value(value, context):
    if isinstance(value, datetime):
        return aware(value).astimezone(zone_info(context.timezone)).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        if 'T' in value or ' ' in value:
            return aware(value).astimezone(zone_info(context.timezone)).date()
        return parse_date(value)
    raise ValueError('Choose an ISO date or a relative date')



def shown_date(value, context, metadata):
    """Stored exclusive ends select their included last day; chosen operands stay unchanged."""
    if metadata and metadata.get('exclusive_last_day'):
        if isinstance(value, datetime) or isinstance(value, str) and ('T' in value or ' ' in value):
            return _date_value(aware(value) - timedelta(microseconds=1), context)
        return _date_value(value, context) - timedelta(days=1)
    return _date_value(value, context)

def _resolution(value, label, context, *, is_date=False):
    if is_date:
        bounds = value if isinstance(value, (list, tuple)) else (value, value)
        start, end = sorted(_date_value(v, context) for v in bounds)
        display = f'{start.day} {start:%b %Y}'
        if start != end:
            display = f'{start.day} {start:%b} – {end.day} {end:%b %Y}'
        return {'label': label or display, 'from': start.isoformat(), 'to': end.isoformat(),
                'display': display, 'value': [start.isoformat(), end.isoformat()]}
    display = ', '.join(str(v) for v in value) if isinstance(value, (list, tuple, set)) else str(value) if value is not None else ''
    return {'label': label or display, 'from': None, 'to': None, 'display': display, 'value': value}


def _relative_definition(operand, context, field):
    from packages.contracts.schemas import condition_field_definition, RELATIVE_TOKEN_CATALOGUE, RelativeOperand
    metadata = condition_field_definition(field, context.table_key)
    operand_field = (metadata.get('operand_field') or field) if metadata else field
    validated = RelativeOperand.model_validate(operand)
    token = validated.token
    definition = next(item for item in RELATIVE_TOKEN_CATALOGUE if item['token'] == token)
    if context.context not in definition['contexts']:
        raise ValueError('Rule and audience conditions accept only duty-relative dates and absolute values')
    if context.allowed_tokens is not None and token not in context.allowed_tokens:
        raise ValueError(f"{definition['label']} is not meaningful for this viewer or field")
    if metadata and (metadata['value_kind'] not in definition['field_kinds'] or
                     definition['fields'] and operand_field not in definition['fields']):
        raise ValueError(f"{definition['label']} does not apply to {metadata['label']}")
    return validated, definition


def resolve_operand(operand, context, field=None, *, row=None):
    """Resolve without mutating the saved operand. All date endpoints are inclusive local calendar days."""
    from packages.contracts.schemas import condition_field_definition
    if hasattr(operand, 'model_dump'):
        operand = operand.model_dump(mode='json', exclude_none=True)
    metadata = condition_field_definition(field, context.table_key if context else None)
    operand_field = (metadata.get('operand_field') or field) if metadata else field
    if not isinstance(operand, dict) or operand.get('kind') == 'absolute':
        value = operand.get('value') if isinstance(operand, dict) else operand
        return _resolution(value, '', context, is_date=metadata and metadata['value_kind'] == 'date')
    if operand.get('kind') != 'relative':
        raise ValueError('Choose an absolute or relative operand')
    validated, definition = _relative_definition(operand, context, field)
    token = validated.token
    # Calendar and viewer values are immutable for the lifetime of this request, not per row.
    key = (token, validated.n, validated.unit, field)
    if token != 'its_target' and key in context._resolved:
        return context._resolved[key]
    if 'date' in definition['field_kinds']:
        try:
            value = _date_range(token, validated.n, validated.unit, context)
        except (OverflowError, KeyError) as exc:
            raise ValueError('The relative date range is outside supported calendar dates') from exc
        result = _resolution(value, definition['label'], context, is_date=True)
    else:
        value = context.values.get(token)
        if isinstance(value, dict):
            value = value.get(operand_field)
        if value is None and token == 'its_target':
            value = (row or {}).get('target', context.metrics.get(field, context.metrics.get(operand_field, {})).get('target'))
        if value is None and token == 'department_average':
            value = context.metrics.get(field, context.metrics.get(operand_field, {})).get('average')
        if value is None:
            raise ValueError(f"{definition['label']} is not meaningful for this viewer or field")
        if isinstance(value, set):
            value = sorted(value)
        result = _resolution(value, definition['label'], context)
        if isinstance(value, (list, tuple)):
            if token == 'my_clinics':
                clinics = context.values[token]
                clinics = clinics.get('service_ids', value) if isinstance(clinics, dict) else clinics
                result['display'] = f'{len(set(clinics))} + sub-clinics'
            else:
                noun = {'person_ids': 'person', 'service_ids': 'clinic', 'eligible_service_ids': 'clinic',
                        'location_ids': 'location', 'category_ids': 'rank', 'programme_ids': 'programme',
                        'cohort_ids': 'cohort', 'department_ids': 'department', 'rota_ids': 'rota',
                        'workspace_id': 'rota'}.get(operand_field, 'person' if 'people' in definition['field_kinds'] else 'value')
                count = len(set(value))
                result['display'] = f'{count} ' + ('people' if noun == 'person' and count != 1 else noun + ('s' if count != 1 else ''))
    if token != 'its_target':
        context._resolved[key] = result
    return result


def validate_relative_conditions(tree, context, *, row=None):
    """Reject unavailable values even when an empty result or an OR branch would hide the line."""
    for node in (tree or {}).get('conditions', []):
        if 'conditions' in node:
            validate_relative_conditions(node, context, row=row)
        elif node.get('value') is not None:
            operands = node['value'] if isinstance(node['value'], (list, tuple)) else (node['value'],)
            for operand in operands:
                if isinstance(operand, dict) and operand.get('kind') == 'relative':
                    if operand.get('token') == 'its_target' and row is None and context.metrics.get(node['field'], {}).get('target_available'):
                        _relative_definition(operand, context, node['field'])
                        continue
                    resolve_operand(operand, context, node['field'], row=row)


def parse_date_short_form(text, context):
    """Deterministic short forms, then catalogue label matches; no browser-specific date parsing."""
    from packages.contracts.schemas import RELATIVE_TOKEN_CATALOGUE
    query = ' '.join(text.casefold().split())
    if not query:
        return []
    candidates = []
    for definition in RELATIVE_TOKEN_CATALOGUE:
        if 'date' not in definition['field_kinds'] or context.context not in definition['contexts']:
            continue
        if not definition['needs_n'] and query in {definition['label'].casefold(), definition['token'].replace('_', ' ')}:
            candidates.append((0, {'kind': 'relative', 'token': definition['token']}))
    rolling = re.fullmatch(r'(last|next) ([1-9]\d{0,3}) (day|week|month)s?', query)
    if rolling:
        which, n, unit = rolling.groups()
        candidates.append((0, {'kind': 'relative', 'token': which + '_n', 'n': int(n), 'unit': unit + 's'}))
    offset = re.fullmatch(r'([+-]?\d{1,5})d', query) or re.fullmatch(r'in (-?\d{1,5}) days?', query)
    try:
        if offset:
            day = context.today + timedelta(days=int(offset[1]))
            candidates.append((0, {'kind': 'absolute', 'value': day.isoformat()}))
        elif re.fullmatch(r'\d{4}-\d{2}-\d{2}', query):
            candidates.append((0, {'kind': 'absolute', 'value': date.fromisoformat(query).isoformat()}))
        else:
            for month in range(1, 13):
                if query in {month_abbr[month].casefold(), month_name[month].casefold()}:
                    first = date(context.today.year, month, 1)
                    last = date(first.year, month, monthrange(first.year, month)[1])
                    candidates.append((0, {'kind': 'absolute', 'value': [first.isoformat(), last.isoformat()]}))
    except (ValueError, OverflowError):
        return []
    for definition in RELATIVE_TOKEN_CATALOGUE:
        if ('date' in definition['field_kinds'] and context.context in definition['contexts'] and
            not definition['needs_n'] and query in definition['label'].casefold()):
            candidates.append((1, {'kind': 'relative', 'token': definition['token']}))
    matches, seen = [], set()
    for rank, operand in sorted(candidates, key=lambda item: item[0]):
        key = json.dumps(operand, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        try:
            resolved = resolve_operand(operand, context, 'date')
        except ValueError:
            continue
        matches.append({'operand': operand, **resolved, 'rank': rank})
    return matches

PERSON_FIELDS = GENERATION_SCOPE_FIELDS
SESSION_FIELDS = SESSION_SCOPE_FIELDS
# Session lines answered by the duty's setup alone, never by its date or its people.
SESSION_SETUP_FIELDS = frozenset({'service_ids', 'location_ids', 'assignment_type_ids'})
# Legacy flat scope fields that name people; everything else in a scope describes sessions or times.
PERSON_SCOPE_KEYS = frozenset({'person_id', 'person_ids', 'category_id', 'category_ids', 'programme_id',
                               'rotation_type_id', 'tags', 'capability_ids'})
# Internal person line (never saved): the active rules, by id, that replace this rule for the person at that moment.
OVERRIDDEN = 'overridden_by'
# Internal person line (never saved): the rule templates, by id, where the person has their own line at that moment.
OWN_LINE = 'own_line_of'
# Internal person line (never saved): the catalogue lines, by line id, that are more specific for the person at that
# moment (packages/domain/rule_lines.py).
OUTRANKED = 'outranked_by'
INHERITED_LEVEL = 'inherited_level'
COUNT_BUCKET = 'count_bucket'
# The part of a duty that one calendar week counts: (first day of that part, whole start, whole end). See `week_parts`.
COUNTED = '_counted_part'
INTERNAL = frozenset({OVERRIDDEN, OWN_LINE, OUTRANKED, INHERITED_LEVEL, COUNT_BUCKET})
DATED_PERSON_FIELDS = (PERSON_FIELDS - {'person_ids', 'tags'}) | INTERNAL
SCOPE_CONTEXT_BUDGET = 65536


# A tag may stand in a line for the records it labels: its members of that kind are what the line names.
TAG_FIELDS = {'person_ids': 'people', 'usual_assignee_ids': 'people', 'service_ids': 'services', 'eligible_service_ids': 'services',
              'location_ids': 'locations', 'assignment_type_ids': 'assignment_types', 'programme_ids': 'programmes'}

SAFETY_SCOPE_DEFINITIONS = {
    'category_ids': 'categories', 'capability_ids': 'capabilities', 'programme_ids': 'programmes',
    'rotation_type_ids': 'rotation_types', 'cohort_ids': 'cohorts', 'date_set_ids': 'date_sets',
    'location_ids': 'locations',
}
FLAT_ONE = {'programme_ids': 'programme_id', 'rotation_type_ids': 'rotation_type_id',
            'assignment_type_ids': 'assignment_type_id', 'location_ids': 'location_id'}
_LEGACY_SAFETY_SCOPE_FIELDS = {single: many for many, single in FLAT_ONE.items()} | {
    'category_id': 'category_ids', 'trainee_category_ids': 'category_ids', 'overflow_category_ids': 'category_ids',
    'from_location_id': 'location_ids', 'to_location_id': 'location_ids'}


def safety_scope_uses_changes(definition, changes, *, tag_views=()):
    """Whether a named scope or embedded selector can observe a changed definition."""
    def changed(field, values):
        family = SAFETY_SCOPE_DEFINITIONS.get(field)
        if family in changes:
            affected = changes[family]
            if (not values or affected.intersection(values)
                    or field in TAG_FIELDS and any(affected.intersection(_named(tags, field, values)) for tags in tag_views)):
                return True
        if field in {'rotation_type_ids', 'cohort_ids'} and (
                'programmes' in changes or field == 'rotation_type_ids' and 'cohorts' in changes):
            return True
        tags = changes.get('tags', ())
        if field == 'tags':
            return bool(tags) and (not values or any(value.lower() in tags for value in values))
        return field in TAG_FIELDS and bool(values) and any(value in tags for value in values)

    def visit(node):
        if isinstance(node, list):
            return any(visit(item) for item in node)
        if not isinstance(node, dict):
            return False
        if 'field' in node:
            return changed(node['field'], absolute_values(node)) or (
                node['field'] == COUNT_BUCKET and any(visit(_bucket_descriptor(value)[0])
                                                     for value in absolute_values(node) or ()))
        for key, value in node.items():
            field = _LEGACY_SAFETY_SCOPE_FIELDS.get(key, key)
            if (value and field in SAFETY_SCOPE_DEFINITIONS.keys() | TAG_FIELDS.keys() | {'tags'}
                    and changed(field, value if isinstance(value, list) else [value])):
                return True
            if visit(value):
                return True
        return False
    return visit(definition)


def reported_rule_id(policy):
    """Use the original rule citation for any copy with its own evaluation identity."""
    return policy.get('_source_policy_id') or policy['id']


def policy_rule_ids(policy):
    """Both identities can occur in findings and prepared evidence."""
    ident = policy['id']
    source = policy.get('_source_policy_id')
    return (ident, source) if source is not None and source != ident else (ident,)


def safety_scope_inputs(data, selector):
    """Resolve one safety copy with its department definitions and its own lookup caches."""
    current = data.get('_current_safety_scope_inputs')
    if not current or not selector.get('_current_safety_scope'):
        return data
    owned = type(data) is EvaluationSnapshot
    if owned and data.safety_view is not None:
        return data.safety_view
    cache = data.get('_person_dates_cache') if not owned else None
    if cache is not None:
        held = cache.get('_current_safety_scope_view')
        if held is not None and held[0] is data:
            return held[1]
    view = {**data, **current, '_current_safety_scope_inputs': None, '_date_set_cache': None,
            **{key: {} for key in ('_categories_cache', '_capabilities_cache', '_scope_interval_cache',
                                   '_person_dates_cache', '_scope_matches_cache', '_bucket_keys_cache', '_cover_trigger_cache')}}
    if days := current.get('_working_days'):
        # A quota in a part of its period is sized by today's working days.
        services = data.get('services') or {}
        view.update(department={**(data.get('department') or {}), **days['department']},
                    operating_calendars={**(data.get('operating_calendars') or {}), **days['department_calendar'], **days['clinic_calendars']},
                    services={**services, **{ident: {**services[ident], 'calendar_id': calendar}
                                             for ident, calendar in days['clinics'].items() if ident in services}})
    if (lines := data.get('_line_index_cache')) is not None:
        # Kept strengths are named by person, not by the lists they were read with: each set of lists keeps its own.
        view['_line_index_cache'] = lines.setdefault(('today', id(current)), (current, {}))[1]
    if owned:
        view = data.safety_view = EvaluationSnapshot(view)  # Its own facts, so its own answers.
    elif cache is not None:
        cache['_current_safety_scope_view'] = data, view
    return view


def published_places(data, places):
    """Read a publication's duties in the places it was issued with, also where a limit reads today's lists."""
    if places is None:
        return {'locations': data.get('locations', {})}
    current = data.get('_current_safety_scope_inputs')
    return {'locations': places, **({'_current_safety_scope_inputs': {**current, 'locations': places}} if current else {})}


def with_tags(data, *, explain=False):
    """Tags read as their members at this moment (data['tags']: {id: {name, members: {kind: [ids]}}}), in place: each
    person holds the names of their tags as `tags`, and every tag a rule names (in a line, a flat list or one of the
    rule's lines) also names its members, so every reader of a scope (this evaluator, the reach map, the solver's quick
    checks) sees plain records. A place's members match everything inside them, as places do. Idempotent."""
    from .rule_lines import bound_policies, read_quality_for, unreadable_history
    if 'policies' in data and not data.get('_catalogue_v2_materialized') and (data.get('source_bindings') or data.get('scheduling_facts')):
        data['policies'] = bound_policies(data.get('policies') or [], data, read_quality=read_quality_for(data))
        data['_catalogue_v2_materialized'] = True
    tags = data.get('tags') or {}
    live = data.get('_current_safety_scope_inputs') or {}
    if not tags and not live.get('tags'):
        return data
    if '_safety_person_tags' in live:
        tagged = with_tags({'tags': live.get('tags'), 'people': live['_safety_person_tags']})
        data['_current_safety_scope_inputs'] = {**live, '_safety_person_tags': tagged['people']}
    # Callers can share the person maps with a frozen snapshot, including the live safety overlay.
    people = data.get('people', {})
    for t in tags.values():
        for pid in t['members'].get('people', []):
            person = people.get(pid)
            if person is not None and t['name'].lower() not in {h.lower() for h in person.get('tags') or []}:
                if people is data['people']:
                    people = dict(people)
                people[pid] = {**person, 'tags': (person.get('tags') or []) + [t['name']]}
    if 'people' in data:
        data['people'] = people

    def policy(p):
        # Binding has consumed replacement links and source defaults. Preview readers still need proposals.
        status = p.get('status', 'active')
        if status != 'proposed' and (status != 'active' or not p.get('active', True)):
            return p
        if p.get('_todays_lists') is True:
            # Its mandatory limits name today's members, the rest of the rule the draft's.
            today = tagged(p, live if 'tags' in live else data)
            fields = ('definition', '_authored_scope', '_v2_source_lines', '_v2_base_variants')
            return {**tagged(p, data), '_todays_lists': {key: today[key] for key in fields if key in today}}
        return tagged(p, live if p.get('_current_safety_scope') and 'tags' in live else data)

    def tagged(p, binding):
        tags = binding.get('tags') or {}
        d = p['definition']
        if (d.get('rule') or {}).get('kind') == 'catalogue':  # a catalogue rule names tags on its lines' who and where
            return {**p, 'definition': {**d, 'rule': {**d['rule'],
                'settings': {kind: _tagged_rule(binding, values, kind) for kind, values in (d['rule'].get('settings') or {}).items()},
                'lines': [_tagged_line(binding, line, explain=explain) for line in d['rule'].get('lines') or []]}}}
        rows = [{k: _named(tags, k, v) if k in TAG_FIELDS and isinstance(v, list) else v for k, v in r.items()}
                for r in d.get('per_person') or []]
        scope = tag_scope(binding, d['scope'])
        return {**p, **({'_authored_scope': d['scope']} if explain and scope != d['scope'] else {}),
                **({'_v2_source_lines': {n: _tagged_line(binding, line, explain=explain)
                                        for n, line in p['_v2_source_lines'].items()}}
                      if '_v2_source_lines' in p else {}),
                **({'_v2_base_variants': [{**variant, 'line': _tagged_line(binding, variant['line'], explain=explain)}
                                         for variant in p['_v2_base_variants']]}
                   if '_v2_base_variants' in p else {}),
                'definition': {**d, **({'rule': _tagged_rule(binding, d['rule'])} if 'rule' in d else {}), 'scope': scope,
                               **({'per_person': rows} if 'per_person' in d else {})}}
    data['policies'] = [policy(p) for p in data.get('policies') or [] if not unreadable_history(p)]
    return data


def _tagged_line(data, line, *, explain=False):
    """A catalogue line with the tags its who and where name read as their members. A who naming people by a tag is a
    group (`_who_group`), not a person: a person's own line is more specific than it."""
    tags = data.get('tags') or {}
    out = dict(line)
    for side in ('who', 'where'):
        if line.get(side):
            out[side] = tag_scope(data, {'conditions': line[side]})['conditions']
    if explain:
        # Tag members are evaluation inputs. Keep the authored selectors for prose.
        authored = {side: line[side] for side in ('who', 'where') if line.get(side) != out.get(side)}
        if authored:
            out['_authored_selectors'] = authored
    if line.get('settings'):
        out['settings'] = {kind: _tagged_rule(data, values, kind) for kind, values in line['settings'].items()}
    if line.get('source_default'):
        out['source_default'] = _tagged_line(data, line['source_default'], explain=explain)
    if any(v in tags for values in necessary_person_values(line.get('who')) for v in values):
        out['_who_group'] = True
    return out


def _tagged_rule(data, rule, kind=None):
    """Embedded selectors use the same tag expansion as the rule's scope."""
    out = dict(rule)
    for key, many in PRIMITIVE_CONDITION_FIELDS.get(kind or rule.get('kind'), {}).items():
        if rule.get(key):
            trees = rule[key] if many else [rule[key]]
            resolved = [tag_scope(data, {'conditions': tree})['conditions'] for tree in trees]
            out[key] = resolved if many else resolved[0]
    return out


def tag_scope(data, scope):
    """A scope with the tags it names read as their members (see with_tags)."""
    tags = data.get('tags') or {}
    if not tags:
        return scope

    def tree(t):
        def line(c):
            operand = c.get('value')
            values = absolute_values(c)
            if operand is None:
                return {**c, 'values': _named(tags, c['field'], values or [], replace=has_each(c) or c.get('op') == 'all')}
            if values is not None and c['field'] in TAG_FIELDS | {'tags': ''}:
                return {**c, 'value': {'kind': 'absolute', 'value': _named(tags, c['field'], values,
                                                                        replace=c.get('op') == 'all')}}
            return c
        return {**t, 'conditions': [tree(c) if 'conditions' in c else line(c) for c in t['conditions']]}
    out = {k: _named(tags, k, v) if (k in TAG_FIELDS or k == 'tags') and isinstance(v, list) else v for k, v in scope.items()}
    if scope.get('conditions'):
        out['conditions'] = tree(scope['conditions'])
    return out


def _named(tags, field, values, replace=False):
    """Values plus, for each tag among them, its name (a tags line) or its members of the line's kind."""
    if replace:
        return list(dict.fromkeys(m for v in values for m in (
            [tags[v]['name']] if field == 'tags' and v in tags else
            tags[v]['members'].get(TAG_FIELDS[field], []) if field in TAG_FIELDS and v in tags else [v])))
    extra = [m for v in values if v in tags
             for m in ([tags[v]['name']] if field == 'tags' else tags[v]['members'].get(TAG_FIELDS.get(field), []))]
    return list(dict.fromkeys(list(values) + extra)) if extra else values


def _operand_line_values(line, holds, context, row):
    from packages.contracts.schemas import condition_line_definition
    field, op = line['field'], line.get('op', 'any')
    metadata = condition_line_definition(field, context.table_key if context else None, op, line.get('value'))
    kind = metadata['value_kind'] if metadata else None
    # Collection readers bind every field to one candidate person; generic readers use scalar row values.
    held = (row[field] if kind in {'date', 'text', 'number'} and row is not None and field in row
            and getattr(holds, 'row', None) is not row else holds(field))
    if field == 'date_set_ids' and line.get('value') is not None and hasattr(holds, 'date_sets'):
        held = holds.date_sets(absolute_values(line), line.get('entry_names'))
    # None from a rule projection means unknown, whereas a row's null means empty.
    if held is None and row is None:
        values = absolute_values(line) or []
        return True, {value for value in values if isinstance(value, (str, int, float, bool))}, None
    empty = held is None or held == '' or held == [] or held == set() or held == ()
    actual = set(held) if isinstance(held, (list, tuple, set, frozenset)) else set() if empty else {held}
    if op in {'empty', 'not_empty'}:
        return (empty if op == 'empty' else not empty), actual, actual
    if empty:
        return op in {'none', 'is_not', 'not_contains'}, set(), actual
    context = context or getattr(holds, 'condition_context', None)
    if callable(context):
        context = context()
    if context is None and _has_relative(line.get('value')) and hasattr(holds, 'relative_context'):
        context = _rule_context(*holds.relative_context)
    if context is None and _has_relative(line.get('value')):
        raise ValueError('Relative conditions need an evaluation context')
    operands = line.get('value') if isinstance(line.get('value'), (list, tuple)) else (line.get('value'),)
    if (any(isinstance(value, dict) and value.get('token') == 'its_target' for value in operands) and
        row is not None and 'target' in row and row['target'] is None):
        return False, set(), actual
    operand = line.get('value')
    if kind == 'date' and operand is None:
        wanted = {_date_value(value, context) for value in absolute_values(line) or []}
        actual = {shown_date(value, context, metadata) for value in actual}
        selected = wanted & actual
        matched = bool(wanted) and wanted <= actual if op == 'all' else not selected if op == 'none' else bool(selected)
        return matched, selected, actual
    if op == 'between':
        first, last = (resolve_operand(value, context, field, row=row) for value in operand)
        if kind == 'date':
            bounds = [min(first['from'], last['from']), max(first['to'], last['to'])]
            bounds = [date.fromisoformat(value) for value in bounds]
            actual = {shown_date(value, context, metadata) for value in actual}
        else:
            bounds = sorted([first['value'], last['value']])
        matched = any(bounds[0] <= value <= bounds[1] for value in actual)
        return matched, actual if matched else set(), actual
    resolved = resolve_operand(operand, context, field, row=row)
    wanted = resolved['value']
    if kind == 'date':
        start, end = date.fromisoformat(resolved['from']), date.fromisoformat(resolved['to'])
        actual = {shown_date(value, context, metadata) for value in actual}
        matched = any((value < start if op == 'before' else value > end if op == 'after' else
                       value <= end if op == 'on_or_before' else value >= start if op == 'on_or_after' else
                       not start <= value <= end if op in {'none', 'is_not'} else start <= value <= end)
                      for value in actual)
    elif kind == 'number':
        matched = any((value > wanted if op == 'gt' else value >= wanted if op == 'gte' else
                       value < wanted if op == 'lt' else value <= wanted if op == 'lte' else
                       value != wanted if op == 'is_not' else value == wanted) for value in actual)
    elif kind == 'text':
        wanted = str(wanted).lower()
        matched = any((wanted in str(value).lower() if op == 'contains' else
                       wanted not in str(value).lower() if op == 'not_contains' else
                       str(value).lower().startswith(wanted) if op == 'starts_with' else
                       str(value).lower().endswith(wanted) if op == 'ends_with' else
                       str(value).lower() != wanted if op == 'is_not' else str(value).lower() == wanted)
                      for value in actual)
    else:
        wanted = set(wanted) if isinstance(wanted, (list, tuple, set, frozenset)) else {wanted}
        if field == 'tags':
            wanted, actual = {str(v).lower() for v in wanted}, {str(v).lower() for v in actual}
        selected = wanted & actual
        matched = bool(wanted) and wanted <= actual if op == 'all' else not selected if op in {'none', 'is_not'} else bool(selected)
        return matched, selected, actual
    return matched, actual if matched else set(), actual


def _has_relative(operand):
    return any(_has_relative(value) for value in operand) if isinstance(operand, (list, tuple)) else (
        isinstance(operand, dict) and operand.get('kind') == 'relative')


@lru_cache(maxsize=8192)
def _is_date_field(field, table_key=None):
    from packages.contracts.schemas import condition_field_definition
    metadata = condition_field_definition(field, table_key)
    return bool(metadata and metadata['value_kind'] == 'date')


def _line_values(line, holds, context=None, row=None):
    if line['field'] not in INTERNAL and (line.get('value') is not None or line.get('op') in {'empty', 'not_empty'}):
        return _operand_line_values(line, holds, context, row)
    if _is_date_field(line['field'], context.table_key if context else None):
        return _operand_line_values(line, holds, context, row)
    listed = absolute_values(line) or []
    held = (holds.date_sets(listed, line.get('entry_names')) if line['field'] == 'date_set_ids' and hasattr(holds, 'date_sets') else
            holds(line['field'], listed) if line['field'] in INTERNAL else holds(line['field']))
    wanted = {v.lower() for v in listed} if line['field'] == 'tags' else set(listed)
    values = wanted if held is None else wanted & held
    op = line.get('op', 'any')
    if op == 'is' or op == 'is_not':
        op = 'any' if op == 'is' else 'none'
    matched = held is None or (bool(wanted) and wanted <= held if op == 'all' else not values if op == 'none' else bool(values))
    return matched, values, held


def evaluate(tree, holds, context=None, *, row=None, match_line=None, all_of=all, any_of=any):
    """Match a line or tree. `holds(field)` is the set held, or None when unknown here: an unknown line counts as met, so a
    session-only check selects every session some person could match; the per-person check then decides.
    SQL readers supply leaf/combine operations, retaining this same group traversal before paging."""
    if 'field' in tree and 'conditions' not in tree:
        return _line_values(tree, holds, context, row)[0] if match_line is None else match_line(tree, holds)
    results = []
    for c in tree.get('conditions') or []:
        if 'conditions' in c:
            results.append(evaluate(c, holds, context, row=row, match_line=match_line,
                                    all_of=all_of, any_of=any_of))
            continue
        results.append(_line_values(c, holds, context, row)[0] if match_line is None else match_line(c, holds))
    return bool(results) and (all_of(results) if tree.get('match', 'all') == 'all' else any_of(results))


def evaluate_candidates(tree, holds, candidates, context=None, *, person_fields=PERSON_FIELDS, row=None, match_line=None):
    """Participant sets use all visible people; other positives share one person and negatives exclude everyone."""
    def match(line, witness):
        personal = line['field'] in person_fields
        typed_negative = personal and line.get('op') in {'is_not', 'not_contains'}
        participant_set = line['field'] == 'person_ids' and line.get('op') == 'all'
        source = holds if participant_set or personal and (typed_negative or line.get('op') == 'none') else witness
        if typed_negative:
            line = {**line, 'op': 'is' if line['op'] == 'is_not' else 'contains'}
        matched = (evaluate(line, source, context, row=row) if match_line is None else match_line(line, source))
        return not matched if typed_negative else matched

    return any(evaluate(tree, witness, context, row=row, match_line=match) for witness in candidates or [holds])


def _possible(requirements, holds):
    """A branch's unknown fields must admit one witness; only its listed values are considered."""
    fields = {}
    for field, op, values in requirements:
        clauses = fields.setdefault(field, {'any': [], 'all': set(), 'none': set()})
        if op == 'any':
            clauses['any'].append(values)
        else:
            clauses[op].update(values)
    for field, clauses in fields.items():
        forbidden, required = clauses['none'], clauses['all']
        choices = [values - forbidden for values in clauses['any']]
        if required & forbidden or any(not values for values in choices):
            return False
        if field == 'location_ids' and (choices or required):
            from .validation import ancestor_ids
            locations = {'locations': getattr(holds, 'locations', {})}
            candidates = required | set().union(*choices)
            if not any(not (held := set(ancestor_ids(locations, value))) & forbidden
                       and required <= held and all(values & held for values in choices) for value in candidates):
                return False
        elif field in {'person_ids', 'assignment_type_ids'}:
            choices += [required] if required else []
            if len(required) > 1 or choices and not choices[0].intersection(*choices[1:]):
                return False
    return True


def _buckets(node, holds, path, constrained=False):
    if 'conditions' not in node:
        matched, values, held = _line_values(node, holds)
        if not matched:
            return set()
        field = (node['field'], tuple(sorted(set(node.get('entry_names') or ())))) if node['field'] == 'date_set_ids' else node['field']
        requirements = ()
        if constrained and held is None:
            op = node.get('op', 'any')
            indexed = op in {'any', 'all', 'none', 'is', 'is_not'} and absolute_values(node) is not None
            indexed = indexed and node['field'] not in {'date', 'starts_on', 'ends_on', 'start', 'end', 'first_day', 'last_day'}
            if indexed:
                requirements = ((field, {'is': 'any', 'is_not': 'none'}.get(op, op), frozenset(values)),)
        if node.get('count') == 'each' and node.get('op') != 'none':
            return {(((path + ':' + node['field'], str(value)),), requirements + (
                ((field, 'any', frozenset({value})),) if requirements else ())) for value in values}
        return {((), requirements)} if not requirements or _possible(requirements, holds) else set()
    children = [_buckets(c, holds, f'{path}.{n}' if path else str(n), constrained) for n, c in enumerate(node.get('conditions') or [])]
    if not children or node.get('match', 'all') == 'all' and not all(children):
        return set()
    if node.get('match', 'all') == 'any':
        return {(((path + ':group', str(n)),) + key, requirements) for n, paths in enumerate(children)
                for key, requirements in paths} if node.get('count') == 'each' else set().union(*children)
    out = set()
    for paths in product(*children):
        requirements = tuple(clause for _, clauses in paths for clause in clauses)
        if requirements and not _possible(requirements, holds):
            continue
        if node.get('count') == 'each':
            out.update((((path + ':group', str(n)),) + key, requirements) for n, (key, _) in enumerate(paths))
        else:
            out.add((tuple(atom for key, _ in paths for atom in key), requirements))
    return out


def bucket_keys(tree, holds, line='Condition line'):
    """Sorted, unique keys on matching paths. Unknown fields enumerate listed values/branches, including zero buckets.
    AND combines keys; OR joins paths; an each group selects a child after its all/any gate has matched."""
    cache = getattr(holds, 'bucket_cache', None)
    if cache is not None:
        person, shift, a, b = holds.bucket_context
        entry = cache.get(id(tree))
        if entry is None or entry[0] is not tree:
            # Trees stay immutable within a check/run; validate before caching, not on every bucket lookup.
            check_count_bucket_budget(tree, line)
            entry = cache[id(tree)] = (tree, has_person_lines(tree), {})
        cache_key = (person if entry[1] else None, id(shift), a, b)
        cached = entry[2].get(cache_key)
        if cached is not None and cached[0] is shift:
            return cached[1]
    else:
        check_count_bucket_budget(tree, line)
    keys = tuple(sorted({key for key, _ in _buckets(tree, holds, '', has_each(tree))})) if tree else ((),)
    if cache is not None:
        entry[2][cache_key] = (shift, keys)
    return keys


def bucket_atoms(key, field):
    """The selected values of one condition field; bucket path syntax stays here."""
    return tuple(value for path, value in key if path.rpartition(':')[2] == field)


# Internal selectors can also encode other people's identities inside a condition value.
_NONPERSON_FIELDS = SCOPE_FIELDS & {f['key'] for f in CONDITION_FIELD_DEFINITIONS if f['kind'] != 'people'}
_VISIBLE_BUCKET_FIELDS = _NONPERSON_FIELDS | {'group'}


def personal_scope_visible(scope, person_id):
    return (scope.get('person_id') in (None, person_id) and not scope.get('person_ids')
            and _tree_fields_in(scope.get('conditions'), _NONPERSON_FIELDS))


def personal_count_bucket(bucket):
    """Retain group positions and non-person choices in their original order and representation."""
    if not isinstance(bucket, (list, tuple)):
        return ()
    return type(bucket)(atom for atom in bucket if isinstance(atom, (list, tuple)) and len(atom) == 2
                        and isinstance(atom[0], str) and atom[0].rpartition(':')[2] in _VISIBLE_BUCKET_FIELDS)


def bucket_count(key, field, paths):
    """Label reached field paths as Each only when their own atom or containing branch is selected."""
    for atom, value in key:
        path, _, kind = atom.rpartition(':')
        if kind == field and path in paths:
            return 'each'
        if kind == 'group':
            child = (path + '.' if path else '') + value
            if any(p == child or p.startswith(child + '.') for p in paths):
                return 'each'
    return 'together'


def matched_paths(tree, holds, key=None):
    """Positive branches that match; exclusions constrain the tree but never appear as reached records."""
    return path_reader(tree, holds)(key)


def path_reader(tree, holds):
    """`matched_paths` of one tree for one person or session, for any count bucket. The tree is judged once and each bucket
    only looks itself up: "for each of 500 clinics" asks for 500 of them."""
    check_count_bucket_budget(tree)
    constrained, memo = has_each(tree), {}

    def once(question, node, path, answer):
        if (question, path) not in memo:  # a path names one node of the tree
            memo[question, path] = answer(node, path)
        return memo[question, path]

    def holding(node, path):
        return once('holds', node, path, lambda node, _: evaluate(node, holds) if 'conditions' in node else _line_values(node, holds)[0])

    def keys(node, path):
        return once('keys', node, path, lambda node, path: {key for key, _ in _buckets(node, holds, path, constrained)})

    def read(key=None):
        out = []
        if key == () and not constrained:
            key = None  # An aggregate path needs only the ordinary condition match.
        elif key is not None and key not in once('buckets', tree, '', lambda *_: set(bucket_keys(tree, holds))):
            return out

        def visit(node, path, required):
            if 'conditions' in node:
                if not holding(node, path) or constrained and not keys(node, path):
                    return
                for n, child in enumerate(node['conditions']):
                    child_path = f'{path}.{n}' if path else str(n)
                    child_key = None
                    if required is not None:
                        if node.get('count') == 'each':
                            if not required or required[0] != (path + ':group', str(n)):
                                continue
                            child_key = required[1:]
                        elif node.get('match', 'all') == 'any':
                            child_key = required
                        else:
                            child_key = tuple(atom for atom in required if atom[0].split(':')[0] == child_path
                                              or atom[0].startswith(child_path + '.'))
                        if child_key not in keys(child, child_path):
                            continue
                    visit(child, child_path, child_key)
            elif node.get('op', 'any') not in {'none', 'is_not', 'not_contains', 'empty'} and holding(node, path):
                out.append(path)
        if tree:
            visit(tree, '', key)
        return out
    return read


def counting_key(value):
    return tuple(tuple(atom) for atom in (value or {}).get('count_bucket', ()))


def has_each(tree):
    return bool(tree) and (tree.get('count') == 'each' and ('conditions' in tree or tree.get('op') != 'none')
                          or any(has_each(c) for c in tree.get('conditions') or []))


@lru_cache(maxsize=2048)
def _bucket_descriptor(text):
    tree, key = json.loads(text)
    return _bucket_tree(json.dumps(tree, sort_keys=True)), tuple(tuple(atom) for atom in key)


@lru_cache(maxsize=2048)
def _bucket_tree(text):
    # Buckets of the same immutable descriptor tree share its identity for check-scoped evaluation caching.
    return json.loads(text)


def counting_views(data, policies):
    """Bind each counting bucket to the same condition evaluator; old rules retain their exact object and definition."""
    out = []
    for policy in policies:
        data.get('_check_budget', lambda: None)()
        scope = policy['definition']['scope']
        if 'count_bucket' in policy or not has_each(scope_tree(scope)):
            out.append(policy)
            continue
        line = policy.get('template_line', {}).get('id') or policy.get('name') or policy['id']
        tree, keys, where = _choices(data, scope, f'Line {line}')
        for key in keys:
            own = _with_choice(tree, where[key]) if where else tree
            selector = {'field': COUNT_BUCKET, 'op': 'any', 'values': [json.dumps([own, key], sort_keys=True)]}
            bound = {**scope, 'conditions': {'match': 'all', 'conditions': [selector]}}
            out.append({**policy, 'count_bucket': key, '_count_scope': scope,
                        'definition': {**policy['definition'], 'scope': bound}})
    return out


def _choices(data, scope, line):
    """The tree of a scope that counts "Each", its choices, and the duties each choice counts where that can matter to a strength."""
    def unknown(field, values=()):
        return None
    # Flat programme/rotation scopes select overlaps, rather than membership throughout a duty.
    flat = {k: v for k, v in scope.items() if k not in {'conditions', 'tags', 'capability_ids', 'programme_id', 'rotation_type_id'}}
    tree = scope_tree(scope)
    tree = {**tree, 'conditions': tree['conditions'] + _requirements(flat)}
    scope_data = safety_scope_inputs(data, scope)
    tree = tag_scope(scope_data, {'conditions': tree})['conditions']
    unknown.locations = scope_data.get('locations', {})
    keys = bucket_keys(tree, unknown, line)
    fields = {'date', 'date_set_ids'} | (_CHOICE_SETUP if _skill_of_one_clinic(data, scope) else set())
    return tree, keys, _choice_where(tree, keys, fields)


_CHOICE_SETUP = frozenset({'service_ids', 'assignment_type_ids', 'location_ids'})


def _skill_of_one_clinic(data, scope):
    """Whether a line behind this scope asks for a skill and somebody holds one at one clinic, or in another department, only.
    Nothing else about a person changes with the clinic, type or place of a duty, so without it only the days of a choice matter."""
    department = (data.get('workspace') or {}).get('department_id')
    return (any(has_session_lines(scope_tree(item), {'capability_ids'})
                for item in selector_scopes(data.get('policies', []), [scope], data.get('_line_index_cache')))
            and any(not g.get('revoked') and (g.get('service_id') or g['department_id'] != department) for g in data.get('grants') or ()))


def choice_scopes(data, scope):
    """For a question about a person rather than a count: the scope once for each set of duties its choices count, with the
    strength it has there. The scope itself where a strength cannot differ between its choices."""
    tree = scope_tree(scope)
    if not has_each(tree) or not has_session_lines(tree, {INHERITED_LEVEL, OUTRANKED}):
        return [scope]
    where = _choices(data, scope, 'Scope line')[2]
    return [scope] if not where else [
        and_scope_conditions({**scope, 'conditions': _with_choice(scope['conditions'], one)}, [json.loads(one)] if one else [])
        for one in sorted(set(where.values()))]


def _choice_where(tree, keys, fields):
    """What each choice of "Count: Each" asks of a duty in these fields, or None where every choice asks the same."""
    if len(keys) < 2 or not has_session_lines(tree, fields):
        return None

    def joined(node, kept):
        if node.get('match', 'all') == 'all' and len(kept) == 2 and all(set(c) == {'field', 'op', 'values'} and c['op'] == 'any' for c in kept) \
                and kept[0]['field'] == kept[1]['field'] and set(kept[1]['values']) <= set(kept[0]['values']):
            return kept[1]  # one value of a list: without the list, which can be hundreds of clinics
        return {'match': node.get('match', 'all'), 'conditions': kept}

    def whole(node):
        return (joined(node, [whole(child) for child in node['conditions']]) if 'conditions' in node
                else {k: v for k, v in node.items() if k != 'count'})

    def project(node):
        if 'conditions' not in node:
            return whole(node) if node['field'] in fields else None
        if node.get('match', 'all') == 'any' and len(node['conditions']) > 1:
            # One of several is enough: a part left out would let in duties that the choice does not count.
            return whole(node) if has_session_lines(node, fields) and not has_session_lines(node, {INHERITED_LEVEL, OUTRANKED}) else None
        kept = [child for child in map(project, node['conditions']) if child is not None]
        return joined(node, kept) if kept else None

    def asked(key):
        found = project(_bound_bucket_tree(tree, key))
        return '' if found is None else json.dumps(found if 'conditions' in found else {'match': 'all', 'conditions': [found]}, sort_keys=True)
    where = {key: asked(key) for key in keys}
    return where if len(set(where.values())) > 1 else None


def _with_choice(tree, where):
    """Every strength in the tree is asked for the duties of one choice. The same tree where the choice asks nothing of a duty."""
    if not where:
        return tree
    children = [_with_choice(c, where) if 'conditions' in c else c if c['field'] not in (INHERITED_LEVEL, OUTRANKED) else
                {**{k: v for k, v in c.items() if k != 'value'},
                 'values': [f'{v}{_CHOICE}{quote(where, safe="")}' if '#' in v else v for v in absolute_values(c) or []]}
                for c in tree['conditions']]
    return {**tree, 'conditions': children}


def check_definition_count_budget(data, definition):
    """Check original catalogue lines too: explicit None numbers do not emit engine copies."""
    catalogue = definition['rule']['kind'] == 'catalogue'
    lines = definition['rule']['lines'] if catalogue else [{'who': definition['scope'].get('conditions')}]
    for line in lines:
        tree = {'match': 'all', 'conditions': [line[side] for side in ('who', 'where') if line.get(side)]}
        label = f"Line {line['id']}" if catalogue else 'Scope line'
        check_count_bucket_budget(tag_scope(data, {'conditions': tree})['conditions'], label)


def scope_tree(scope):
    """A rule's conditions, with the older group fields (tags, skills) read as the same lines. None: no conditions."""
    lines = [{'field': f, 'op': 'any', 'values': scope[f]} for f in ('tags', 'capability_ids') if scope.get(f)]
    if scope.get('conditions'):
        lines.append(scope['conditions'])
    return {'match': 'all', 'conditions': lines} if lines else None


def has_session_lines(tree, fields=SESSION_FIELDS):
    return bool(tree) and any(has_session_lines(c, fields) if 'conditions' in c else
                              any(has_session_lines(_bucket_descriptor(v)[0], fields) for v in absolute_values(c) or []) if c['field'] == COUNT_BUCKET else
                              c['field'] in fields
                              for c in tree['conditions'])


def has_person_lines(tree):
    """Whether a tree needs a person, including the original filters inside an internal bucket selector."""
    return bool(tree) and any(has_person_lines(c) if 'conditions' in c else
                              any(has_person_lines(_bucket_descriptor(v)[0]) for v in absolute_values(c) or []) if c['field'] == COUNT_BUCKET else
                              c['field'] not in SESSION_FIELDS
                              for c in tree['conditions'])


def necessary_person_values(tree):
    """Positive Person lists required through ALL or logically equivalent one-condition ANY groups."""
    trees = [tree]
    while trees:
        group = trees.pop()
        if not group or (group.get('match', 'all') != 'all' and len(group.get('conditions') or []) != 1):
            continue
        for line in group.get('conditions') or []:
            if 'conditions' in line:
                trees.append(line)
            elif line['field'] == 'person_ids' and line.get('op', 'any') in {'any', 'is'}:
                values = absolute_values(line)
                if values is not None:
                    yield values


def absolute_values(line):
    """Literal values from a dict/model condition; None means resolution needs a context."""
    operand = line.get('value') if isinstance(line, dict) else getattr(line, 'value', None)
    if operand is None:
        # Internal selectors cache by the stored list's identity; readers never mutate it.
        values = line.get('values') if isinstance(line, dict) else getattr(line, 'values', None)
        return values if values is not None else []

    def literals(value):
        if hasattr(value, 'model_dump'):
            value = value.model_dump(mode='json')
        if isinstance(value, dict):
            if value.get('kind') == 'relative':
                return None
            if value.get('kind') == 'absolute':
                return literals(value['value'])
        if isinstance(value, (list, tuple)):
            result = []
            for item in value:
                values = literals(item)
                if values is None:
                    return None
                result.extend(values)
            return result
        return [] if value is None else [value]

    return literals(operand)


def has_dated_person_lines(tree):
    return bool(tree) and any(has_dated_person_lines(c) if 'conditions' in c else
                              any(has_dated_person_lines(_bucket_descriptor(v)[0]) for v in absolute_values(c) or []) if c['field'] == COUNT_BUCKET else
                              c['field'] in DATED_PERSON_FIELDS
                              for c in tree['conditions'])


_VAL_MOD = None


def _val():
    global _VAL_MOD
    if _VAL_MOD is None:
        from . import validation as mod
        _VAL_MOD = mod
    return _VAL_MOD


NOTHING, LINES, PERSON = range(3)  # what a quota reads at a duty's start besides placement; the rest holds for the whole duty


def rule_holds(data, person_id, shift, a, b, *, rotation_at=None, at_start=NOTHING, role_bindings=None):
    """Values throughout [a, b). A quota names the duty's start (`rotation_at`), at which the person's placement is always read.
    `at_start`: what else is read there. LINES: which narrower line has the duty, with the strength it has then. PERSON: the
    person's ranks, groups and skills too. NOTHING: a day of a share, which must hold for the whole duty."""
    v = _val()
    ancestor_ids, capabilities_for, categories_for, person_rows, valid_dates = (
        v.ancestor_ids, v.capabilities_for, v.categories_for, v.person_rows, v.valid_dates)
    zone = data['organisation']['timezone']
    start_a, start_b = (rotation_at, rotation_at + timedelta(microseconds=1)) if rotation_at is not None else (a, b)
    held_a, held_b = (start_a, start_b) if at_start >= PERSON else (a, b)
    line_a, line_b = (start_a, start_b) if at_start >= LINES else (a, b)

    def date_sets(set_ids=None, entry_names=None):
        if shift is None:
            return None
        from .date_sets import matching_date_sets
        day = aware(shift.get('start') or a).astimezone(zone_info(zone)).date()
        return matching_date_sets(data, day, set_ids, entry_names)

    def dated(name, key, definitions):
        return {r[key] for r in person_rows(data, name, person_id) if r.get(key) and valid_dates(r, held_a, held_b, zone)
                and valid_dates(data.get(definitions, {}).get(r[key], {'active': False}), held_a, held_b, zone)}

    def current_rotation(row):
        cohort = data.get('cohorts', {}).get(row['cohort_id'], {'active': False})
        programme = data.get('programmes', {}).get(cohort.get('programme_id'), {'active': False})
        return (valid_dates(row, start_a, start_b, zone) and valid_dates(cohort, start_a, start_b, zone)
                and (not cohort.get('programme_id') or valid_dates(programme, start_a, start_b, zone)))

    def holds(field, values=()):
        if field == COUNT_BUCKET:
            return {value for value in values if (lambda pair: pair[1] in bucket_keys(pair[0], itself()))(_bucket_descriptor(value))}
        if field in SESSION_FIELDS:
            if shift is None:
                return None
            if field == 'date':
                return aware(shift.get('start') or a).astimezone(zone_info(zone)).date()
            if field == 'date_set_ids':
                return date_sets(values or None)
            if shift.get('_date_projection'):
                return None
            if field == 'usual_assignee_ids':
                from .recurrence import usual_assignee_ids
                return None if shift.get('_quota_subject_context') else usual_assignee_ids(shift)
            if field == 'service_ids':
                return set(shift['service_ids'])
            if field == 'location_ids':
                return set(ancestor_ids(data, shift['location_id'])) if shift.get('location_id') else set()
            return {shift['assignment_type_id']}
        if person_id is None:
            return None
        if (shift is None and person_id in data.get('_project_clinic_skills', ())
                and field in INTERNAL | {'capability_ids'}):
            return None
        if field == 'person_ids':
            return {person_id}
        if field == 'roles':
            bindings = data.get('generation_role_bindings', {}) if role_bindings is None else role_bindings
            return {row['role'] for row in bindings.get(person_id, ())
                    if valid_dates(row, held_a, held_b, zone)}
        if field == OWN_LINE:
            return {o['id'] for o in selector_policies(data, values, person_id=person_id) if valid_dates(o, line_a, line_b, zone)}
        if field == OUTRANKED:
            by_person, others = _winners(data, values)
            return {key for key, c, level in (*by_person.get(person_id, ()), *others) if valid_dates(c, line_a, line_b, zone)
                    and scope_matches_throughout(data, c['definition']['scope'], person_id, shift, a, b, rotation_at=rotation_at, at_start=PERSON if at_start else NOTHING)
                    and (level is None or all(_inherited_level(data, level, person_id, a, b, shift=shift, day=day, rotation_at=rotation_at if at_start else None)
                                              for day in _counted_from(data, c, level, shift)))}
        if field == INHERITED_LEVEL:
            return {value for value in values if _inherited_level(
                data, value, person_id, a, b, shift=shift, day=shift[COUNTED][0] if shift and COUNTED in shift else None)}
        if field == OVERRIDDEN:
            return {o['id'] for o in selector_policies(data, values) if valid_dates(o, a, b, zone)
                    and scope_matches_throughout(data, o['definition']['scope'], person_id, shift, a, b, rotation_at=rotation_at)}
        if field == 'tags':
            person = data.get('_safety_person_tags', data['people']).get(person_id, {})
            return {t.lower() for t in person.get('tags') or []}
        if field == 'category_ids':
            return categories_for(data, person_id, held_a, held_b)
        if field == 'capability_ids':
            if shift is not None and not shift.get('_date_projection'):
                return capabilities_for(data, person_id, shift, held_a, held_b, for_scope=True)
            return {g['capability_id'] for g in person_rows(data, 'grants', person_id) if not g.get('revoked')
                    and valid_dates(g, held_a, held_b, zone) and valid_dates(data['capabilities'].get(g['capability_id'], {'active': False}), held_a, held_b, zone)}
        if field == 'programme_ids':
            return dated('programme_memberships', 'programme_id', 'programmes')
        if field == 'eligible_service_ids':  # clinics the person may work throughout [a, b)
            return {r['service_id'] for r in person_rows(data, 'eligibilities', person_id) if valid_dates(r, held_a, held_b, zone)}
        if field == 'rotation_type_ids':
            return {r['rotation_type_id'] for r in person_rows(data, 'rotations', person_id)
                    if r.get('rotation_type_id') and current_rotation(r)
                    and valid_dates(data.get('rotation_types', {}).get(r['rotation_type_id'], {'active': False}), start_a, start_b, zone)}
        if field == 'cohort_ids':
            # Cohort membership follows a current rotation, never one that ended or has not started.
            return {r['cohort_id'] for r in person_rows(data, 'rotations', person_id)
                    if current_rotation(r)}
        return set()
    itself = ref(holds)  # Weak: a reader that held itself would keep the whole snapshot until a cycle collection.
    holds.locations = data.get('locations', {})
    holds.date_sets = date_sets
    holds.bucket_cache = data.get('_bucket_keys_cache')
    holds.bucket_context = (person_id if rotation_at is None else (person_id, rotation_at, at_start), shift, a, b)
    holds.relative_context = (data, shift, a)
    return holds


def _rule_context(data, shift, start):
    organisation = data['organisation']
    zone, week_start = organisation['timezone'], organisation.get('week_start')
    if week_start is None:
        raise ValueError('Duty-relative dates require the configured department week start')
    day = aware(shift.get('start') or start).astimezone(zone_info(zone)).date() if shift is not None else None
    cache = data.setdefault('_condition_contexts', {})
    key = (zone, week_start, day)
    if key not in cache:
        cache[key] = EvaluationContext(timezone=zone, week_start=week_start, duty_day=day, context='rule')
    return cache[key]


def multiple_versions(policies):
    """Rules for which line identity also needs a revision."""
    first, versioned = {}, set()
    for row in policies:
        revision = row.get('revision', 1)
        if first.setdefault(row['id'], revision) != revision:
            versioned.add(row['id'])
    return versioned


def catalogue_source_policy(policy, versioned):
    if policy['id'] not in versioned:
        return policy
    return {**policy, '_catalogue_source_id': f"{policy['id']}:{policy.get('revision', 1)}"}


def _active_policy(policy):
    return policy['status'] == 'active' and policy.get('active', True) and not policy.get('_v2_source_projection_only')


def concurrent_active_versions(policies):
    return multiple_versions(row for row in policies if _active_policy(row))


def source_index(policies, cache=None):
    """Original catalogue applicability indexed once, namespaced by policy and line, including None-only lines."""
    entry = cache.get(id(policies)) if cache is not None else None
    if entry is None or entry[0] is not policies or entry[2] != len(policies):
        from .rule_lines import source_lines
        lines, seen, by_id, by_owner = {}, {}, {}, {}
        versioned = None
        for p in policies:  # a reader holding stored catalogue rules (not yet read as copies) still finds their lines
            by_id.setdefault(p['id'], []).append(p)
            by_owner.setdefault((p['id'], (p.get('template_line') or {}).get('person_id')), []).append(p)
            for line in p.get('_legacy_own_lines', ()):
                by_owner.setdefault((p['id'], line['template_line']['person_id']), []).append(line)
            if '_catalogue_sources' not in p:
                if p['definition']['rule']['kind'] != 'catalogue' or not _active_policy(p):
                    continue
                if versioned is None:
                    versioned = concurrent_active_versions(policies)
                p = catalogue_source_policy(p, versioned)
            sources = source_lines(p)
            if id(sources) not in seen:
                lines.update({key: {**source, 'key': key} for key, source in sources.items()})
                seen[id(sources)] = sources  # kept, or the next rule's lines could get this address and be skipped
        entry = (policies, lines, len(policies), {}, {}, {}, {}, by_id, by_owner)
        if cache is not None:
            cache[id(policies)] = entry
    return entry


def selector_policies(data, values, *, person_id=None):
    """Internal selectors inspect their referenced copies, not every expanded rule for every duty."""
    policies, cache = data.get('policies', []), data.get('_line_index_cache')
    if cache is None:
        return (row for p in policies if p['id'] in values
                for row in ((p, *p.get('_legacy_own_lines', ())) if person_id is not None else (p,))
                if person_id is None or (row.get('template_line') or {}).get('person_id') == person_id)
    entry = source_index(policies, cache)
    return (p for value in values for p in (entry[7].get(value, ()) if person_id is None
            else entry[8].get((value, person_id), ())))


def _winners(data, values):
    """Original source lines referenced by a selector, indexed by explicitly named people when possible."""
    from .validation import named_people
    entry = source_index(data.get('policies', []), data.get('_line_index_cache'))
    found = entry[3].get(id(values))
    if found is None or found[0] is not values:
        by_person, others = {}, []
        for i in values:
            source, guard = outranking_source(i)
            copy = entry[1].get(source)
            named = None if copy is None else named_people(copy['definition']['scope'])
            if copy is not None and named is None:
                others.append((i, copy, guard))
            for p in named or ():
                by_person.setdefault(p, []).append((i, copy, guard))
        found = entry[3][id(values)] = (values, by_person, others)
    return found[1], found[2]


def outranking_source(value):
    """The source line and its optional inherited-level selector."""
    return (level_selector(value)[0], value) if '#' in value else (value, None)


def level_selector(value):
    """A source, number, fixed level and optional materialized quota-window dates (internal only)."""
    selector, *window = value.partition(_CHOICE)[0].split('@')
    source, number, level = selector.rsplit('#', 2)
    return source, number, level, tuple(window)


# Behind it: what one choice of "Count: Each" asks of a duty, quoted: the duties for which a strength is asked.
_CHOICE = '|choice='


@lru_cache(maxsize=2048)
def _choice_scope(where):
    """The duties a strength is asked for, as a scope: one object for equal text, for the caches by identity."""
    return {'conditions': json.loads(unquote(where))}


def _windowed(value, start, end):
    selector, mark, where = value.partition(_CHOICE)
    return f"{selector.split('@')[0]}@{start}@{end}{mark}{where}"


def bind_level_window(scope, start, end):
    """Quota windows resolve inherited strength over their own block without changing shared source descriptors. The guard
    of a line that takes over is bound to the same window, so that it takes over only where it is itself in force."""
    def tree(t):
        return {**t, 'conditions': [tree(c) if 'conditions' in c else
            {**{key: value for key, value in c.items() if key != 'value'},
             'values': [json.dumps([tree(_bucket_descriptor(v)[0]), _bucket_descriptor(v)[1]], sort_keys=True)
                        for v in absolute_values(c) or []]} if c['field'] == COUNT_BUCKET else
            {**{key: value for key, value in c.items() if key != 'value'},
             'values': [_windowed(v, start, end) if '#' in v else v for v in absolute_values(c) or []]}
            if c['field'] in (INHERITED_LEVEL, OUTRANKED) else c
            for c in t['conditions']]}
    return {**scope, 'conditions': tree(scope['conditions'])} if scope.get('conditions') else scope


def without_level(scope):
    """The scope of a line whatever strength it takes at the moment: which work it counts, not when it is in force."""
    def tree(t):
        kept = []
        for c in t['conditions']:
            if 'conditions' in c:
                if (inner := tree(c))['conditions'] or not c['conditions']:
                    kept.append(inner)
            elif c['field'] == COUNT_BUCKET:
                kept.append({**{key: value for key, value in c.items() if key != 'value'},
                             'values': [json.dumps([tree(_bucket_descriptor(v)[0]), _bucket_descriptor(v)[1]], sort_keys=True)
                                        for v in absolute_values(c) or []]})
            elif c['field'] != INHERITED_LEVEL:
                kept.append(c)
        return {**t, 'conditions': kept}

    def follows(t):
        return any(follows(c) if 'conditions' in c else c['field'] == INHERITED_LEVEL
                   or c['field'] == COUNT_BUCKET and any(INHERITED_LEVEL in v for v in absolute_values(c) or ())
                   for c in t['conditions'])
    conditions = scope.get('conditions')
    if not conditions or not follows(conditions):
        return scope
    rest = tree(conditions)
    return {**scope, 'conditions': rest if rest['conditions'] else None}


def _source_points(sources, a, b, zone, cache=None):
    if cache is not None and sources:
        key = ('source_points', id(sources), zone)
        known = cache.get(key)
        if known is None or known[0] is not sources:
            points = tuple(sorted({local_midnight(str(source[f]), zone)
                                   for source in sources for f in ('starts_on', 'ends_on') if source.get(f)}))
            cache[key] = (sources, points)
        else:
            points = known[1]
        return set(points[bisect_right(points, a):bisect_left(points, b)])
    return {t for source in sources for f in ('starts_on', 'ends_on') if source.get(f)
            if a < (t := local_midnight(str(source[f]), zone)) < b}


def selector_sources(policies, tree, cache=None):
    """Referenced catalogue descriptors and legacy policy rows, including sources of an inherited level."""
    return selector_dependencies(policies, tree, cache)[0]


def selector_dependencies(policies, tree, cache=None):
    """Return referenced rows and the exact (source, number) pairs read for inherited levels."""
    if not tree:
        return [], []
    if cache is not None:
        no_selectors = cache.get('no_selector_trees')
        if no_selectors is not None and no_selectors.get(id(tree)) is tree:
            return [], []
    entry = cache.get(id(policies)) if cache is not None else None
    found = entry[5].get(id(tree)) if entry is not None and entry[0] is policies and entry[2] == len(policies) else None
    if found is not None and found[0] is tree:
        return found[1]
    refs, inherited, policy_refs, owner_refs = set(), [], set(), set()
    def visit(t):
        for c in (t or {}).get('conditions') or []:
            if 'conditions' in c:
                visit(c)
            elif c['field'] == COUNT_BUCKET:
                for value in absolute_values(c) or []:
                    visit(_bucket_descriptor(value)[0])
            elif c['field'] == OUTRANKED:
                for value in absolute_values(c) or []:
                    key, guard = outranking_source(value)
                    refs.add(key)
                    if guard:
                        inherited.append((key, level_selector(guard)[1]))
            elif c['field'] == OVERRIDDEN:
                policy_refs.update(absolute_values(c) or [])
            elif c['field'] == OWN_LINE:
                owner_refs.update(absolute_values(c) or [])
            elif c['field'] == INHERITED_LEVEL:
                for value in absolute_values(c) or []:
                    key, number, _, _ = level_selector(value)
                    refs.add(key)
                    inherited.append((key, number))
    visit(tree)
    if not refs and not policy_refs and not owner_refs:
        if cache is not None:
            no_selectors = cache.setdefault('no_selector_trees', {})
            if len(no_selectors) < MAX_CONDITION_MEMO:
                no_selectors[id(tree)] = tree
        return [], []
    entry = source_index(policies, cache)
    index = entry[1]
    for key, number in inherited:
        refs.update(index.get(key, {}).get('inherit', {}).get(number, {}).get('sources', ()))
    sources = [index[key] for key in sorted(refs) if key in index]
    if policy_refs or owner_refs:
        sources.extend(p for p in policies if p['id'] in policy_refs or p['id'] in owner_refs)
        sources.extend(line for p in policies if p['id'] in owner_refs for line in p.get('_legacy_own_lines', ()))
    result = sources, inherited
    entry[5][id(tree)] = (tree, result)
    return result


def _sources_of_person(sources, person_id, cache):
    """The sources that can hold for this person: a line that names only other people never does. Hundreds of own lines
    stand behind one line for everyone, so who names whom is read once per list."""
    known = cache.get(('sources_by_person', id(sources))) if cache is not None else None
    if known is None or known[0] is not sources:
        from .validation import named_people
        anyone, by_person = [], {}
        for position, source in enumerate(sources):
            named = named_people(source['definition']['scope'])
            for row in [anyone] if named is None else [by_person.setdefault(p, []) for p in named]:
                row.append((position, source))
        known = sources, anyone, by_person
        if cache is not None:
            cache[('sources_by_person', id(sources))] = known
    _, anyone, by_person = known
    return [source for _, source in sorted([*anyone, *by_person.get(person_id, ())], key=lambda row: row[0])]


def selector_scopes(policies, scopes, cache=None, *, person_id=None):
    """Include the scopes that supply applicability or strength through internal selectors; for one person, theirs only."""
    scopes = list(scopes)
    seen = {id(scope) for scope in scopes}
    for scope in scopes:
        sources = selector_sources(policies, scope.get('conditions'), cache)
        for source in sources if person_id is None or not sources else _sources_of_person(sources, person_id, cache):
            referred = source['definition']['scope']
            if id(referred) not in seen:
                seen.add(id(referred))
                scopes.append(referred)
    return scopes


def _number_of(source, number):
    """A line's number as its source descriptor holds it, or None where an incomplete descriptor names none."""
    return (source.get('numbers') or {}).get(number)


def _counted_from(data, line, level, shift):
    """The days that name the weeks a duty is counted in: its own (None) and, for hours, the first day of a week it runs on into.
    A narrower must replaces a broader one for that duty only as a must in both: otherwise its hours in one week would be missing."""
    if shift and COUNTED in shift:
        return (shift[COUNTED][0],)  # one week's part of it: asked for that week alone
    if not shift or not shift.get('end') or not line.get('inherit', {}).get(level_selector(level)[1], {}).get('hours'):
        return (None,)
    tz = zone_info(data['organisation']['timezone'])
    last = (aware(shift['end']) - timedelta(microseconds=1)).astimezone(tz).date()
    edge = last - timedelta(days=(last.weekday() - data['organisation'].get('week_start', 0)) % 7)
    return (None, edge) if aware(shift['start']).astimezone(tz).date() < edge else (None,)


def _inherited_level(data, value, person, a, b, *, shift=None, day=None, rotation_at=None):
    """`rotation_at`: a quota asks for the duty that starts then, and reads the lines above as it reads its own (`rule_holds`)."""
    from .recurrence import usual_assignee_ids
    from .rule_lines import LEVELS, strength_of
    from .validation import valid_dates
    key, number, wanted, window = level_selector(value)
    entry, zone = source_index(data.get('policies', []), data.get('_line_index_cache')), data['organisation']['timezone']
    index = entry[1]
    mine = index.get(key)
    setting = (mine or {}).get('inherit', {}).get(number)
    if setting is None:
        return False  # an incomplete source pool never grants an arbitrary inherited level
    # "No limit" frees no more than it stands for: it is read at each duty. A number is one strength in its window.
    # A descriptor without the number says nothing of "No limit": it is read as a number.
    held = _number_of(mine, number)
    unlimited = number != 'apply' and held is not None and held.get('value') is None
    block = None if unlimited else window or setting.get('block')
    # Nonquota strengths follow this duty's clinic/department-specific skills. A quota still resolves one strongest
    # person/window level, rather than multiplying its budget for each clinic or duty type.
    context_shift = None if block else shift
    context = (context_shift['assignment_type_id'], tuple(sorted(context_shift.get('service_ids') or [])),
               context_shift.get('location_id'), usual_assignee_ids(context_shift)) if context_shift is not None else None
    tz = zone_info(zone)
    duty_day = (day or aware(context_shift.get('start') or a).astimezone(tz).date()) if context_shift is not None else None
    # A limit per calendar week has one strength in each week, as a quota has in each window.
    week = None
    if duty_day is not None and setting.get('window') == 'week' and not unlimited:
        first = duty_day - timedelta(days=(duty_day.weekday() - data['organisation'].get('week_start', 0)) % 7)
        week = local_midnight(str(first), zone), local_midnight(str(first + timedelta(days=7)), zone)
    # "Count: Each" keeps one limit for each choice, so each has its own strength: from the duties that choice counts.
    choice = value.partition(_CHOICE)[2] if block or week else ''
    cache, cache_key = entry[4], (person, context, duty_day, key, number, tuple(block) if block else (a, b, rotation_at), choice)
    if cache_key in cache:
        return wanted == cache[cache_key]
    sources = [index[k] for k in setting['sources'] if k in index]
    timeline_key = (person, context, tuple(setting['sources']), number, setting['fallback'])
    timelines = data['_line_index_cache'].setdefault('timelines', {}) if '_line_index_cache' in data else entry[6]
    timeline = timelines.get(timeline_key)
    if timeline is None:
        dates = data.get('_person_dates_cache')
        if dates is not None:
            if ('points', person) not in dates:
                dates[('points', person)] = _change_points(data, person)
            points = dates[('points', person)]
        else:
            points = _change_points(data, person)
        boundaries = {local_midnight(str(s[f]), zone) for s in sources
                      for f in ('starts_on', 'ends_on') if s.get(f)}
        timed = not all(_val().every_day_all_day(s['definition']['scope']) for s in sources)
        timeline = timelines[timeline_key] = (tuple(sorted(set(points) | boundaries)), {}, timed)
    start = None if block else rotation_at  # a counting period has one strength, whichever duty asks

    def at(lo, hi, duty=context_shift):
        duty_context = (duty['assignment_type_id'], tuple(sorted(duty.get('service_ids') or [])),
                        duty.get('location_id'), usual_assignee_ids(duty)) if duty is not None else None
        day = aware(duty.get('start') or lo).astimezone(tz).date() if duty is not None else None
        interval = (duty_context, day, bisect_right(timeline[0], lo), bisect_left(timeline[0], hi),
                    # Lines for some weekdays or hours answer by the exact stretch (#4802), others alike between two dates.
                    (lo.timestamp(), hi.timestamp()) if timeline[2] and duty is not None else None, start)
        if interval in timeline[1]:
            return timeline[1][interval]
        matched = [s for s in sources if valid_dates(s, *((start, start + timedelta(microseconds=1)) if start else (lo, hi)), zone)
                    and scope_matches_throughout(data, s['definition']['scope'], person, duty, lo, hi, rotation_at=start, at_start=PERSON if start else NOTHING)]
        nearest = max((s['tier'] for s in matched), default=0)
        resolved = max((strength_of(_number_of(s, number) or {}) for s in matched if s['tier'] == nearest),
                       key=LEVELS.index, default=setting['fallback'])
        timeline[1][interval] = resolved
        return resolved
    def chosen(start, end, duty=None):  # Whether the choice asked for counts such a duty on this part of the window.
        duty = duty if duty and not duty.get('_date_projection') else {'_date_projection': True, 'start': start, 'end': end}
        return not choice or scope_applies(data, _choice_scope(choice), person, duty, start, end)

    # A changing level does not create extra quota budgets: one obligation per person, window and choice, at the strongest
    # resolved level encountered while its original subject scope applies. Its contribution scope is unchanged.
    if block:
        data = {**data, '_bucket_keys_cache': None}
        a, b = (local_midnight(str(day), zone) for day in block)
        points = sorted(set(change_points(data, person, a, b)) | _source_points([mine, *sources], a, b, zone))
        department = next(p['department_id'] for p in data['policies'] if p['id'] == mine['policy_id'])
        scopes = [mine['definition']['scope'], *(s['definition']['scope'] for s in sources)]
        budget = data.get('_quota_subject_context_budget')
        if budget is None:
            budget = timelines.setdefault('scope_context_budget', [SCOPE_CONTEXT_BUDGET])
        # A line speaks only on its own weekdays and hours: a part of the window without any says nothing of its strength.
        # Where the whole window has none, the parts are read as they are: a must never vanishes.
        clocks = {k: mine['definition']['scope'][k] for k in ('weekdays', 'start_time', 'end_time') if k in mine['definition']['scope']}
        timed, parts = not _val().every_day_all_day(clocks), cache.get(('parts', *cache_key[:-1])) if choice else None
        if parts is None:
            # The choices share one reading of the window. It takes from the report's budget what a rule without choices
            # takes, which stops at the first must; the rest is read for the choices alone.
            parts, purse = [], [budget[0]] if choice else budget
            try:
                for lo, hi in zip(points, points[1:] + [b]):
                    for part_start, part_end, duty in _scope_duty_contexts(data, scopes, person, lo, hi, department, budget=purse):
                        if (valid_dates(mine, part_start, part_end, zone)
                            and scope_matches_throughout(data, mine['definition']['scope'], person, duty, part_start, part_end)):
                            level = at(part_start, part_end, duty)
                            speaks = not timed or bool(_val().scope_intervals(data, clocks, person, part_start, part_end))
                            parts.append((part_start, part_end, duty, level, speaks))
                            if speaks and level == LEVELS[-1]:
                                if not choice:  # One exact mandatory witness already establishes the strongest level.
                                    cache[cache_key] = level
                                    return wanted == level
                                if purse[0] != math.inf:
                                    budget[0], purse[0] = purse[0], math.inf
            finally:
                if choice and purse[0] != math.inf:
                    budget[0] = purse[0]
            if choice:
                cache[('parts', *cache_key[:-1])] = parts
        spoken = sorted((part for part in parts if part[4]), key=lambda part: -LEVELS.index(part[3])) or parts
        levels = [level for *_, level, _ in spoken]
        if len(set(levels)) > 1 and spoken[0][4]:  # the strongest of the choice; of the window where the choice has no part of it
            levels = next(([level] for start, end, duty, level, _ in spoken if chosen(start, end, duty)), levels)
    elif week is not None:
        points = set(change_points(data, person, *week)) | _source_points([mine, *sources], *week, zone)
        dated = has_session_lines(scope_tree(mine['definition']['scope']), {'date', 'date_set_ids'})
        if dated:  # The line counts a duty by its date: ask for one like this on each day of the week.
            data = {**data, '_bucket_keys_cache': None}
            points |= {local_midnight(str(first + timedelta(days=n)), zone) for n in range(7)}
        levels = []
        for lo, hi in zip(points := sorted(points), points[1:] + [week[1]]):
            duty = {**context_shift, 'start': lo, 'end': hi} if dated else context_shift
            if chosen(lo, hi, duty) and valid_dates(mine, lo, hi, zone) and scope_matches_throughout(data, mine['definition']['scope'], person, duty, lo, hi):
                levels.append(at(lo, hi, duty))
        levels = levels or [at(a, b)]
    else:
        levels = [at(a, b)]
    resolved = max(levels, key=LEVELS.index) if levels else None
    cache[cache_key] = resolved
    return wanted == resolved


def conditions_match(data, tree, person_id, shift, a, b):
    return tree is None or evaluate(tree, rule_holds(data, person_id, shift, a, b))


def cover_trigger_ids(data, rule, shift, person_ids):
    """Select triggers from the given people, using person facts at the duty's start."""
    tree = rule.get('when_conditions')
    if not tree:
        named = rule.get('when_person_ids')
        return set(named).intersection(person_ids) if named else set()
    start = aware(shift['start'])
    end = start + timedelta(microseconds=1)
    data = safety_scope_inputs(data, rule)
    bindings = data.get('staffing_role_bindings')
    cache = data.get('_cover_trigger_cache')
    # A run owns the cache. The policy tree and duty stay alive with their identity-keyed results.
    matches = cache.setdefault((id(tree), id(shift), start), (tree, shift, {}))[2] if cache is not None else {}
    triggers = set()
    for pid in person_ids:
        if pid not in matches:
            matches[pid] = evaluate(tree, rule_holds(data, pid, shift, start, end, role_bindings=bindings))
        if matches[pid]:
            triggers.add(pid)
    return triggers


COMPANION_PREVIEW_DAYS = 31


def companion_supervision_preview(data, rule, scope, department_id, people, a, b):
    """Authoring preview of one per-supervisor Companion cover line on its own dates [a, b), before any duty exists:
    (whether a duty type its where can reach has supervision set up, whether one of `people`, active that day, whom the
    trigger selects is a qualified supervisor on one in force that day). With no supervised duty type in reach,
    qualification is judged on the department's supervised duty types, so setting up supervision is reported apart
    from people who could not supervise anyway. Unknown session fields count as met, so a where naming only clinics,
    places or times reaches every duty type. Reads `data` and never changes it.
    ponytail: one possible duty per local day for at most COMPANION_PREVIEW_DAYS days of [a, b), and one per clinic a
    supervising grant names; a longer dated line is judged on its first month. Upgrade: walk the people's change points."""
    from .validation import (authority_intervals, person_active_for_interval, qualified_supervisor, session_scope,
                             valid_dates, within_dates)
    zone = data['organisation']['timezone']
    where = _requirements(session_scope(scope))
    department = [typ for typ in data['types'].values()
                  if typ['department_id'] == department_id and (typ.get('definition') or {}).get('supervision')
                  and within_dates(typ, a, b, zone)]

    def reaches(type_id):
        return not where or evaluate({'conditions': where},
                                     lambda field, values=(): {type_id} if field == 'assignment_type_ids' else None)

    reached = [typ for typ in department if reaches(typ['id'])]
    view = {**data, '_supervision_commitments': {}, '_cover_trigger_cache': None,
            '_capabilities_cache': None, '_categories_cache': None}
    candidates = [(typ, sorted({g['service_id'] for g in data.get('grants', ()) if g.get('service_id')
                                and g['capability_id'] == typ['definition']['supervision']['capability_id']}))
                  for typ in reached or department]
    for lo, hi in authority_intervals(data, a, b)[:COMPANION_PREVIEW_DAYS]:
        triggers = None
        for typ, clinics in candidates:
            if not valid_dates(typ, lo, hi, zone):
                continue
            for services in ([], *([clinic] for clinic in clinics)):
                duty = {'id': '', 'assignment_type_id': typ['id'], 'service_ids': services,
                        'start': lo.isoformat(), 'end': hi.isoformat()}
                if triggers is None:
                    # Trigger fields are person facts (COMPANION_TRIGGER_FIELDS): one answer per day for every duty.
                    here = [pid for pid in people if person_active_for_interval(view, pid, lo, hi)]
                    triggers = sorted(cover_trigger_ids(view, rule, duty, here))
                if any(qualified_supervisor(view, duty, {'person_id': pid, 'participation': 'supervisor'}, lo, hi,
                                            definition=typ['definition']) for pid in triggers):
                    return bool(reached), True
    return bool(reached), False


def supervisor_condition(rule):
    """Read stored names and authored supervisor conditions as the same person selector."""
    tree = rule.get('supervisor_conditions')
    if tree is not None:
        return tree
    names = rule.get('supervisor_ids')
    return {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': names}]} if names else None


def eligible_supervisors(data, rule, shift, supervisors):
    """Select eligible members of the supplied supervisor pool throughout the duty."""
    tree = supervisor_condition(rule)
    if tree is None:
        return set(supervisors)
    scope = {'conditions': tree}
    a, b = aware(shift['start']), aware(shift['end'])
    return {pid for pid in supervisors if scope_matches_throughout(data, scope, pid, shift, a, b)}


def scope_applies(data, scope, person_id, shift, a, b):
    """An obligation applies if its complete scope holds at any moment (None shift: person-side reach)."""
    if not scope and a is not None and b is not None:
        return a < b
    line_cache = data.get('_line_index_cache')
    if line_cache is not None and a is not None and b is not None:
        univ = line_cache.get('universal_scopes')
        if univ is None:
            univ = line_cache['universal_scopes'] = {}
        entry = univ.get(id(scope))
        if entry is None or entry[0] is not scope:
            u = is_universal_scope(scope)
            if len(univ) < MAX_CONDITION_MEMO:
                univ[id(scope)] = (scope, u)
        else:
            u = entry[1]
        if u:
            return a < b
    return any(matched for _, _, matched in scope_segments(data, scope, person_id, shift, a, b))


def _duty_facts(tree, required=True):
    """What a tree reads of a duty that session_matches leaves open: (its clinics, place, type or skills, its day,
    its usual people, anything else). It answers a session line that must hold (`required`: no any group around it) by itself."""
    found = (False,) * 4
    lines = (tree or {}).get('conditions') or ()
    required = required and ((tree or {}).get('match', 'all') == 'all' or len(lines) == 1)
    for line in lines:
        if 'conditions' in line:
            facts = _duty_facts(line, required)
        elif required and line['field'] in SESSION_FIELDS:
            continue
        else:
            field = line['field']
            of_setup, of_day = field in SESSION_SETUP_FIELDS or field == 'capability_ids', field in {'date', 'date_set_ids'}
            usual = field == 'usual_assignee_ids'
            facts = of_setup, of_day or _has_relative(line.get('value')), usual, not (
                of_setup or of_day or usual or field in PURE_PERSON_SCOPE_FIELDS)
        found = tuple(map(max, found, facts))
    return found


def people_by_duty(data, scope, people, a, b):
    """A reader of the people among `people` a scope applies to on a duty: `scope_applies` asked of each person, once
    per set of duty facts the scope reads instead of once per duty. For one immutable read over [a, b)."""
    from .recurrence import usual_assignee_ids
    session_matches = _val().session_matches
    tz = zone_info(data['organisation']['timezone'])
    setup, day, usual, other = _duty_facts(scope_tree(scope))
    found = {}

    def read(shift):
        if not session_matches(data, scope, shift):
            return frozenset()
        facts = (setup and (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id')),
                 day and aware(shift.get('start') or a).astimezone(tz).date(),
                 usual and usual_assignee_ids(shift), other and shift['id'])
        if facts not in found:
            found[facts] = frozenset(pid for pid in people if scope_applies(data, scope, pid, shift, a, b))
        return found[facts]
    return read


def _bound_bucket_tree(tree, key, path=''):
    """Bind one bucket to ordinary predicates before a projection removes field paths."""
    if 'conditions' not in tree:
        if tree.get('count') == 'each' and tree.get('op') != 'none' and key is not None:
            values = [value for atom, value in key if atom == path + ':' + tree['field']]
            return ({'match': 'all', 'conditions': [
                tree, {**{k: v for k, v in tree.items() if k not in {'value', 'count'}},
                       'op': 'any', 'values': values}]} if values else {'conditions': []})
        return tree
    children = tree.get('conditions') or []
    if key is not None and tree.get('count') == 'each':
        selected = next((int(value) for atom, value in key if atom == path + ':group'), None)
        if selected is None or not 0 <= selected < len(children):
            return {'conditions': []}
        rest = tuple(atom for atom in key if atom[0] != path + ':group')
        return {**tree, 'conditions': [
            _bound_bucket_tree(child, rest if n == selected else None, f'{path}.{n}' if path else str(n))
            for n, child in enumerate(children) if tree.get('match', 'all') == 'all' or n == selected]}
    bound = []
    for n, child in enumerate(children):
        child_path = f'{path}.{n}' if path else str(n)
        child_key = None if key is None else tuple(atom for atom in key
            if atom[0].split(':')[0] == child_path or atom[0].startswith(child_path + '.'))
        if key is not None and tree.get('match', 'all') == 'any' and child_key != key:
            continue
        bound.append(_bound_bucket_tree(child, child_key, child_path))
    return {**tree, 'conditions': bound}


def chosen_scope(scope):
    """The scope of one choice of "Count: Each", without what only its other choices ask for."""
    def opened(node):
        if 'conditions' in node:
            return {**node, 'conditions': [opened(child) for child in node['conditions']]}
        return node if node.get('field') != COUNT_BUCKET else {'match': 'any', 'conditions': [
            _bound_bucket_tree(*_bucket_descriptor(value)) for value in absolute_values(node) or []]}
    return {**scope, 'conditions': opened(scope['conditions'])} if scope.get('conditions') else scope


def quota_day_scope(scope):
    """Duty dates, clocks and skills select counted work, not departmental presence."""
    duty_fields = {'date', 'date_set_ids', 'weekdays', 'start_time', 'end_time', 'capability_ids'}
    def project(node):
        if 'conditions' not in node:
            return None if node.get('field') in duty_fields else node
        children = [project(child) for child in node.get('conditions', [])]
        if node.get('match', 'all') == 'any' and None in children:
            return None
        kept = [child for child in children if child is not None]
        return {**node, 'conditions': kept} if kept or not children else None
    result = {k: v for k, v in chosen_scope(scope).items() if k not in duty_fields}
    if result.get('conditions'):
        result['conditions'] = project(result['conditions'])
    return result


def without_replacements(scope):
    """The scope as its own line states it: the days on which another line replaces it are kept. The same object when none does."""
    tree = scope.get('conditions')
    own = _own_tree(tree) if tree else tree
    return scope if own is tree else {**scope, 'conditions': own}


def _own_tree(node):
    if 'conditions' not in node:
        if node['field'] == COUNT_BUCKET:
            values = list(absolute_values(node) or [])
            own = [_own_bucket(value) for value in values]
            return node if own == values else {**{k: v for k, v in node.items() if k != 'value'}, 'values': own}
        return None if node['field'] in {OVERRIDDEN, OUTRANKED} and node.get('op') == 'none' else node
    if node.get('match', 'all') != 'all' or node.get('count') == 'each':
        return node
    kept = [child for item in node['conditions'] if (child := _own_tree(item)) is not None]
    if len(kept) == len(node['conditions']) and all(a is b for a, b in zip(kept, node['conditions'])):
        return node
    return {**node, 'conditions': kept} if kept else None


@lru_cache(maxsize=2048)
def _own_bucket(text):
    """"Count: Each" holds the whole tree in one selector, with its choices named by their place in the tree.
    Replacements stand after the line's own conditions (`and_scope_conditions`), so every choice keeps its place."""
    tree, key = json.loads(text)
    own = _own_tree(tree)
    return text if own is tree else json.dumps([own, key], sort_keys=True)


def quota_target_scope(scope):
    """Counting scope for target acceptance. Eligibility and line precedence are checked live."""
    def project(node):
        if 'conditions' not in node:
            field = node['field']
            if field == COUNT_BUCKET:
                return project({'match': 'any', 'conditions': [
                    _bound_bucket_tree(*_bucket_descriptor(value)) for value in absolute_values(node) or []]})
            return None if field in PERSON_FIELDS or field in INTERNAL else node
        kept = [condition for child in node['conditions'] if (condition := project(child)) is not None]
        if len(kept) == 1 and node.get('count') != 'each':
            return kept[0]
        return {**node, 'conditions': kept} if kept else None

    result = {k: v for k, v in scope.items() if k != 'conditions' and k not in PERSON_SCOPE_KEYS}
    if scope.get('conditions') and (condition := project(scope['conditions'])) is not None:
        result['conditions'] = condition
    return result


MAX_CONDITION_MEMO = 4096

PURE_PERSON_SCOPE_FIELDS = frozenset({
    'person_ids', 'tags', 'category_ids', 'programme_ids',
    'eligible_service_ids', 'rotation_type_ids', 'cohort_ids',
})


def _tree_fields_in(tree, allowed):
    if not tree:
        return True
    for c in tree.get('conditions') or ():
        if 'conditions' in c:
            if not _tree_fields_in(c, allowed):
                return False
        elif c.get('field') not in allowed:
            return False
    return True


def _scope_meta(scope, rotation_mode, cache):
    v = _val()
    category_scope_ids, every_day_all_day = v.category_scope_ids, v.every_day_all_day
    meta_cache = cache.setdefault('scope_meta', {}) if cache is not None else None
    key = (id(scope), rotation_mode)
    if meta_cache is not None:
        entry = meta_cache.get(key)
        if entry is not None and entry[0] is scope:
            return entry
    tree = {'match': 'all', 'conditions': _requirements(scope)} if rotation_mode else scope_tree(scope)
    clocks = {k: scope[k] for k in ('weekdays', 'start_time', 'end_time') if k in scope} if rotation_mode else None
    clock_filtered = bool(clocks) and not every_day_all_day(clocks)
    dated_scope = bool(has_dated_person_lines(tree) or category_scope_ids(scope)
                       or scope.get('programme_id') or scope.get('rotation_type_id'))
    raw_conditions = scope.get('conditions')
    pure_person = bool(rotation_mode and not clock_filtered and _tree_fields_in(tree, PURE_PERSON_SCOPE_FIELDS))
    entry = (scope, tree, clocks, clock_filtered, dated_scope, raw_conditions, pure_person)
    if meta_cache is not None and len(meta_cache) < MAX_CONDITION_MEMO:
        meta_cache[key] = entry
    return entry


_SCOPE_CACHE_LIMIT = 65_536
_CLOCK_KEYS = ('weekdays', 'start_time', 'end_time')


def _reads_only_setup(tree):
    """Without a person, whether the tree can only look at the duty's clinics, place and type (person lines count as met)."""
    return not tree or all(_reads_only_setup(c) if 'conditions' in c else
                           c['field'] != COUNT_BUCKET and not _has_relative(c.get('value'))
                           and (c['field'] not in SESSION_FIELDS or c['field'] in SESSION_SETUP_FIELDS)
                           for c in tree.get('conditions') or ())


def _session_answer(data, scope, shift, a, b):
    """What a scope says about part of a session and no person: True, False, or None when only the full check knows.

    Dates, date sets and usual people come from the session itself, so only a clock makes the answer differ between
    parts of one session. The rest of a clock scope is still asked once: when that fails, no part can match.
    Scopes that read setup alone share one answer between sessions with the same setup.
    """
    entry = data.scope_answers.get(id(scope))
    if entry is None:
        if len(data.scope_answers) >= _SCOPE_CACHE_LIMIT:
            return None
        every_day_all_day = _val().every_day_all_day
        any_time = {k: v for k, v in scope.items() if k not in _CLOCK_KEYS}
        clock = {k: scope[k] for k in _CLOCK_KEYS if k in scope}
        timed = clock.get('weekdays', _ALL_WEEKDAYS) is None or not every_day_all_day(clock)
        entry = data.scope_answers[id(scope)] = (  # Holds the scope, so its id cannot be reused meanwhile.
            scope, any_time, timed, every_day_all_day(any_time), _reads_only_setup(scope_tree(scope)), {})
    _, any_time, timed, enrolment_free, setup_only, answers = entry
    if not enrolment_free:
        return None
    kind = data.session_kinds.get(id(shift))
    if kind is None:
        if not shift.get('start') or shift.get('_date_projection') or len(data.session_kinds) >= _SCOPE_CACHE_LIMIT:
            return None
        kind = data.session_kinds[id(shift)] = (
            shift, (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id')))
    key = kind[1] if setup_only else id(shift)
    answer = answers.get(key)
    if answer is None:
        answer = answers[key] = all(matched for _, _, matched in scope_segments(data, any_time, None, shift, a, b))
    return None if answer and timed else answer


def scope_matches_throughout(data, scope, person_id, shift, a, b, *, rotation_at=None, at_start=NOTHING):
    """Counting, qualification and relaxation require the scope throughout the window.

    Quota contributions alone read the duty's start: placement always, the rest by `at_start` (`rule_holds`).
    """
    if not scope and a is not None and b is not None:
        return a < b
    line_cache = data.get('_line_index_cache')
    if line_cache is not None and a is not None and b is not None:
        univ = line_cache.get('universal_scopes')
        if univ is None:
            univ = line_cache['universal_scopes'] = {}
        uentry = univ.get(id(scope))
        if uentry is None or uentry[0] is not scope:
            u = is_universal_scope(scope)
            if len(univ) < MAX_CONDITION_MEMO:
                univ[id(scope)] = (scope, u)
        else:
            u = uentry[1]
        if u:
            return a < b
    if (person_id is None and shift is not None and rotation_at is None and type(data) is EvaluationSnapshot
            and a is not None and b is not None and a < b):
        answer = _session_answer(data, scope, shift, a, b)
        if answer is not None:
            return answer
    cache = bound_fact_cache(data.get('_scope_matches_cache'), data)
    if (cache is not None and rotation_at is not None and person_id is not None
            and a is not None and b is not None and a < b and rotation_at == a):
        _, _, _, _, dated_scope, _, pure_person = _scope_meta(scope, True, line_cache)
        if pure_person and safety_scope_inputs(data, scope) is data:
            if not dated_scope:
                pkey = ('pure_static', id(scope), person_id)
                hit = cache.get(pkey)
                if hit is not None and hit[0] is scope:
                    return hit[1]
                result = all(matched for _, _, matched in scope_segments(data, scope, person_id, shift, a, b, rotation_at=rotation_at, at_start=at_start))
                if len(cache) < _SCOPE_CACHE_LIMIT:
                    cache[pkey] = scope, result
                return result
            dkey = ('points', person_id)
            points = cache.get(dkey)
            if points is None:
                points = _change_points(data, person_id)
                if len(cache) < _SCOPE_CACHE_LIMIT:
                    cache[dkey] = points
            idx_a = bisect_right(points, a)
            if idx_a == bisect_left(points, b):
                pkey = ('pure_interval', id(scope), person_id, idx_a)
                hit = cache.get(pkey)
                if hit is not None and hit[0] is scope:
                    return hit[1]
                result = all(matched for _, _, matched in scope_segments(data, scope, person_id, shift, a, b, rotation_at=rotation_at, at_start=at_start))
                if len(cache) < _SCOPE_CACHE_LIMIT:
                    cache[pkey] = scope, result
                return result
    ancestors = (tuple(_val().ancestor_ids(data, shift['location_id']))
                 if shift is not None and shift.get('location_id') and data.get('locations') else ())
    key = id(scope), person_id, id(shift), ancestors, a, b, rotation_at, at_start
    if cache is not None and key in cache:
        return cache[key][2]
    result = all(matched for _, _, matched in scope_segments(data, scope, person_id, shift, a, b, rotation_at=rotation_at, at_start=at_start))
    if cache is not None and len(cache) < _SCOPE_CACHE_LIMIT:
        # Keep identity-keyed inputs alive; this cache belongs to one immutable evaluation only.
        cache[key] = scope, shift, result
    return result


def scope_segments(data, scope, person_id, shift, a, b, *, rotation_at=None, at_start=NOTHING, extra_points=()):
    """Yield (start, end, matched) using the one complete scope evaluator on each dated segment.

    Reach readers may add transitive rule boundaries without preparing the same scope again per segment.
    """
    v = _val()
    categories_for, category_scope_ids, every_day_all_day, person_scope_ids = (
        v.categories_for, v.category_scope_ids, v.every_day_all_day, v.person_scope_ids)
    scope_intervals, scope_intervals_exist, session_matches = (
        v.scope_intervals, v.scope_intervals_exist, v.session_matches)
    data = safety_scope_inputs(data, scope)
    _, tree, clocks, clock_filtered, dated_scope, raw_conditions, _ = _scope_meta(
        scope, rotation_at is not None, data.get('_line_index_cache'))
    if a is not None and b is not None and a >= b:
        yield a, b, False
        return
    if rotation_at is not None and shift is not None:
        # Quota clock filters select the assignment once; dated qualification is checked on every segment below.
        if clock_filtered and not scope_intervals(data, clocks, person_id, a, b):
            yield a, b, False
            return

    def matches(lo, hi):
        if rotation_at is not None:
            # One full tree for quota credit, including flat fields and placement-aware precedence/buckets.
            return not tree['conditions'] or evaluate(tree, rule_holds(data, person_id, shift, lo, hi, rotation_at=rotation_at, at_start=at_start))
        if (person_scope_ids(scope) and person_id not in person_scope_ids(scope)
                or category_scope_ids(scope) and not set(category_scope_ids(scope)) & categories_for(data, person_id, lo, hi)
                or not conditions_match(data, tree, person_id, shift, lo, hi)):
            return False
        if shift is None or shift.get('_date_projection'):
            return all(scope_intervals_exist(data, {k: scope[k]}, person_id, lo, hi)
                       for k in ('programme_id', 'rotation_type_id') if scope.get(k))
        return session_matches(data, scope, shift) and (
            lo < hi if every_day_all_day(scope) else bool(scope_intervals(data, scope, person_id, lo, hi)))

    dated = person_id is not None and dated_scope
    if not dated and not extra_points:
        yield a, b, matches(a, b)
        return
    # Source descriptors cache by identity; use the stored tree, not the temporary scope_tree wrapper.
    points = _condition_points(data, raw_conditions, person_id, a, b) if dated else [a]
    if extra_points:
        points = sorted(set(points) | {point for point in extra_points if a < point < b})
    if len(points) == 1:  # No strictly internal boundary: the complete scope is constant over this window.
        yield a, b, matches(a, b)
        return
    yield from ((lo, hi, matches(lo, hi)) for lo, hi in zip(points, points[1:] + [b]))


def change_points(data, person_id, a, b):
    """Local midnights inside [a, b) where what this person holds can change.

    `data['_person_dates_cache']` (opt-in): complete boundaries once per person in an immutable check/run,
    including staffing checks carrying each person's complete dated records. Interval results are fresh lists."""
    cache = data.get('_person_dates_cache')
    if cache is not None:
        key = ('points', person_id)
        if key not in cache:
            cache[key] = _change_points(data, person_id)
        points = cache[key]
    else:
        points = _change_points(data, person_id)
    return [a, *points[bisect_right(points, a):bisect_left(points, b)]]


def _change_points(data, person_id):
    person_rows = _val().person_rows
    zone = data['organisation']['timezone']
    def dates(rows):
        return {local_midnight(str(r[f]), zone) for r in rows
                for f in ('starts_on', 'ends_on') if r.get(f)}
    rows, definitions = [], []
    for name, fields in (('memberships', (('category_id', 'categories'),)),
                         ('grants', (('capability_id', 'capabilities'),)),
                         ('programme_memberships', (('programme_id', 'programmes'),)),
                         ('rotations', (('rotation_type_id', 'rotation_types'), ('cohort_id', 'cohorts'))),
                         ('eligibilities', ())):
        mine = tuple(person_rows(data, name, person_id))
        rows.extend(mine)
        definitions.extend(data.get(kind, {}).get(r.get(field), {}) for r in mine for field, kind in fields)
        if name == 'rotations':
            definitions.extend(data.get('programmes', {}).get(data.get('cohorts', {}).get(r.get('cohort_id'), {}).get('programme_id'), {})
                               for r in mine)
    return tuple(sorted(dates(rows) | dates(definitions)))


def _condition_points(data, tree, person_id, a, b):
    points = change_points(data, person_id, a, b)
    if not tree:
        return points
    cache = data.get('_line_index_cache')
    zone = data['organisation']['timezone']
    sources = _source_points(selector_sources(data.get('policies', []), tree, cache), a, b, zone, cache)
    if person_id is not None and has_session_lines(tree, {'roles'}):
        roles = data.get('generation_role_bindings', {}).get(person_id, ())
        sources.update(_source_points(roles, a, b, zone))
    return sorted(set(points) | sources) if sources else points


def ever_matches(data, tree, person_id, a, b, *, match_line=None):
    """Whether the person-side of the tree holds at some moment in [a, b) (quota subjects, the rule preview).

    `match_line` decides each line without a duty. Session-day quota reach passes one that treats clinic-dependent
    and unresolved lines as possible, so only a person fact that fails in every segment rules the person out."""
    if tree is None:
        return True
    points = _condition_points(data, tree, person_id, a, b)
    return any(evaluate(tree, rule_holds(data, person_id, None, lo, hi), match_line=match_line)
               for lo, hi in zip(points, points[1:] + [b]))


class ScopeContextLimit(ValueError):
    """A bounded subject projection could not establish complete scope reach."""


class SubjectContextBudgetExhausted(ScopeContextLimit):
    """The shared budget for subject contexts has been used up."""


def _date_predicate_points(lines, a, b, zone):
    from types import SimpleNamespace
    context, points = SimpleNamespace(timezone=zone), set()
    for line in lines:
        operand = line.get('value')
        operands = operand if isinstance(operand, (list, tuple)) else [operand] if operand is not None else []
        literals = ([value for item in operands for value in absolute_values({'value': item}) or []]
                    if operand is not None else absolute_values(line) or [])
        # Allowed duty-relative ranges contain their own day; only absolute bounds can change this predicate.
        for value in literals:
            day = _date_value(value, context)
            days = [day] + ([day + timedelta(days=1)] if day < date.max else [])
            points.update(point for bound in days if a < (point := local_midnight(bound, zone)) < b)
    return points


def scope_has_duty_witness(data, scope, person_id, a, b, department_id, *, limit=4096, budget=None):
    """Quota subjects exist before assignments. Clinic-scoped skills need one coherent possible duty, rather than
    treating skills from every clinic as simultaneously held. Unaffected scopes retain their person-only projection.
    Retained catalogue records describe scope contexts even after retirement. Whether a new duty is currently
    eligible/available is a separate check; it must not erase an empty rota's minimum obligation.
    """
    from .validation import session_matches, session_scope
    requirements = _requirements(scope)
    # Unknown duty/dynamic fields count as met. False therefore proves that this static person selection
    # cannot match any duty, including the negative selections generated when another line replaces it.
    if requirements and not evaluate({'conditions': requirements},
                                    lambda field, values=(): {person_id} if field == 'person_ids' and person_id is not None else None):
        return False
    view = {**data, '_bucket_keys_cache': None}  # virtual duties must not retain an unbounded identity cache
    setup = session_scope(scope)
    calendar_possible = not has_session_lines(scope_tree(setup), {'date', 'date_set_ids'})
    opportunity = False
    for lo, hi, shift in _scope_duty_contexts(view, [scope], person_id, a, b, department_id, limit=limit, budget=budget):
        if shift is None:
            return scope_applies(view, scope, person_id, None, lo, hi)
        calendar_possible = calendar_possible or scope_applies(
            view, setup, None, {**shift, '_date_projection': True}, lo, hi)
        opportunity = opportunity or bool(shift.get('_date_projection')) or session_matches(view, setup, shift)
        if scope_applies(view, scope, person_id, shift, lo, hi):
            return True
    if not opportunity and calendar_possible:
        raise ScopeContextLimit('Duty setup does not resolve these clinic-scoped quotas; reconcile their clinics, types and places')
    return False


def _scope_duty_contexts(data, scopes, person_id, a, b, department_id, *, limit=4096, budget=None):
    from .validation import ancestor_ids, duty_room, person_rows, within_dates
    data = safety_scope_inputs(data, next((scope for scope in scopes if scope.get('_current_safety_scope')), {}))
    scopes = selector_scopes(data.get('policies', []), scopes, data.get('_line_index_cache'), person_id=person_id)
    named = {field: set() for field in ('capability_ids', 'service_ids', 'assignment_type_ids', 'location_ids')}
    date_selections, date_conditions, skill_presence = set(), [], False

    def visit(node):
        nonlocal skill_presence
        if 'conditions' in node:
            for child in node.get('conditions') or []:
                visit(child)
        elif node.get('field') == COUNT_BUCKET:
            for value in absolute_values(node) or []:
                visit(_bucket_descriptor(value)[0])
        elif node.get('field') == 'date_set_ids':
            date_selections.add((tuple(sorted(set(absolute_values(node) or []))), tuple(sorted(set(node.get('entry_names') or [])))))
        elif node.get('field') == 'date':
            date_conditions.append(node)
        elif node.get('field') in named:
            named[node['field']].update(absolute_values(node) or [])
            skill_presence |= node['field'] == 'capability_ids' and node.get('op') in {'empty', 'not_empty'}
    for item in scopes:
        visit({'conditions': _requirements(item)})
    zone = data['organisation']['timezone']
    relevant = [g for g in person_rows(data, 'grants', person_id) if not g.get('revoked')
                and (skill_presence or g['capability_id'] in named['capability_ids']) and within_dates(g, a, b, zone)]
    clinic_context = any(g.get('service_id') or g['department_id'] != department_id for g in relevant)
    if not clinic_context and not date_conditions and not date_selections:
        yield a, b, None
        return
    points = {point for item in scopes for point in _condition_points(data, item.get('conditions'), person_id, a, b)}
    points |= _date_predicate_points(date_conditions, a, b, zone)
    if date_selections:
        from .date_sets import resolve_date_sets
        tz = zone_info(zone)
        last = (b - timedelta(microseconds=1)).astimezone(tz).date()
        first = a.astimezone(tz).date()
        for set_ids, names in sorted(date_selections):
            for occurrence in resolve_date_sets(data, first, last, set_ids or None, names):
                days = [date.fromisoformat(occurrence['first_day'])]
                end = date.fromisoformat(occurrence['last_day'])
                if end < last:
                    days.append(end + timedelta(days=1))
                points.update(point for day in days if a < (point := local_midnight(day, zone)) < b)
    points = sorted(points)
    if not clinic_context:
        for n, (lo, hi) in enumerate(zip(points, points[1:] + [b])):
            spent = budget is not None and budget[0] <= 0
            if n >= limit or spent:
                error = SubjectContextBudgetExhausted if spent else ScopeContextLimit
                raise error('These date-scoped quota conditions need a narrower scope or separate reconciliation')
            if budget is not None:
                budget[0] -= 1
            yield lo, hi, {'_date_projection': True, '_quota_subject_context': True, 'start': lo, 'end': hi,
                           'assignment_type_id': None, 'service_ids': (), 'location_id': None}
        return
    grants = [g for g in relevant if g['department_id'] == department_id]
    from packages.contracts.schemas import ShiftInput
    max_services = next(bound.max_length for bound in ShiftInput.model_fields['service_ids'].metadata
                        if getattr(bound, 'max_length', None) is not None)

    # Equal unnamed clinics have identical scope membership and dated skill grants. Selecting more than one from
    # such a class changes neither membership nor the shared-duty skill intersection, so one representative suffices.
    services = {}
    for sid, service in sorted(data.get('services', {}).items()):
        if service.get('department_id') != department_id:
            continue
        key = (sid if sid in named['service_ids'] else None,
               tuple(sorted({(g['capability_id'], str(g.get('starts_on') or ''), str(g.get('ends_on') or ''))
                             for g in grants if g.get('service_id') == sid})))
        services.setdefault(key, sid)
    types = {}
    for tid, typ in sorted(data.get('types', {}).items()):
        if typ.get('department_id') != department_id:
            continue
        definition = typ.get('definition') or {}
        key = (tid if tid in named['assignment_type_ids'] else None, definition.get('purpose', 'staffed'),
               bool(definition.get('allow_shared_services')), tuple(sorted(definition.get('allowed_location_type_ids') or [])))
        types.setdefault(key, tid)
    allowed = sorted({key[3] for key in types})
    locations = {}
    for lid, location in sorted(data.get('locations', {}).items()):
        if location.get('department_id') != department_id:
            continue
        key = (tuple(sorted(named['location_ids'] & set(ancestor_ids(data, lid)))),
               tuple(not kinds or duty_room(data, lid)[0] in kinds for kinds in allowed))
        locations.setdefault(key, lid)
    if not types or not locations:
        raise ScopeContextLimit('Duty types and locations are required to resolve clinic-scoped quota subjects')
    examined = 0
    for lo, hi in zip(points, points[1:] + [b]):
        available_services = list(services.values())
        for key, tid in types.items():
            _, purpose, shared, permitted = key
            for lid in locations.values():
                if permitted and duty_room(data, lid)[0] not in permitted:
                    continue
                for size in range(0 if purpose != 'staffed' else 1, min(max_services if shared else 1, len(available_services)) + 1):
                    for clinics in combinations(available_services, size):
                        examined += 1
                        spent = budget is not None and budget[0] <= 0
                        if examined > limit or spent:
                            error = SubjectContextBudgetExhausted if spent else ScopeContextLimit
                            raise error('These clinic-scoped quota conditions need a narrower scope or separate reconciliation')
                        if budget is not None:
                            budget[0] -= 1
                        # A future quota duty has no frozen usual providers yet.
                        shift = {'id': 'quota-subject-context', '_quota_subject_context': True, 'assignment_type_id': tid,
                                 'location_id': lid, 'service_ids': clinics, 'start': lo, 'end': hi}
                        yield lo, hi, shift
    if not examined:
        raise ScopeContextLimit('No supported duty context is available to resolve clinic-scoped quota subjects')


def and_scope_conditions(scope, lines):
    """Copy a scope and require all of the additional predicates."""
    if not lines:
        return dict(scope)
    return {**scope, 'conditions': {'match': 'all',
            'conditions': ([scope['conditions']] if scope.get('conditions') else []) + lines}}


def covers_throughout(spans, first, last):
    """Whether these [start, end) dates, alone or one after the other, cover every day of [first, last)."""
    for start, end in sorted(spans):
        if start > first:
            return False
        first = max(first, end)
    return first >= last


def _narrowed(policy, lines, **dates):
    """A copy of a rule (same id, so findings name it) that also needs `lines`, with its dates cut to `dates`."""
    definition = policy['definition']
    scope = and_scope_conditions(definition['scope'], lines)
    item = {**policy, 'definition': {**definition, 'scope': scope, 'rule': dict(definition['rule']), 'per_person': [], 'overrides': []}}
    if '_authored_scope' in policy:
        item['_authored_scope'] = and_scope_conditions(policy['_authored_scope'], lines)
    if dates.get('starts_on') and (not item.get('starts_on') or dates['starts_on'] > item['starts_on']):
        item['starts_on'] = dates['starts_on']
    if dates.get('ends_on') and (not item.get('ends_on') or dates['ends_on'] < item['ends_on']):
        item['ends_on'] = dates['ends_on']
    return item


def tagged_rule_inputs(data):
    """Expand tags on private copies of the person rows that with_tags updates."""
    context = dict(data)
    if data.get('tags') and 'people' in data:
        context['people'] = {pid: dict(row) for pid, row in data['people'].items()}
    live = data.get('_current_safety_scope_inputs') or {}
    if live.get('tags') and '_safety_person_tags' in live:
        context['_current_safety_scope_inputs'] = {**live, '_safety_person_tags': {
            pid: dict(row) for pid, row in live['_safety_person_tags'].items()}}
    return with_tags(context)


def resolved_rule_context(data):
    """The complete runtime rule context, including catalogue lines, facts and mandatory caps."""
    context = tagged_rule_inputs(data)
    context.setdefault('_overtime_originals', {p['id']: p for p in context.get('policies') or []})
    context['policies'] = active_rules(context.get('policies', []), context=context)
    return context


def effective_severity(kind, severity, *, advisory_slot=False):
    """Hard safety obligations bind regardless of the stored severity or strength."""
    return 'mandatory' if kind in ALWAYS_MANDATORY_KINDS and not advisory_slot else severity


def trainee_place_placement(policy, allocation_order):
    severity = effective_severity('allocation_preference', policy['definition']['severity'])
    return 'tier' if allocation_order == 'tiered' or severity == 'mandatory' else 'weighted'


def obligation_slot(policy):
    """A number on a catalogue line or one side of a legacy quota."""
    line = policy.get('template_line') or {}
    rule = policy['definition']['rule']
    return f"{line.get('id', line.get('line', ''))}:{rule['kind']}:{line.get('slot', rule.get('comparison', ''))}"


def active_rules(policies, overrides=True, context=None, *, read_quality=None):
    """Active rules as every check reads them (the validator, the solver, quotas, the "Why?" panel).

    A rule with lines becomes one copy per line (that person or programme, its clinics, duty types, days, hours and
    dates, its number) plus the rule's own number for everyone else it matches — unless the rule is for its lines only;
    a nonsafety rule another active rule overrides stops applying to that rule's people while it is in force.
    Safety rules keep every matching default and person-line obligation, and cannot be overridden. Every copy keeps
    the rule's id. Idempotent: the copies carry no lines or overrides of their own."""
    from packages.contracts.schemas import line_field, line_rule, safety_rule
    from .rule_lines import bound_policies, expand, read_quality_for, source_edits
    if isinstance(policies, dict):
        context, policies = policies, policies.get('policies') or []
    read_quality = read_quality if read_quality is not None else read_quality_for(context)
    policies = bound_policies(policies, context, read_quality=read_quality)
    live = [p for p in policies if _active_policy(p)]
    replaced_by = {}
    if overrides:
        targets = {target for p in live for target in p['definition'].get('overrides') or []}
        protected = {p['id'] for p in live if p['id'] in targets and safety_rule(p['definition'])}
        for p in live:
            for target in p['definition'].get('overrides') or []:
                if target in protected:
                    continue  # Historical override records never waive a protected safety obligation.
                # once per bound a range is checked as (as when ranges were split before their lines)
                replaced_by.setdefault(target, []).extend([p['id']] * (2 if _is_range(p['definition']['rule']) else 1))
    out = []
    versioned = multiple_versions(live)
    split = any(p.get('_todays_lists') for p in live)
    for p in _on_both_lists(live, versioned) if split else live:
        if context and (check := context.get('_check_budget')):
            check()
        # A catalogue rule's lines are its copies (packages/domain/rule_lines.py); nothing overrides it.
        if p['definition']['rule']['kind'] == 'catalogue':
            out.extend(expand(p if '_catalogue_source_id' in p else catalogue_source_policy(p, versioned)))
            continue
        for copy in source_edits(_copies(p, replaced_by, line_field, line_rule)):
            definition = copy['definition']
            stored = definition.get('severity', 'mandatory')
            severity = effective_severity(definition['rule']['kind'], stored,
                                          advisory_slot=copy.get('_advisory_catalogue_slot', False))
            if severity != stored:
                copy = {**copy, 'definition': {**definition, 'severity': severity, 'strength': 'medium'}}
            out.append(copy)
    if not split and not any(p.get('_current_safety_scope') or p.get('_skip_safety_scope') or p.get('_draft_exclusions')
                             for p in live):
        return out
    resolved = []
    for policy in out:
        definition = policy['definition']
        # Resolve the complete live rule before selecting its additional obligations.
        # Advisory lines can still supply exclusions and inherited strengths.
        if excluded := policy.get('_draft_exclusions'):
            if (excluded.get('advisory') if definition['severity'] == 'advisory'
                    else obligation_slot(policy) in excluded.get('slots', ())):
                continue
            policy = {k: v for k, v in policy.items() if k != '_draft_exclusions'}
        safety = safety_rule(definition) and not policy.get('_advisory_catalogue_slot')
        ordinary = not safety and definition['severity'] == 'mandatory'
        # True marks the safety limits of a rule, 'mandatory' its other mandatory limits (`_on_both_lists`).
        skipped, current = policy.get('_skip_safety_scope'), policy.get('_current_safety_scope')
        if (safety and skipped in (True, 'all') or ordinary and skipped in ('mandatory', 'all')
                or current == 'mandatory' and not ordinary):
            continue
        if safety and current or ordinary and current == 'mandatory':
            rule = definition['rule']
            policy = {**policy, 'definition': {**definition,
                'scope': {**definition['scope'], '_current_safety_scope': True},
                # Every read checks a goal's fields and leaves one with an unknown field out.
                'rule': rule if rule['kind'] == 'balance_goal' else {**rule, '_current_safety_scope': True}}}
        resolved.append(policy)
    return resolved


def _on_both_lists(policies, versioned):
    """A rule that names an entry changed since the draft was made, read twice under its one id: its ordinary mandatory
    limits on today's lists, everything else on the draft's. Its lines keep apart what each reading finds."""
    for p in policies:
        if not (today := p.get('_todays_lists')):
            yield p
            continue
        p = {key: value for key, value in p.items() if key != '_todays_lists'}
        yield {**p, '_skip_safety_scope': 'all' if p.get('_skip_safety_scope') else 'mandatory'}
        source = catalogue_source_policy(p, versioned).get('_catalogue_source_id', p['id'])
        yield {**{key: value for key, value in p.items() if key != '_skip_safety_scope'},
               **(today if isinstance(today, dict) else {}),
               '_current_safety_scope': 'mandatory', '_catalogue_source_id': f'{source}:today'}


def _is_range(rule):
    return rule['kind'] == 'block_quota' and rule.get('comparison') == 'range'


def _parts(copies):
    """A quota is checked by its bounds and its target, each a copy with the rule's id: a range as its minimum and its
    maximum, a target as an advisory target. All minimums first, then maximums, then targets (the order checks read).
    The copies carry no target fields, so a quota saved with an empty target reads exactly as one saved before targets."""
    if not any(c['definition']['rule']['kind'] == 'block_quota' and (_is_range(c['definition']['rule']) or 'target_amount' in c['definition']['rule']
                                                                     or 'target_strength' in c['definition']['rule']) for c in copies):
        return copies

    def part(c, role):
        d, rule = c['definition'], c['definition']['rule']
        if rule.get('workload_mode') == 'exact' and (
                rule.get('target_amount') is not None or rule.get('target_strength') is not None
                or _is_range(rule) and (rule.get('amount') is None or rule['amount'] != rule.get('maximum_amount'))):
            # Keep the malformed source intact for the quota reader. Splitting it could certify
            # two different exact amounts, or discard a conflicting target before validation.
            return c if role == 'minimum' else None
        bare = {k: v for k, v in rule.items() if k not in ('target_amount', 'target_strength')}
        if role == 'target':
            if rule.get('target_amount') is None:
                return None
            return {**c, 'definition': {**d, 'severity': 'advisory', 'strength': rule.get('target_strength') or d.get('strength') or 'medium',
                    'exception_allowed': False, 'rule': {**bare, 'comparison': 'target', 'amount': rule['target_amount'], 'maximum_amount': None}}}
        if not _is_range(rule):
            return None if role == 'maximum' else {**c, 'definition': {**d, 'rule': bare}}
        return {**c, 'definition': {**d, 'rule': {**bare, 'comparison': role, 'amount': rule['amount'] if role == 'minimum' else rule['maximum_amount'], 'maximum_amount': None}}}
    return [x for role in ('minimum', 'maximum', 'target') for c in copies if (x := part(c, role)) is not None]


def _listed_throughout(days, rows):
    """The people whose own quota lines cover all of these `days` (first, last), alone or one after the other."""
    (first, last), spans = days, {}
    for row in rows:
        if row.get('person_id'):
            spans.setdefault(row['person_id'], []).append((str(row.get('starts_on') or first), str(row.get('ends_on') or last)))
    return sorted(person for person, days in spans.items() if covers_throughout(days, first, last))


def _copies(p, replaced_by, line_field, line_rule):
    """A rule as the copies its lines and overrides make (each keeps the rule's id)."""
    from packages.contracts.schemas import safety_rule
    from .rule_lines import _held_days
    out = []
    d = p['definition']
    rows = d.get('per_person') or []
    shadows = p.get('_legacy_shadow_rows') or []
    template_people = p.get('_quota_template_people')  # copies kept by builds before 94, which name no dates
    quota_indices = p.get('_quota_line_indices') if p.get('_v2_source_lines') is None else None
    if not rows and not shadows and not template_people and not d.get('overrides') and p['id'] not in replaced_by:
        return [p]
    if shadows or template_people is not None or quota_indices is not None:
        p = {key: value for key, value in p.items()
             if key not in ('_legacy_shadow_rows', '_quota_template_people', '_quota_line_indices')}
    replaced = [{'field': OVERRIDDEN, 'op': 'none', 'values': replaced_by[p['id']]}] if p['id'] in replaced_by else []
    # A line replaces the rule's number on the line's dates, and the rule's own number still holds for them on other dates.
    # Whoever has quota lines for the whole block, as long as the rule itself is in force, follows only those.
    # A rule for its listed people only has no copy for anyone else.
    listed = (template_people if template_people is not None
              else sorted({r['person_id'] for r in [*rows, *shadows] if r.get('person_id')}))
    # An approved entry can have other dates than the stored row it came from: the entry's own dates count.
    approved = p.get('_v2_source_lines') or {}
    held = [{**r, 'starts_on': entry.get('starts_on'), 'ends_on': entry.get('ends_on')} if (entry := approved.get(n, approved.get(str(n)))) else r
            for n, r in enumerate(rows)]
    whole = (listed if template_people is not None else _listed_throughout(_held_days(p, d['rule']), [*held, *shadows])) if d['rule']['kind'] == 'block_quota' else []
    others = [] if not listed or safety_rule(d) else [
        *([{'field': 'person_ids', 'op': 'none', 'values': whole}] if whole else []),
        *([{'field': OWN_LINE, 'op': 'none', 'values': [p['id']]}] if len(whole) < len(listed) else [])]
    if not d.get('listed_only'):
        default = _narrowed(p, replaced + others)
        if shadows:
            selectors = [_narrowed(p, [], starts_on=r.get('starts_on'), ends_on=r.get('ends_on')) for r in shadows]
            default['_legacy_own_lines'] = [
                {**{key: item[key] for key in ('id', 'starts_on', 'ends_on', 'active') if key in item},
                 'template_line': {'person_id': row['person_id']}, 'definition': {'scope': {'person_id': row['person_id']}}}
                for item, row in zip(selectors, shadows, strict=True)]
        if p.get('_v2_base_variants'):
            default['_v2_base_exclusions'] = replaced + others
        out.append(default)
    field = line_field(d)
    for n, r in enumerate(rows):
        # A line is a narrower copy of the rule: who (a person, or a programme's members, as the scope names them),
        # and optionally its own clinics, duty types, days and hours.
        who = [{'field': 'person_ids', 'op': 'any', 'values': [r['person_id']]}] if r.get('person_id') else []
        types = [{'field': 'assignment_type_ids', 'op': 'any', 'values': r['assignment_type_ids']}] if r.get('assignment_type_ids') else []
        item = _narrowed(p, replaced + who + types, starts_on=r.get('starts_on'), ends_on=r.get('ends_on'))
        changes = {}
        if r.get('programme_id'):
            changes['programme_id'] = r['programme_id']
        if r.get('category_ids'):
            changes.update(category_id=None, category_ids=r['category_ids'])
        if r.get('service_ids'):
            changes.update(service_id=None, service_ids=r['service_ids'])
        if r.get('weekdays') is not None:
            changes['weekdays'] = r['weekdays']
        if r.get('start_time') is not None:
            changes.update(start_time=r['start_time'], end_time=r['end_time'])
        item['definition']['scope'].update(changes)
        if '_authored_scope' in item:
            item['_authored_scope'].update(changes)
        # Its number, its own settings (a trigger, supervisors, trainee ranks) and a quota line's block.
        item['definition']['rule'] = line_rule(d['rule'], r, field)
        item['template_line'] = {**(p.get('_v2_row_templates') or rows)[n], 'line': quota_indices[n] if quota_indices else n}
        out.append(item)
    return out


def flat_scope_values(scope, many, single):
    return scope.get(many) or ([scope[single]] if scope.get(single) else [])


def _requirements(scope):
    """A scope as lines that must all hold: the older flat fields as lines, then its own conditions."""
    def one(many, single):
        return flat_scope_values(scope, many, single)
    lines = [{'field': f, 'op': 'any', 'values': v} for f, v in (
        ('person_ids', one('person_ids', 'person_id')), ('category_ids', one('category_ids', 'category_id')),
        ('service_ids', one('service_ids', 'service_id')),
        *((field, one('', single)) for field, single in FLAT_ONE.items()),
        ('tags', scope.get('tags') or []),
        ('capability_ids', scope.get('capability_ids') or [])) if v]
    tree = scope.get('conditions')
    if tree:
        lines += tree['conditions'] if tree.get('count') != 'each' and (tree.get('match', 'all') == 'all' or len(tree['conditions']) == 1) else [tree]
    return lines


def _covers(q, r):
    """Line (or group) q guarantees line r."""
    if q == r:
        return True
    def op(line):
        return {'is': 'any', 'is_not': 'none'}.get(line.get('op'), line.get('op', 'any'))
    if 'conditions' in q or 'conditions' in r or q['field'] != r['field'] or op(q) != op(r):
        return False
    if set(q.get('entry_names') or ()) != set(r.get('entry_names') or ()):
        return False
    q_values, r_values = absolute_values(q), absolute_values(r)
    if q_values is None or r_values is None or op(q) not in {'any', 'all', 'none'}:
        return False  # Scalar/range and unresolved relative implications need an explicit proof.
    norm = (lambda v: {x.lower() for x in v}) if q['field'] == 'tags' else set
    return norm(q_values) <= norm(r_values) if op(q) == 'any' else norm(q_values) >= norm(r_values)


def implies(scope, other):
    """Whether everyone and every duty `scope` matches is also matched by `other`. A sure, conservative check:
    each requirement of `other` is guaranteed by one of `scope`, and its days and hours lie inside `other`'s."""
    days = set(scope.get('weekdays', range(7))) <= set(other.get('weekdays', range(7)))
    s0, s1 = scope.get('start_time', '00:00'), scope.get('end_time', '24:00')
    o0, o1 = other.get('start_time', '00:00'), other.get('end_time', '24:00')
    hours = (o0, o1) == ('00:00', '24:00') or (s0, s1) == (o0, o1) or (s0 < s1 and o0 < o1 and o0 <= s0 and s1 <= o1)
    mine = _requirements(scope)
    return days and hours and all(any(_covers(q, r) for q in mine) for r in _requirements(other))
