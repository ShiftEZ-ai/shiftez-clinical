"""Plain-language rule explanations shared by the API and private reports.

The resolver is deliberately a thin presentation layer over ``active_rules``.  It never
decides whether a line wins: the copies returned by the same resolver used by the
checker are filtered for the requested person/rank and rendered here.
"""
import logging
import re
from collections import defaultdict
from datetime import date, timedelta
from pydantic import ValidationError
from packages.contracts.schemas import CONDITION_FIELDS, CONDITION_OPERATORS, safety_rule
from packages.contracts.rule_catalogue import (PRIMITIVE_CONDITION_FIELDS, QUESTION_GROUPS, line_comparison,
                                                question_group_entry, question_group_for_effective_kind)

from .conditions import (INHERITED_LEVEL, OUTRANKED, OVERRIDDEN, OWN_LINE, TAG_FIELDS, _requirements, absolute_values,
                         active_rules, has_session_lines, safety_scope_inputs, scope_applies, scope_tree,
                         scope_has_duty_witness)
from .input_manifest import digest
from .rule_map import rule_number
from .time import local_midnight
from .validation import exception_for, index_person_rows, person_active_end, within_dates

logger = logging.getLogger(__name__)


class RuleExplanationInputError(ValueError):
    """A stored rule cannot be rendered because its explanation input is malformed."""

WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
WHO_FIELDS = {'person_ids', 'person_id', 'category_ids', 'category_id', 'programme_ids', 'programme_id',
              'rotation_type_ids', 'rotation_type_id', 'cohort_ids', 'cohort_id', 'tags', 'capability_ids'}
WHERE_FIELDS = {'service_ids', 'service_id', 'location_ids', 'location_id', 'assignment_type_ids', 'assignment_type_id'}
_KIND_LABELS = {
    'max_duties': ('duties', 'maximum'), 'max_hours': ('hours', 'maximum'),
    'max_consecutive_days': ('days in a row', 'maximum'),
    'max_consecutive_weekends': ('weekends in a row', 'maximum'),
    'min_rest': ('hours of rest between duties', 'minimum'),
    'travel_buffer': ('minutes between duties', 'minimum'),
    'minimum_cover': ('people', 'minimum'), 'maximum_participants': ('people', 'maximum'),
    'supervision_limit': ('trainees', 'maximum'), 'team_lead_requirement': ('team leads', 'minimum'),
    'run_length': ('working days in a row', 'maximum'), 'days_off_run': ('days off together', 'minimum'),
}
_OVERTIME_LABELS = {'only': 'overtime', 'exclude': 'non-overtime'}
_UNAVAILABLE_SELECTION = 'an unavailable selection'
_COLLECTIONS = {
    'person_ids': 'people', 'person_id': 'people', 'category_ids': 'categories', 'category_id': 'categories',
    'programme_ids': 'programmes', 'programme_id': 'programmes', 'rotation_type_ids': 'rotation_types',
    'rotation_type_id': 'rotation_types', 'cohort_ids': 'cohorts', 'cohort_id': 'cohorts',
    'service_ids': 'services', 'service_id': 'services', 'location_ids': 'locations', 'location_id': 'locations',
    'eligible_service_ids': 'services', 'date_set_ids': 'date_sets', 'assignment_type_ids': 'types',
    'assignment_type_id': 'types', 'capability_ids': 'capabilities',
}


def _tree_values(tree, fields, *, positive_only=False):
    values = defaultdict(list)

    def visit(node):
        if not node:
            return
        if 'conditions' in node:
            for child in node.get('conditions') or ():
                visit(child)
            return
        field = node.get('field')
        if field not in fields or positive_only and node.get('op', 'any') in {'none', 'is_not'}:
            return
        for value in absolute_values(node) or ():
            values[field].append(value)

    visit(tree)
    return values


def _scope_values(scope, fields, *, include_conditions=True, positive_only=False):
    values = defaultdict(list)
    aliases = {
        'person_id': 'person_ids', 'category_id': 'category_ids', 'programme_id': 'programme_ids',
        'rotation_type_id': 'rotation_type_ids', 'cohort_id': 'cohort_ids', 'service_id': 'service_ids',
        'location_id': 'location_ids', 'assignment_type_id': 'assignment_type_ids',
    }
    for field in fields:
        key = aliases.get(field, field)
        raw = scope.get(key)
        if raw is None:
            raw = scope.get(field)
        if raw is not None:
            values[key].extend(raw if isinstance(raw, (list, tuple, set)) else [raw])
    if include_conditions:
        for key, found in _tree_values(scope.get('conditions'), fields, positive_only=positive_only).items():
            values[key].extend(found)
    return {key: list(dict.fromkeys(found)) for key, found in values.items()}


def _label(data, collection, ident):
    row = data.get(collection, {}).get(ident)
    if row is None and collection == 'people' and data.get('_review_rule_labels'):
        return 'Unavailable person'
    row = row or {}
    fallback = _UNAVAILABLE_SELECTION if data.get('_rule_sentence_labels') else str(ident)
    return row.get('name') or row.get('display_name') or row.get('short_code') or fallback


def _tag_names(tags, people, *, excluded=()):
    def index(names):
        result = {}
        for name in names:
            key = name.lower()
            result[key] = min(name, result.get(key, name))
        return result

    legacy = index(name for person in people.values() for name in person.get('tags') or ())
    for key in excluded:
        legacy.pop(key, None)
    legacy.update(index(tag['name'] for tag in tags.values() if tag.get('name')))
    return legacy


def _sentence_labels(data, department, people):
    def scoped(rows):
        return {ident: row for ident, row in rows.items() if department is None or row.get('department_id') == department}

    tags = data.get('tags') or {}
    owners = data.get('_tag_label_owners') or {}
    visible = {ident: tag for ident, tag in tags.items()
               if department is None or tag.get('department_id', owners.get(ident)) == department}
    tag_people = data.get('_safety_person_tags', people)
    legacy = {pid: tag_people[pid] for pid in people if pid in tag_people}
    excluded = {tag['name'].lower() for ident, tag in tags.items() if ident not in visible and tag.get('name')}
    return {**{key: scoped(data.get(key) or {}) for key in set(_COLLECTIONS.values()) - {'people'}},
            'people': people, 'tags': visible, '_tag_names': _tag_names(visible, legacy, excluded=excluded),
            '_rule_sentence_labels': True, 'service_areas': data.get('service_areas'),
            'service_groups': data.get('service_groups'), 'areas': data.get('areas')}


def _join(values):
    values = list(dict.fromkeys(str(value) for value in values if value))
    if not values:
        return ''
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f'{values[0]} and {values[1]}'
    return ', '.join(values[:-1]) + f', and {values[-1]}'


def _rank_text(row):
    """Use the short rank name in prose while retaining the catalogue's id in the contract."""
    name = row.get('name') or row.get('short_code') or ''
    if ' · ' in name:
        family, code = name.rsplit(' · ', 1)
        return f'{family} {code}'
    return name


def _review_rank_names(data, ids):
    # Complete comparisons must show every counted rank, including unavailable references.
    categories = (data or {}).get('categories', {})
    labels = [row.get('name') or row.get('short_code') for ident in ids if (row := categories.get(ident))]
    names = [name for name in labels if name]
    missing = len(ids) - len(names)
    if missing:
        names.append('Unavailable rank' if missing == 1 else f'{missing} unavailable ranks')
    return ', '.join(names)


def _rank_group(labels):
    """Collapse adjacent resident ranks for report/UI prose without changing scope semantics."""
    labels = list(dict.fromkeys(labels))
    residents = []
    for label in labels:
        if label.casefold().startswith('resident '):
            code = label.rsplit(' ', 1)[-1]
            if code.startswith('R') and code[1:].isdigit():
                residents.append((int(code[1:]), code))
    if len(residents) == len(labels) and len(residents) > 1:
        residents.sort()
        if [code for _, code in residents] == [f'R{i}' for i in range(residents[0][0], residents[-1][0] + 1)]:
            return f'Residents ({residents[0][1]}–{residents[-1][1]})'
    if len(labels) > 1 and any(label.casefold().startswith('fellow') for label in labels) \
            and any('consultant' in label.casefold() for label in labels):
        return 'Fellow and above'
    return _join(labels)


def _value_labels(data, field, values):
    tags = (data.get('tags') or {}) if field in TAG_FIELDS or field == 'tags' else {}
    if field == 'tags' and values:
        names = data.get('_tag_names')
        if names is None:
            names = _tag_names(tags, data.get('people') or {})
        return list(dict.fromkeys(tags.get(value, {}).get('name') or names.get(str(value).lower())
                                  or 'a removed tag' for value in values))
    collection = _COLLECTIONS.get(field)
    if not collection:
        return [str(value) for value in values]
    if field in {'category_ids', 'category_id'}:
        return [_rank_text(data.get('categories', {}).get(value, {})) for value in values]
    return [tags[value]['name'] if value in tags else _label(data, collection, value) for value in values]


def _compact_labels(data, field, values):
    labels = _value_labels(data, field, values)
    if len(labels) <= 8:
        return _join(labels)
    # A tenant may expose named clinic areas.  Use them when present; otherwise keep the
    # count and the noun so the sentence stays readable without inventing a grouping.
    groups = data.get('service_areas') or data.get('service_groups') or data.get('areas') or {}
    selected = set(values)
    if isinstance(groups, dict):
        for ident, group in groups.items():
            members = set(group.get('service_ids') or group.get('clinic_ids') or group.get('members') or ()) if isinstance(group, dict) else set()
            if members and members == selected:
                return f"all {group.get('name') or _label(data, 'areas', ident)} ({len(labels)})"
    noun = 'clinics' if field in {'service_ids', 'service_id'} else 'duty types' if 'assignment' in field else 'places'
    return f'all selected {noun} ({len(labels)})'


def _who_text(data, scope, selected, allowed_categories=()):
    values = _scope_values(scope, WHO_FIELDS, positive_only=True)
    people = [_label(data, 'people', value) for value in values.get('person_ids', ())
              if value in data.get('people', {}) and (not selected or value in selected)]
    ranks = [_rank_text(data.get('categories', {}).get(value, {})) for value in values.get('category_ids', ())
             if value in data.get('categories', {}) and (not allowed_categories or value in allowed_categories)]
    programmes = [f'{_label(data, "programmes", value)} programme'
                  for value in values.get('programme_ids', ()) if value in data.get('programmes', {})]
    rotations = [f'{_label(data, "rotation_types", value)} rotation'
                 for value in values.get('rotation_type_ids', ()) if value in data.get('rotation_types', {})]
    tags = _value_labels(data, 'tags', values.get('tags', ()))
    for field in sorted(values.keys() & TAG_FIELDS.keys()):
        collection = data.get(_COLLECTIONS[field], {})
        tags.extend(_value_labels(data, field, [value for value in values[field] if value not in collection]))
    rank = _rank_group(ranks) if ranks else ''
    memberships = [*programmes, *rotations]
    if rank and memberships and not people and not tags:
        return f'{rank} on {_join(memberships)}'
    parts = [part for part in [*people, rank, *memberships, *tags] if part]
    if parts:
        return _join(parts)
    if allowed_categories:
        requested = [_rank_text(data.get('categories', {}).get(value, {}))
                     for value in allowed_categories if value in data.get('categories', {})]
        if requested:
            return _rank_group(requested)
    if len(selected) == 1:
        return _label(data, 'people', next(iter(selected)))
    return 'Everyone'


def _restriction_allowed(data, scope, kind):
    """For a Keep-off restriction, invert an OR of exclusions into its allowed duty pattern."""
    if kind not in {'restriction', 'workload_limit'}:
        return ''
    tree = scope.get('conditions') or {}

    def leaves(node):
        if not node:
            return []
        if 'conditions' not in node:
            return [node]
        found = []
        for child in node.get('conditions') or ():
            found.extend(leaves(child))
        return found

    # Catalogue lines often have a top-level ``all`` containing the authored who
    # tree, where tree and resolver-added precedence predicates.  Find the authored
    # OR of exclusions anywhere in that tree, while requiring every leaf to be a
    # session selector so an unrelated OR can never be inverted into permission.
    candidates = []

    def visit(node):
        if not node or 'conditions' not in node:
            return
        if node.get('match', 'all') == 'any':
            candidate = leaves(node)
            if candidate and all(leaf.get('field') in WHERE_FIELDS for leaf in candidate):
                candidates.append(candidate)
        for child in node.get('conditions') or ():
            visit(child)

    visit(tree)
    for leaves_for_candidate in candidates:
        allowed = []
        for field in ('service_ids', 'location_ids', 'assignment_type_ids'):
            values = []
            for leaf in leaves_for_candidate:
                if leaf.get('field') == field and leaf.get('op') in {'none', 'is_not'}:
                    values.extend(absolute_values(leaf) or ())
            if values:
                allowed.append((field, list(dict.fromkeys(values))))
        if allowed:
            break
    else:
        return ''
    by_field = {}
    for field, values in allowed:
        by_field[field] = _compact_labels(data, field, values)
    clinic = by_field.get('service_ids') or by_field.get('location_ids')
    duty = by_field.get('assignment_type_ids')
    if clinic and duty:
        return f'{clinic} on {duty}'
    return _join(by_field.values())


def _where_text(data, scope, *, kind=None):
    allowed = _restriction_allowed(data, scope, kind)
    if allowed:
        return allowed
    values = _scope_values(scope, WHERE_FIELDS, positive_only=True)
    tags = data.get('tags') or {}
    parts = []
    for field, collection in (('service_ids', 'services'), ('location_ids', 'locations'), ('assignment_type_ids', 'types')):
        found = [value for value in values.get(field, ()) if data.get('_rule_sentence_labels')
                 or value in data.get(collection, {}) or value in tags]
        if found:
            parts.append(_compact_labels(data, field, found))
    return _join(parts) or 'All clinics and duties'


_FIELD_NOUNS = {
    'person_ids': 'people', 'category_ids': 'ranks', 'programme_ids': 'programmes',
    'rotation_type_ids': 'rotations', 'cohort_ids': 'cohorts', 'service_ids': 'clinics',
    'location_ids': 'places', 'assignment_type_ids': 'duty types', 'tags': 'tags',
    'capability_ids': 'capabilities', 'eligible_service_ids': 'eligible clinics',
    'usual_assignee_ids': 'usual assignees', 'date_set_ids': 'date sets', 'roles': 'roles',
    'date': 'duty dates', 'starts_on': 'start dates', 'ends_on': 'end dates',
    'start': 'start values', 'end': 'end values', 'name': 'names', 'display_name': 'display names',
    'short_code': 'short codes', 'note': 'notes', 'number': 'numbers', 'target': 'targets',
    'capacity': 'capacities', 'points': 'points', 'min': 'minimums', 'max': 'maximums',
    'rota_ids': 'rotas', 'workspace_id': 'rotas', 'department_ids': 'departments',
}
_CONDITION_OPERATORS = {operator for operators in CONDITION_OPERATORS.values() for operator in operators}


def _condition_leaf_text(data, node, *, complete=False):
    field = node.get('field')
    op = node.get('op', 'any')
    values = absolute_values(node)
    if values is None:
        operand = node.get('value')
        operands = operand if isinstance(operand, (list, tuple)) else (operand,)
        values = []
        for item in operands:
            if isinstance(item, dict) and item.get('token'):
                values.append(str(item['token']).replace('_', ' '))
            else:
                return None
    if field == OUTRANKED:
        if op in {'none', 'is_not'}:
            return 'unless a more-specific line applies'
        return 'when a more-specific line applies'
    if field == OVERRIDDEN:
        if op in {'none', 'is_not'}:
            return 'unless this rule is overridden'
        return 'when this rule is overridden'
    if field == OWN_LINE:
        if op in {'none', 'is_not'}:
            return 'unless this rule has its own line'
        return 'when this rule has its own line'
    if field == INHERITED_LEVEL:
        return 'with the inherited level' if op not in {'none', 'is_not'} else 'unless a more-specific level applies'
    if field not in set(CONDITION_FIELDS) | {OUTRANKED, OVERRIDDEN, OWN_LINE, INHERITED_LEVEL}:
        return None
    if field not in {OUTRANKED, OVERRIDDEN, OWN_LINE, INHERITED_LEVEL}:
        if op not in _CONDITION_OPERATORS:
            return None
    if field == 'usual_assignee_ids':
        labels = _value_labels(data, 'person_ids', values)
    elif field == 'roles':
        labels = [str(value) for value in values]
    elif field == 'date_set_ids' and node.get('entry_names'):
        labels = [str(value) for value in node['entry_names']]
    else:
        labels = _value_labels(data, field, values)
    noun = _FIELD_NOUNS.get(field, field.replace('_', ' '))
    if op == 'empty':
        return f'{noun} are empty'
    if op == 'not_empty':
        return f'{noun} are present'
    if not labels:
        return None
    if complete and op in {'any', 'is', 'all', 'none', 'is_not'}:
        wording = {'any': 'include any of', 'is': 'match any of', 'all': 'include all of',
                   'none': 'include none of', 'is_not': 'match none of'}[op]
        counting = ' (count separately)' if node.get('count') == 'each' else ''
        return f'{noun} {wording} {", ".join(labels)}{counting}'
    value_text = (_compact_labels(data, field, values)
                  if field in WHERE_FIELDS | {'eligible_service_ids'}
                  else _rank_group(labels) if field in {'category_ids', 'category_id'}
                  else _join(labels))
    if op in {'any', 'is'}:
        return f'{noun} are {value_text}'
    if op == 'all':
        return f'{noun} include all of {value_text}'
    if op in {'none', 'is_not'}:
        return f'{noun} are not {value_text}'
    if op in {'contains', 'starts_with', 'ends_with', 'not_contains'}:
        verb = 'contain' if op == 'contains' else 'do not contain' if op == 'not_contains' else op.replace('_', ' ')
        return f'{noun} {verb} {value_text}'
    if op in {'before', 'after', 'on_or_before', 'on_or_after', 'gt', 'gte', 'lt', 'lte', 'between', 'within'}:
        comparator = {'on_or_before': 'on or before', 'on_or_after': 'on or after',
                      'gte': 'at least', 'lte': 'at most', 'gt': 'greater than', 'lt': 'less than',
                      'within': 'within'}.get(op, op)
        return f'{noun} are {comparator} {value_text}'
    return None


def _condition_text(data, tree, *, restriction_allowed='', complete=False):
    """Render non-trivial scope conditions; return a marker when a new operator is unknown."""
    if not tree:
        return ''
    if restriction_allowed:
        return ''
    unsupported = False

    def visit(node, parent_match='all'):
        nonlocal unsupported
        if not node:
            return '', True
        if 'conditions' in node:
            match = node.get('match', 'all')
            pieces = []
            seen = set()
            for child in node.get('conditions') or ():
                piece, supported = visit(child, match)
                unsupported |= not supported
                if piece and piece not in seen:
                    seen.add(piece)
                    pieces.append(piece)
            if not pieces:
                return '', True
            joiner = ' and ' if match == 'all' else ' or '
            expression = joiner.join(pieces)
            if complete and len(pieces) > 1:
                expression = f'({expression})'
            if complete and node.get('count') == 'each':
                expression += ' (count separately)'
            return expression, True
        field, op = node.get('field'), node.get('op', 'any')
        if not complete and parent_match == 'all' and field in WHO_FIELDS | WHERE_FIELDS and op in {'any', 'is', 'all'}:
            return '', True
        rendered = _condition_leaf_text(data, node, complete=complete)
        return (rendered, True) if rendered else ('', False)

    expression, _ = visit(tree)
    if unsupported:
        marker = '(conditions apply — see lines)'
        return f'{expression}; {marker}' if expression else marker
    if complete:
        return expression
    # Positive all-of conditions are already represented by the who/where fields.
    leaves = []
    def collect(node):
        if 'conditions' in node:
            for child in node.get('conditions') or ():
                collect(child)
        else:
            leaves.append(node)
    collect(tree)
    if tree.get('match', 'all') == 'all' and all(c.get('op', 'any') in {'any', 'is', 'all'}
                                                  and c.get('field') in WHO_FIELDS | WHERE_FIELDS
                                                  and c.get('field') not in {OUTRANKED, OVERRIDDEN, OWN_LINE, INHERITED_LEVEL}
                                                  for c in leaves):
        return ''
    return expression


def _when_text(copy, workspace, zone, source_line=None, source_rule=None, *, rota=True):
    def day_text(day):
        return f'{day.day} {day.strftime("%B %Y")}'

    if rota:
        first = date.fromisoformat(str(workspace['starts_on']))
        last = date.fromisoformat(str(workspace['ends_on'])) - timedelta(days=1)
        if copy.get('starts_on'):
            first = max(first, date.fromisoformat(str(copy['starts_on'])))
        if copy.get('ends_on'):
            last = min(last, date.fromisoformat(str(copy['ends_on'])) - timedelta(days=1))
        dates = f'{day_text(first)}–{day_text(last)}' if first <= last else 'outside this rota'
    else:
        rule = source_rule or copy.get('definition', {}).get('rule') or {}
        if source_line is not None:
            # Catalogue policy activation is lifecycle metadata; the authored line owns the rule's dates.
            from packages.domain.rule_lines import when
            starts_on, ends_on = when(rule, source_line)
            block = (source_line.get('settings') or {}).get('block_quota') or {}
            if (starts_on and not ends_on and block.get('repeat')
                    and str(starts_on) == str(copy.get('starts_on'))):
                # This start is also the block anchor; rule.propose auto-filled it, so it will show in the counting-period field once that field exists.
                starts_on = None
        else:
            starts_on, ends_on = copy.get('starts_on'), copy.get('ends_on')
        first = date.fromisoformat(str(starts_on)) if starts_on else None
        last = date.fromisoformat(str(ends_on)) - timedelta(days=1) if ends_on else None
        if first and last:
            dates = day_text(first) if first == last else f'{day_text(first)}–{day_text(last)}'
        elif first:
            dates = f'from {day_text(first)}'
        elif last:
            dates = f'until {day_text(last)}'
        else:
            dates = ''
    scope = copy['definition']['scope']
    days = scope.get('weekdays')
    day_text = 'every day' if not days or set(days) == set(range(7)) else _join(WEEKDAYS[d] for d in sorted(days))
    clocks = ''
    start, end = scope.get('start_time', '00:00'), scope.get('end_time', '24:00')
    if (start, end) != ('00:00', '24:00'):
        clocks = f', {start}–{end}'
    return f'{dates}, {day_text}{clocks}' if dates else f'{day_text}{clocks}'


def _period_words(rule, line):
    """Render the configured count window for catalogue and legacy rules."""
    from packages.domain.rule_lines import measure
    from packages.contracts.rule_catalogue import catalogue_entry, slot_for_number

    catalogue_rule = rule.get('kind') == 'catalogue'
    if catalogue_rule and not rule.get('id'):
        raise RuleExplanationInputError('A catalogue rule explanation needs a catalogue id')
    measured = measure(rule, line, block=True) if catalogue_rule else {rule.get('kind'): rule}
    kind = ('block_quota' if measured.get('block_quota') else
            'max_duties' if measured.get('max_duties') else 'max_hours' if measured.get('max_hours') else None)
    if not kind:
        return ''
    entry = catalogue_entry(rule.get('id'), rule.get('catalogue_version', 1)) if catalogue_rule else None
    settings = dict(measured[kind])
    if entry:
        settings.update(entry.get('default_settings', {}).get(kind, {}))
        settings.update((rule.get('settings') or {}).get(kind, {}))
        settings.update((line.get('settings') or {}).get(kind, {}))
        keys = list(line.get('numbers') or {})
        for key in keys:
            slot = slot_for_number(entry, key, rule, line, keys)
            if slot['kind'] == kind:
                settings.update(slot.get('fixed') or {})
                break
    alignment = settings.get('window_alignment')
    window = settings.get('window')
    days = settings.get('window_days')
    if alignment == 'calendar_month' or window == 'month':
        return 'a month'
    if alignment == 'calendar_week' or window == 'week':
        return 'a week'
    if alignment == 'day' or window == 'day' or days == 1:
        return 'a day'
    if alignment == 'fixed' or window == 'fixed':
        return f'per {days}-day block' if days else 'a period'
    if (alignment == 'rolling' or window == 'rolling' or days) and days:
        return f'in any {days} days'
    if alignment == 'block':
        return 'a period'
    return ''


def _number_with_period(number, period):
    if period and number not in {'no duties', 'a different duty pattern', 'preferred allocation'}:
        return f'{number} {period}'
    return number


def _number_text(rule, data=None, *, exact=False, line_numbers=None, complete=False):
    kind = rule.get('kind')
    if kind == 'forbidden_transition':
        from_ids, to_ids = rule.get('from_type_ids') or (), rule.get('to_type_ids') or ()
        if data and from_ids and to_ids:
            from_text = _compact_labels(data, 'assignment_type_ids', from_ids)
            to_text = _compact_labels(data, 'assignment_type_ids', to_ids)
            overtime = ' when either duty is overtime' if rule.get('overtime_only') else ''
            return f'must not schedule {to_text} after {from_text}{overtime}'
        return 'must follow a different duty pattern (conditions apply — see lines)'
    if kind in {'max_consecutive_duty_days', 'rest_after_duty_run'}:
        types = _compact_labels(data, 'assignment_type_ids', rule['assignment_type_ids']) if data else 'the selected duty types'
        if kind == 'max_consecutive_duty_days':
            days = rule['maximum']
            return f'at most {days:g} {_singular("days", days)} in a row on {types}'
        hours, days = rule['hours'], rule['run_days']
        return f'at least {hours:g} {_singular("hours", hours)} off after {days:g} or more days in a row on {types}'
    if kind == 'supervision_limit':
        maximum = rule.get('maximum')
        ranks = rule.get('trainee_category_ids') or ()
        labels = _value_labels(data or {}, 'category_ids', ranks)
        if maximum is not None:
            limit = f'at most {maximum:g} {_singular("trainees", maximum)}'
            if complete:
                limit += f' per supervisor, counting {_review_rank_names(data, ranks) if ranks else "all trainee ranks"}'
                extra = rule.get('overflow_maximum', 0)
                if extra:
                    overflow = _review_rank_names(data, rule['overflow_category_ids'])
                    limit += f' with up to {extra:g} extra for {overflow}'
            return limit
        if complete and ranks:
            return f'supervision applies to {_review_rank_names(data, ranks)}'
        if ranks and data:
            labels = [label for label in labels if label]
            if labels:
                return f'supervision applies to {_rank_group(labels)}'
        return 'supervision applies'
    if kind == 'team_lead_requirement':
        limits = []
        for key, direction in (('minimum', 'at least'), ('maximum', 'at most')):
            value = rule.get(key)
            if value is not None:
                limits.append(f'{direction} {value:g} {_singular("team leads", value)}')
        return ' and '.join(limits) or 'the team-lead requirement applies'
    number = rule_number(rule) or {}
    value = number.get('value')
    if complete and kind in {'balance_goal', 'allocation_preference'}:
        value = rule.get('amount' if kind == 'balance_goal' else 'priority')
    if kind == 'block_quota' and value is None:
        value = rule.get('amount')
    if value is None:
        if kind == 'restriction':
            return 'no duties'
        if kind == 'shift_succession':
            return 'a different duty pattern'
        if kind == 'allocation_overtime':
            return 'overtime may be offered'
        if kind == 'allocation_preference':
            return 'preferred allocation'
        if kind == 'balance_goal':
            return 'a fair share'
        return 'the configured limit'
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    unit, direction = _KIND_LABELS.get(kind, (number.get('unit') or rule.get('metric') or 'units', None))
    unit = {'session_units': 'session units', 'duties': 'duties', 'hours': 'hours'}.get(unit, unit)
    overtime = _OVERTIME_LABELS.get(rule.get('overtime')) if kind == 'block_quota' else None
    prefix = f'{overtime} ' if overtime else ''
    if exact:
        return f'exactly {value:g} {prefix}{_singular(unit, value)}'
    if line_numbers and line_comparison(line_numbers) == 'range':
        minimum = line_numbers['min']['value']
        maximum = line_numbers['max']['value']
        return f'between {minimum:g} and {maximum:g} {prefix}{_singular(unit, maximum)}'
    if kind == 'block_quota':
        direction = {'minimum': 'at least', 'maximum': 'at most', 'target': 'aim for'}.get(rule.get('comparison'), 'aim for')
    else:
        direction = {'minimum': 'at least', 'maximum': 'at most'}.get(direction, direction or 'configured as')
    if kind == 'allocation_preference':
        return f'priority {value}'
    if kind == 'balance_goal':
        return f'aim for {value:g} {unit}'
    return f'{direction} {value:g} {prefix}{_singular(unit, value)}'


def rule_value_summary(policies, labels):
    """Describe each effective value together with the scope and dates that make it apply."""
    labels = {**labels, '_tag_names': _tag_names(labels.get('tags') or {}, labels.get('people') or {})}
    summaries = []
    for policy in policies:
        definition = policy['definition']
        rule = definition.get('rule')
        if not isinstance(rule, dict):
            summaries.append('Rule definition is incompatible')
            continue
        scope = definition['scope']
        tree = {'match': 'all', 'conditions': _requirements(scope)}
        conditions = _condition_text(labels, tree, complete=True)
        period = _period_words(rule, policy.get('template_line') or {})
        number = _number_with_period(_number_text(rule, labels, complete=True), period)
        when = _when_text(policy, None, None, rota=False)
        level = 'mandatory' if definition.get('severity', 'mandatory') == 'mandatory' else f"advisory ({definition.get('strength') or 'medium'})"
        details = [number, level, when, conditions]
        for key, many in PRIMITIVE_CONDITION_FIELDS.get(rule['kind'], {}).items():
            if rule.get(key):
                selectors = rule[key] if many else [rule[key]]
                details.extend(f'{key.replace("_", " ")} {text}' for selector in selectors
                               if (text := _condition_text(labels, selector, complete=True)))
        for person_id, amount in sorted((rule.get('person_amounts') or {}).items()):
            if person_id in labels['people']:
                name = _label(labels, 'people', person_id)
                details.append(f'{name}: {_number_text({**rule, "amount": amount}, labels, complete=True)}')
        summaries.append(' · '.join(part for part in details if part))
    return sorted(set(summaries)) or None


def _short_number(numbers):
    """Compact comparison token for narrow cells; the full wording stays in ``cell``."""
    comparison = line_comparison(numbers)
    if comparison == 'exact':
        return f"= {numbers['min']['value']:g}"
    if comparison == 'minimum':
        return f"≥ {numbers['min']['value']:g}"
    if comparison == 'maximum':
        return f"≤ {numbers['max']['value']:g}"
    if comparison == 'range':
        return f"{numbers['min']['value']:g}–{numbers['max']['value']:g}"
    if comparison == 'target':
        return f"aim {numbers['target']['value']:g}"
    return None


def _cell_text(copy, number, where, period, rule, line):
    """Short cell wording built from the same number/scope/date inputs as the explainer sentence."""
    from packages.domain.rule_lines import measure, when

    catalogue_rule = rule.get('kind') == 'catalogue'
    effective_rule = copy['definition']['rule']
    quota = effective_rule.get('kind') == 'block_quota'
    if quota:
        settings = effective_rule
    else:
        measured = measure(rule, line, block=True) if catalogue_rule else {rule.get('kind'): rule}
        settings = measured.get('block_quota') or measured.get('max_duties') or measured.get('max_hours') or {}
    overtime = _OVERTIME_LABELS.get(settings.get('overtime'))
    parts = []
    if where != 'All clinics and duties':
        parts.append(where)
    if overtime and not quota:
        parts.append(overtime)
    rendered_number = _number_with_period(number, period)
    rendered = ' '.join([*parts, rendered_number]) if parts else rendered_number
    _, ends_on = when(rule, line) if catalogue_rule else (line.get('starts_on'), line.get('ends_on') or copy.get('ends_on'))
    if ends_on:
        end = date.fromisoformat(str(ends_on)) - timedelta(days=1)
        rendered += f', until {end.day} {end:%b}'
    qualified = bool(parts or overtime or period or ends_on)
    return rendered, qualified


def _singular(unit, value):
    try:
        one = float(value) == 1
    except (TypeError, ValueError):
        one = False
    if not one:
        return unit
    return {'duties': 'duty', 'people': 'person', 'hours': 'hour', 'trainees': 'trainee',
            'team leads': 'team lead', 'days in a row': 'day in a row',
            'weekends in a row': 'weekend in a row', 'session units': 'session unit'}.get(unit, unit)


def _person_noun(who, *, singular=False):
    text = who.strip()
    if text.casefold().startswith('resident '):
        rank = text.split(' ', 1)[1]
        return f'resident {rank}' if singular else f'residents {rank}'
    if text.casefold().startswith('residents ('):
        ranks = text[text.find('(') + 1:text.rfind(')')]
        return f'resident from {ranks}' if singular else f'residents from {ranks}'
    if text.casefold().startswith('fellow'):
        return 'fellow or above' if text.casefold() == 'fellow and above' else text[0].lower() + text[1:]
    if text.casefold().startswith('everyone'):
        return 'person'
    return f"{'person' if singular else 'people'} from {text}"


def _text(copy, who, where, when, number, *, condition='', level='mandatory', weight=None,
          restriction_allowed='', period=''):
    kind = copy['definition']['rule'].get('kind')
    subject = who if where == 'All clinics and duties' else f'{who} at {where}'
    if kind in {'restriction', 'workload_limit'} and number == 'no duties':
        if restriction_allowed:
            subject, phrase = who, f'may work only {restriction_allowed}; otherwise must have no duties'
        elif where != 'All clinics and duties':
            subject, phrase = who, f'never work {where}'
        else:
            phrase = 'must have no duties'
    elif kind in {'forbidden_transition', 'shift_succession'}:
        phrase = number if kind == 'forbidden_transition' else f'must follow {number}'
    elif kind == 'minimum_cover':
        cover_number = number.removesuffix(' person').removesuffix(' people')
        singular = cover_number.startswith(('at least 1', 'at most 1'))
        phrase = f'{cover_number} {_person_noun(who, singular=singular)} per session'
        subject = f'{who} across all clinics and duties' if where == 'All clinics and duties' else where
    elif kind in {'supervision_limit', 'team_lead_requirement'}:
        phrase = number
    elif kind in {'allocation_overtime', 'allocation_preference', 'balance_goal'}:
        phrase = number
    else:
        phrase = _number_with_period(number, period)
    if level == 'advisory':
        phrase = f'{phrase} (preference, {weight or "configured weight"})'
    qualifier = f'; {condition}' if condition else ''
    return f'{subject}: {phrase} ({when}{qualifier}).'


def _summary_short(sentence):
    """Keep the rule's core wording while dropping dates and preference qualifiers."""
    core = sentence['text'].removesuffix('.').rsplit(' (', 1)[0]
    core = re.sub(r'\s+\(preference, [^)]+\)', '', core).replace('(', '').replace(')', '')
    number, cell = sentence.get('number'), sentence.get('cell')
    if number and cell and number in cell:
        period = cell.rsplit(number, 1)[1].split(', until ', 1)[0].strip()
        if period and period not in core:
            core = f'{core} {period}'
    return ' '.join(core.split())


def _question_group(data, original, scope, effective_kind=None, effective_severity='mandatory'):
    """Resolve the catalogue's clinician question for an effective copy.

    V2 owns the labels. Historical catalogue ids use their mapped V2 entry, with
    protected/no-duty aliases and person/group scope routing retained in metadata.
    """
    rule = original.get('definition', {}).get('rule', {})
    catalogue_id = rule.get('id')
    version = rule.get('catalogue_version', 1)
    entry = question_group_entry(catalogue_id, version)
    values = _scope_values(scope, WHO_FIELDS, positive_only=True)
    scope_kind = 'person' if values.get('person_ids') or values.get('person_id') else 'group'
    if not entry:
        return (question_group_for_effective_kind(effective_kind, severity=effective_severity, scope=scope_kind)
                or QUESTION_GROUPS['who_where'])
    aliases = entry.get('question_group_aliases') or {}
    if rule.get('id') in aliases:
        return aliases[rule['id']]
    slot_groups = entry.get('question_group_by_slot') or {}
    if effective_kind in slot_groups:
        return slot_groups[effective_kind]
    group = entry.get('question_group')
    by_scope = entry.get('question_group_by_scope') or {}
    if by_scope:
        if values.get('person_ids') or values.get('person_id'):
            return by_scope.get('person', group)
        if any(values.get(field) for field in ('category_ids', 'category_id', 'programme_ids', 'programme_id',
                                                'rotation_type_ids', 'rotation_type_id', 'cohort_ids', 'cohort_id',
                                                'tags', 'capability_ids')):
            return by_scope.get('group', group)
        return by_scope.get('group', group)
    return group or QUESTION_GROUPS['who_where']


def _merge_effective_sentence(row, sentence):
    """Coalesce one line's mandatory number and equal advisory target.

    Catalogue expansion emits separate copies for a minimum and a target even when
    they are the same effective number.  The explanation is one line: the mandatory
    obligation wins, so its text never carries advisory wording.
    """
    source_ids = tuple(sentence.get('source_line_ids') or ())
    if not source_ids:
        row['sentences'].append(sentence)
        return
    facts = tuple(sentence[key] for key in ('who', 'where', 'when', 'safety'))
    existing = next((item for item in row['sentences']
                     if tuple(item[key] for key in ('who', 'where', 'when', 'safety')) == facts
                     and tuple(item.get('source_line_ids') or ()) == source_ids), None)
    if existing is None:
        row['sentences'].append(sentence)
        return
    if existing['number'] != sentence['number']:
        row['sentences'].append(sentence)
        return
    if existing['level'] == sentence['level'] == 'advisory':
        # Preserve distinct preference weights even when their rendered number agrees.
        if existing.get('weight') != sentence.get('weight'):
            row['sentences'].append(sentence)
            return
    elif existing['level'] != sentence['level']:
        mandatory = existing if existing['level'] == 'mandatory' else sentence
        index = row['sentences'].index(existing)
        row['sentences'][index] = mandatory
        existing = mandatory
    existing['source_line_ids'] = list(dict.fromkeys(existing['source_line_ids'] + sentence['source_line_ids']))


def _selector_tokens(value):
    if not value or value == 'everyone':
        return []
    return [part.strip() for part in value.split(',') if part.strip()]


def _people_for_who(data, tokens, first, last):
    zone = data['organisation']['timezone']
    active_ends = {pid: end for pid, person in data.get('people', {}).items()
                   if (end := person_active_end(person, last, zone)) is not None and first < end}
    if not tokens:
        return set(active_ends)
    people = set()
    rows = data.get('_person_rows') or index_person_rows(data)
    for token in tokens:
        kind, _, ident = token.partition(':')
        if kind == 'person' or token in data.get('people', {}):
            if ident in active_ends:
                people.add(ident)
            elif token in active_ends:
                people.add(token)
            continue
        category = ident if kind == 'rank' else token
        if category not in data.get('categories', {}):
            continue
        for pid, end in active_ends.items():
            if any(row.get('category_id') == category and within_dates(row, first, end, zone)
                   for row in rows['memberships'].get(pid, ())):
                people.add(pid)
    return people


def _where_tokens(value):
    return _selector_tokens(value)


def _where_matches(data, scope, tokens):
    if not tokens:
        return True
    values = _scope_values(scope, WHERE_FIELDS, positive_only=True)
    selected = set()
    for token in tokens:
        kind, _, ident = token.partition(':')
        if kind in {'clinic', 'service'}:
            selected.add(ident)
        elif kind in {'place', 'location'}:
            selected.add(ident)
        elif kind in {'type', 'duty'}:
            selected.add(ident)
        else:
            selected.add(token)
    present = set().union(*(set(found) for found in values.values()))
    return not present or bool(selected & present)


def _scope_reaches_person(data, scope, person_id, first, last):
    """Ask the canonical scope evaluator whether a line can bind this person.

    A line's ``where`` is a session selector, so a person-only reach check must not
    reject it merely because ``scope_applies(..., shift=None)`` has no session to
    inspect.  The rule-map's duty-witness projection handles that case with the
    same evaluator and virtual duty contexts.
    """
    last = person_active_end(data['people'].get(person_id), last, data['organisation']['timezone'])
    if last is None or first >= last:
        return False
    if not has_session_lines(scope_tree(scope)):
        return scope_applies(data, scope, person_id, None, first, last)
    try:
        return scope_has_duty_witness(data, scope, person_id, first, last, data['workspace']['department_id'])
    except ValueError:
        # A malformed or unsupported session projection cannot make a configured
        # person line disappear from an explanation; the checker remains the
        # authority for validation of that scope.
        return scope_applies(data, scope, person_id, None, first, last)


def _effective_scope(copy, source_line):
    """Keep authored line predicates alongside resolver-added internal predicates.

    ``rule_lines.scope_of`` intentionally flattens simple positive predicates into
    legacy scope fields.  The effective copy therefore needs the original catalogue
    line's trees to explain negative, grouped, or otherwise non-flat conditions.
    """
    scope = copy['definition']['scope']
    if not source_line:
        return scope
    trees = [source_line.get(key) for key in ('who', 'where') if source_line.get(key)]
    trees = [tree for tree in trees if tree.get('conditions')]
    if not trees:
        return scope
    existing = scope.get('conditions')
    def contains(node, candidate):
        if node == candidate:
            return True
        return any(contains(child, candidate) for child in node.get('conditions') or ()) if isinstance(node, dict) else False

    conditions = ([existing] if existing else []) + [tree for tree in trees if not contains(existing, tree)]
    if not conditions:
        return scope
    return {**scope, 'conditions': {'match': 'all', 'conditions': conditions}}


def _authored_line_index(policies):
    """Index authored lines by their owning catalogue policy and line identity.

    Generated policies can reuse another policy's line ID as provenance.
    """
    index = {}
    for policy in policies:
        rule = policy.get('definition', {}).get('rule', {})
        if rule.get('kind') != 'catalogue':
            continue
        for line in rule.get('lines') or ():
            line_id = line.get('id')
            if line_id:
                index[(policy['id'], line_id)] = line
            source_id = line.get('_source_identity')
            if source_id:
                index[(policy['id'], source_id)] = line
    return index


def rule_set_fingerprint(source, day, rules, *, data=None):
    """Identify the effective department rules and return their approved person exception ids by rule."""
    body = {'source': source, 'day': day, 'rules': [
        {'id': rule['rule_id'], 'revision': rule['revision'], 'strength': rule['level'],
         'line_ids': sorted(rule['line_ids'])}
        for rule in sorted(rules, key=lambda row: row['rule_id'])
    ]}
    exceptions = []
    if data is not None and data['exceptions']:
        organisation = data['organisation']
        lo = local_midnight(day, organisation['timezone'])
        hi = local_midnight(day + timedelta(days=1), organisation['timezone'])
        rule_ids = {rule['rule_id'] for rule in rules}
        policies = {policy['id']: policy for policy in data['policies'] if policy['id'] in rule_ids}
        # Check each record so the fingerprint covers overlapping approvals as well.
        for row in data['exceptions']:
            policy = policies.get(row['policy_id'])
            if policy is not None and exception_for({'organisation': organisation, 'exceptions': (row,)},
                                                    policy, row['person_id'], lo, hi):
                exceptions.append((row['id'], row['revision'], row['policy_id']))
    exception_versions = []
    exception_ids = {}
    for exception_id, revision, rule_id in sorted(exceptions):
        exception_versions.append((exception_id, revision))
        exception_ids.setdefault(rule_id, []).append(exception_id)
    if exception_versions:
        body['person_exceptions'] = exception_versions
    count = sum(len(ids) for ids in exception_ids.values())
    return digest(body), count, exception_ids


def _overlap_binding_reason(count):
    if count == 2:
        return 'Both overlapping lines apply, so the strictest binds.'
    return f'All {count} overlapping lines apply, so the strictest binds.'


def _department_people(data, selected, first, last, zone):
    """Active people belonging to the workspace's department during ``[first, last)``."""
    dept = (data.get('workspace') or {}).get('department_id')
    if not dept or 'memberships' not in data:
        return sorted(selected)
    people = data.get('people') or {}
    rows = data.get('_person_rows') or index_person_rows(data)
    active = []
    for pid in sorted(selected):
        end = person_active_end(people.get(pid), last, zone)
        if end is None or first >= end:
            continue
        if any(row.get('department_id') == dept and within_dates(row, first, end, zone)
               for row in rows['memberships'].get(pid, ())):
            active.append(pid)
    return active


def _binding_cuts(runtime, matched, pid, first, person_end, zone):
    """Collect every local midnight where line dates, person facts, or date predicates can change."""
    from zoneinfo import ZoneInfo
    from .conditions import _condition_points, _date_predicate_points
    from .date_sets import resolve_date_sets

    points = {first, person_end}
    date_conditions = []
    date_selections = set()

    def visit(node):
        if not node:
            return
        if 'conditions' in node:
            for child in node.get('conditions') or ():
                visit(child)
        elif node.get('field') == 'date':
            date_conditions.append(node)
        elif node.get('field') == 'date_set_ids':
            date_selections.add((
                tuple(sorted(set(absolute_values(node) or []))),
                tuple(sorted(set(node.get('entry_names') or []))),
            ))

    for entry, lo_bound, hi_bound in matched:
        points.add(lo_bound)
        points.add(hi_bound)
        tree = scope_tree(entry['scope'])
        points.update(point for point in _condition_points(runtime, tree, pid, first, person_end)
                      if first <= point <= person_end)
        visit(tree)
    if date_conditions:
        points.update(_date_predicate_points(date_conditions, first, person_end, zone))
    if date_selections:
        first_day = first.astimezone(ZoneInfo(zone)).date()
        last_day = (person_end - timedelta(microseconds=1)).astimezone(ZoneInfo(zone)).date()
        for set_ids, names in sorted(date_selections):
            for occurrence in resolve_date_sets(runtime, first_day, last_day, set_ids or None, names):
                days = [date.fromisoformat(occurrence['first_day'])]
                end = date.fromisoformat(occurrence['last_day'])
                if end < last_day:
                    days.append(end + timedelta(days=1))
                points.update(point for day in days if first < (point := local_midnight(day, zone)) < person_end)
    return sorted(points)


def _person_bindings_for_rule(runtime, original, rendered_entries, dept_people, first, last, zone):
    """Resolve the single binding value for each person reached by overlapping lines of one catalogue rule."""
    from .rule_lines import binding_strictness, overlapping_line_groups, strictest_copy, tier
    from .validation import named_people as scope_named_people

    groups = overlapping_line_groups(original)
    if not groups or not dept_people or not rendered_entries:
        return {}
    original_lines = (original.get('definition') or {}).get('rule', {}).get('lines') or ()
    line_index_by_id = {line['id']: idx for idx, line in enumerate(original_lines) if line.get('id')}
    tiers = {line['id']: tier(line) for line in original_lines if line.get('id')}

    dept_set = set(dept_people)
    prepared = []
    for copy, scope, sentence, value_text in rendered_entries:
        template = copy.get('template_line') or {}
        line_id = template.get('id')
        line_idx = line_index_by_id.get(line_id)
        if line_idx is None:
            continue
        start = max(first, local_midnight(date.fromisoformat(str(copy['starts_on'])), zone)) if copy.get('starts_on') else first
        end = min(last, local_midnight(date.fromisoformat(str(copy['ends_on'])), zone)) if copy.get('ends_on') else last
        if start >= end:
            continue
        listed = scope_named_people(scope)
        candidates = dept_set if listed is None else dept_set & listed
        slots = set((template.get('slot') or '').split('+'))
        prepared.append({
            'copy': copy, 'scope': scope, 'sentence': sentence, 'value_text': value_text,
            'line_id': line_id, 'line_idx': line_idx, 'start': start, 'end': end,
            'candidates': candidates, 'slots': slots,
        })
    if len(prepared) < 2:
        return {}

    grouped_entries = []
    grouped_copy_ids = set()
    for number_key, _, line_indexes in groups:
        index_set = set(line_indexes)
        entries = [entry for entry in prepared if entry['line_idx'] in index_set and number_key in entry['slots']]
        if len(entries) >= 2:
            grouped_entries.append(entries)
            grouped_copy_ids.update(id(entry['copy']) for entry in entries)
    if not grouped_entries:
        return {}

    other_entries = [entry for entry in prepared if id(entry['copy']) not in grouped_copy_ids]
    is_safety = safety_rule(original['definition'])
    has_exceptions = bool(not is_safety and runtime.get('exceptions'))
    people = runtime.get('people') or {}

    candidate_people = set()
    for entries in grouped_entries:
        counts = {}
        for entry in entries:
            for pid in entry['candidates']:
                counts[pid] = counts.get(pid, 0) + 1
        candidate_people.update(pid for pid, count in counts.items() if count >= 2)
    if not candidate_people:
        return {}

    bindings = {}
    for pid in sorted(candidate_people):
        person_end = person_active_end(people.get(pid), last, zone)
        if person_end is None or first >= person_end:
            continue
        if has_exceptions and exception_for(runtime, original, pid, first, person_end):
            continue
        if any(pid in entry['candidates']
               and entry['start'] < min(entry['end'], person_end)
               and _scope_reaches_person(runtime, entry['scope'], pid, entry['start'], min(entry['end'], person_end))
               for entry in other_entries):
            continue
        resolved = []
        for entries in grouped_entries:
            matched = []
            for entry in entries:
                if pid not in entry['candidates']:
                    continue
                lo_bound, hi_bound = entry['start'], min(entry['end'], person_end)
                if lo_bound >= hi_bound:
                    continue
                if _scope_reaches_person(runtime, entry['scope'], pid, lo_bound, hi_bound):
                    matched.append((entry, lo_bound, hi_bound))
            if matched:
                resolved.append(matched)
        if len(resolved) != 1 or len(resolved[0]) < 2:
            continue
        matched = resolved[0]
        cuts = _binding_cuts(runtime, matched, pid, first, person_end, zone)
        overlap_seen = False
        consistent = True
        winning_sig = None
        full_winners = None
        overlapping_entries = {}
        for lo, hi in zip(cuts, cuts[1:]):
            active_here = [entry for entry, lo_bound, hi_bound in matched
                           if lo_bound <= lo and hi <= hi_bound
                           and _scope_reaches_person(runtime, entry['scope'], pid, lo, hi)]
            if not active_here:
                continue
            if len(active_here) >= 2:
                overlap_seen = True
                for entry in active_here:
                    overlapping_entries[entry['line_idx']] = entry
            best_copy = strictest_copy([entry['copy'] for entry in active_here], tiers=tiers)
            if best_copy is None:
                consistent = False
                break
            sig = binding_strictness(best_copy)
            if winning_sig is None:
                winning_sig = sig
            elif sig != winning_sig:
                consistent = False
                break
            tied_here = {entry['line_idx'] for entry in active_here if binding_strictness(entry['copy']) == sig}
            full_winners = tied_here if full_winners is None else (full_winners & tied_here)
        if not consistent or not overlap_seen or not full_winners or len(overlapping_entries) < 2:
            continue
        winner_candidates = [overlapping_entries[idx] for idx in full_winners if idx in overlapping_entries]
        if not winner_candidates:
            continue
        winner_entry = min(winner_candidates, key=lambda entry: (-tiers.get(entry['line_id'], 0), entry['line_idx']))
        ordered = [overlapping_entries[idx] for idx in sorted(overlapping_entries)]
        bindings[pid] = {
            'sentence': winner_entry['sentence']['text'],
            'number': winner_entry['value_text'],
            'reason': _overlap_binding_reason(len(ordered)),
            'winning_line_id': winner_entry['line_id'],
            'line_ids': [entry['line_id'] for entry in ordered],
            'line_refs': [entry['line_idx'] + 1 for entry in ordered],
        }
    return bindings


def explain_rules(data, *, who=None, where=None, rota=True, permitted_people=None):
    """Return the API's explained-rule contract for a snapshot.

    ``who`` is ``person:<id>`` or ``rank:<category id>`` (comma-separated values are
    accepted for private/report tooling).  ``where`` accepts bare ids or
    ``service:``, ``location:`` and ``type:`` prefixes.  Rota reads clip dates to
    the workspace; department rule reads use each effective copy's own dates.
    """
    from .rule_lines import catalogue_display_policies, safety_display_key
    data = {**data, 'policies': catalogue_display_policies(data.get('policies') or [], data)}
    workspace = data['workspace']
    department = workspace.get('department_id')
    zone = data['organisation']['timezone']
    first = local_midnight(date.fromisoformat(str(workspace['starts_on'])), zone)
    last = local_midnight(date.fromisoformat(str(workspace['ends_on'])), zone)
    tokens = _selector_tokens(who)
    person_rows = data.get('_person_rows') or index_person_rows(data)
    people_rows = data.get('people') or {}
    if permitted_people is None:
        permitted_people = _department_people({**data, '_person_rows': person_rows}, people_rows, first, last, zone)
    people = {pid: people_rows[pid] for pid in permitted_people if pid in people_rows}
    selected = _people_for_who({**data, 'people': people, '_person_rows': person_rows}, tokens, first, last)
    allowed_categories = {token.partition(':')[2] for token in tokens if token.startswith('rank:')}
    where_tokens = _where_tokens(where)
    runtime = {**data, 'policies': active_rules(data.get('policies') or [], context=data),
               '_person_rows': person_rows,
               '_person_dates_cache': {}, '_line_index_cache': {}, '_scope_matches_cache': {},
               '_scope_interval_cache': {}, '_scope_membership_index': data.get('_scope_membership_index')}
    captured_labels = _sentence_labels(runtime, department, people)
    current = safety_scope_inputs(runtime, {'_current_safety_scope': True})
    current_labels = captured_labels if current is runtime else _sentence_labels(current, department, people)
    originals = {p['id']: p for p in data.get('policies') or []}
    policy_order = {policy_id: index for index, policy_id in enumerate(originals)}
    authored_lines = _authored_line_index(data.get('policies') or ())
    grouped = {}
    order = []
    rendered_copies = defaultdict(list)
    for copy in sorted(runtime['policies'], key=lambda copy: (
            policy_order.get(copy['id'], len(originals)), safety_display_key(copy))):
        original = originals.get(copy['id'])
        if (original is None or department and original.get('department_id') not in (None, department)
                or not within_dates(copy, first, last, zone)):
            continue
        template_line = copy.get('template_line') or {}
        source_id = template_line.get('id')
        source_line = authored_lines.get((original['id'], source_id))
        scope = _effective_scope(copy, source_line)
        if not _where_matches(data, scope, where_tokens):
            continue
        if tokens:
            start = max(first, local_midnight(date.fromisoformat(str(copy['starts_on'])), zone)) if copy.get('starts_on') else first
            end = min(last, local_midnight(date.fromisoformat(str(copy['ends_on'])), zone)) if copy.get('ends_on') else last
            matches = {pid for pid in selected if _scope_reaches_person(runtime, scope, pid, start, end)}
            if not matches:
                continue
        else:
            matches = set()
        original_rule = (original.get('definition') or {}).get('rule') or {}
        definition = copy['definition']
        rule = definition['rule']
        kind = rule.get('kind')
        sentence_level = definition.get('severity', 'mandatory')
        level = 'mandatory' if sentence_level == 'mandatory' else 'advisory'
        question_group = QUESTION_GROUPS['who_where']
        safety = True
        safety_error = None
        try:
            safety = safety_rule(definition)
        except Exception as error:
            safety_error = error
        try:
            if safety_error is not None:
                raise safety_error
            labels = current_labels if scope.get('_current_safety_scope') else captured_labels
            display_scope = copy.get('_authored_scope', scope)
            sentence_who = _who_text(labels, display_scope, matches, allowed_categories)
            restriction_allowed = _restriction_allowed(labels, display_scope, kind)
            sentence_when = _when_text(copy, workspace, zone, source_line, original_rule, rota=rota)
            sentence_where = _where_text(labels, display_scope, kind=kind)
            line_numbers = source_line.get('numbers') if source_line else None
            exact = bool(line_numbers and line_comparison(line_numbers) == 'exact')
            number = _number_text(rule, labels, exact=exact, line_numbers=line_numbers)
            weight = None if sentence_level == 'mandatory' else copy['definition'].get('strength')
            display_rule = original_rule if source_line is not None else rule
            display_line = source_line if source_line is not None else template_line
            period = _period_words(display_rule, display_line)
            condition = _condition_text(labels, display_scope.get('conditions'), restriction_allowed=restriction_allowed)
            question_group = _question_group(data, original, scope, kind, sentence_level)
            cell, qualified = _cell_text(copy, number, sentence_where, period, display_rule, display_line)
            sentence = {'text': _text(copy, sentence_who, sentence_where, sentence_when, number,
                                      condition=condition, level=level, weight=weight,
                                      restriction_allowed=restriction_allowed, period=period),
                        'question_group': question_group, 'who': sentence_who, 'where': sentence_where, 'when': sentence_when,
                        'number': number, 'level': level, 'weight': weight,
                        'cell': cell, 'short': _short_number(line_numbers), 'qualified': qualified,
                        'safety': safety,
                        'source_line_ids': [source_id] if source_id else []}
            rid = original['id']
            if rid not in grouped:
                grouped[rid] = {'rule_id': rid, 'title': original.get('name') or 'Rule',
                                'catalogue_id': original_rule.get('id'),
                                'question_group': question_group,
                                'level': sentence['level'], 'safety': sentence['safety'], 'sentences': [],
                                'line_ids': [], 'summary_sentence': None, 'summary_short': None,
                                'unexplained': False}
                order.append(rid)
            row = grouped[rid]
            row['level'] = 'mandatory' if row['level'] == 'mandatory' or sentence['level'] == 'mandatory' else 'advisory'
            row['safety'] = bool(row['safety'] or sentence['safety'])
            _merge_effective_sentence(row, sentence)
            if rota and original_rule.get('kind') == 'catalogue' and len(original_rule.get('lines') or ()) >= 2:
                rendered_copies[rid].append((copy, scope, sentence, _number_with_period(number, period)))
        except Exception as error:
            if isinstance(error, (ValidationError, RuleExplanationInputError)) and not safety:
                logger.warning(
                    "Skipping malformed rule line in explanation",
                    extra={'policy_id': copy.get('id'), 'line_id': source_id, 'error_type': type(error).__name__},
                    exc_info=True,
                )
                continue
            rid = original['id']
            row = grouped.get(rid)
            if row is None:
                row = {'rule_id': rid, 'title': original.get('name') or 'Rule',
                       'catalogue_id': original_rule.get('id'),
                       'question_group': question_group, 'level': level, 'safety': bool(safety),
                       'sentences': [], 'line_ids': [], 'summary_sentence': None,
                       'summary_short': None, 'unexplained': True}
                grouped[rid] = row
                order.append(rid)
            else:
                row['unexplained'] = True
                row['safety'] = bool(row['safety'] or safety)
                row['level'] = 'mandatory' if row['level'] == 'mandatory' or level == 'mandatory' else 'advisory'
            logger.error(
                "Rule safety classification failed" if safety_error is not None else "Rule line explanation failed",
                extra={'policy_id': copy.get('id'), 'line_id': source_id, 'error_type': type(error).__name__},
                exc_info=True,
            )
            continue
        for line_id in sentence.get('source_line_ids') or ():
            if line_id not in row['line_ids']:
                row['line_ids'].append(line_id)
    # Approved person exceptions are explanations in their own right and must use the same rule title.
    for exception in data.get('exceptions') or ():
        if exception.get('status') != 'approved' or exception.get('policy_id') not in grouped:
            continue
        if tokens and exception.get('person_id') not in selected:
            continue
        policy = originals.get(exception['policy_id'])
        if not policy or exception.get('policy_revision') != policy.get('revision'):
            continue
        end = exception.get('ends_on') or 'open-ended'
        who_text = _label(captured_labels, 'people', exception.get('person_id'))
        sentence = {'text': f'{who_text} has an approved exception to this rule from {exception.get("starts_on")} to {end}.',
                    'question_group': grouped[exception['policy_id']]['question_group'],
                    'who': who_text, 'where': 'Approved exception', 'when': f'{exception.get("starts_on")}–{end}',
                    'number': 'exception', 'cell': 'Approved exception', 'qualified': True,
                    'level': 'advisory', 'safety': False, 'source_line_ids': []}
        grouped[exception['policy_id']]['sentences'].append(sentence)
    rows = [grouped[rid] for rid in order if grouped[rid]['sentences'] or grouped[rid].get('unexplained')]
    dept_people = None
    for row in rows:
        row['summary_sentence'] = row['sentences'][0]['text'] if row['sentences'] else None
        row['summary_short'] = _summary_short(row['sentences'][0]) if row['sentences'] else None
        original = originals.get(row['rule_id']) or {}
        order_by_line = {line.get('id'): index for index, line in enumerate(
            original.get('definition', {}).get('rule', {}).get('lines') or ())}
        row['line_ids'] = sorted(row['line_ids'], key=lambda line_id: (order_by_line.get(line_id, 10**9), line_id))
        if rota and not row.get('unexplained') and rendered_copies.get(row['rule_id']):
            if dept_people is None:
                dept_people = _department_people(runtime, selected, first, last, zone)
            row['person_bindings'] = _person_bindings_for_rule(
                runtime, original, rendered_copies[row['rule_id']], dept_people, first, last, zone)
        else:
            row['person_bindings'] = {}
    # Safety obligations are easiest to audit first, followed by other Must rules and
    # finally Prefer rules.  This is presentation ordering only; active_rules remains
    # the authority for precedence and applicability.
    rows.sort(key=lambda row: (0 if row['safety'] else 1, 0 if row['level'] == 'mandatory' else 1, order.index(row['rule_id'])))
    return {'workspace_id': workspace['id'], 'who': who if who and who != 'everyone' else None,
            'rules': rows}
