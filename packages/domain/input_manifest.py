"""Versioned semantic currency, projected from the canonical evaluator's snapshot.

Re-resolving the snapshot detects inserted/deleted sources as well as row edits.
Counters and labels are deliberately absent; source identity remains for explanation.
"""
from datetime import date, timedelta
import hashlib
from itertools import chain
import json

from .conditions import (COUNT_BUCKET, _bucket_descriptor, absolute_values, active_rules, multiple_versions,
                         obligation_slot, selector_dependencies, selector_scopes)
from .serialization import json_default
from .time import aware, local_midnight
from packages.contracts.schemas import GENERATION_RUNTIME_OPTIONS, GenerationOptions, safety_rule

FORMAT = 3
QUOTA_ADVICE_VERSION = 2  # Includes live qualifications for projected recurring duties.
# Explicit input fields: adding an evaluator input requires extending this contract.
FIELDS = {
    'organisation': ('id', 'timezone', 'week_start'),
    'department': ('id', 'operating_calendar_id', 'weekend_days'),
    'workspace': ('id', 'department_id', 'starts_on', 'ends_on', 'origin', 'base_publication_id',
                  'replaces_publication_id', 'rule_adjustments', 'target_overrides'),
    'people': ('id', 'active', 'inactive_from', 'tags'),
    'tags': ('id', 'name', 'labels', 'members'),
    'memberships': ('id', 'department_id', 'person_id', 'category_id', 'starts_on', 'ends_on'),
    'eligibilities': ('id', 'department_id', 'person_id', 'service_id', 'starts_on', 'ends_on'),
    'grants': ('id', 'department_id', 'person_id', 'capability_id', 'service_id', 'starts_on', 'ends_on', 'revoked'),
    'rotations': ('id', 'department_id', 'person_id', 'rotation_type_id', 'cohort_id', 'service_id', 'mentor_id',
                  'attachment_link', 'department_available', 'starts_on', 'ends_on'),
    'programme_memberships': ('id', 'department_id', 'person_id', 'programme_id', 'starts_on', 'ends_on', 'external', 'home_programme'),
    'mentorships': ('id', 'department_id', 'person_id', 'mentor_id', 'programme_id', 'starts_on', 'ends_on',
                    'assignment_type_ids', 'service_ids', 'strength'),
    'availability': ('id', 'person_id', 'kind', 'start', 'end', 'counts_as_unavailable', 'retracted'),
    'rotation_leave_availability': ('id', 'person_id', 'kind', 'start', 'end', 'counts_as_unavailable', 'leave_type_id', 'retracted'),
    'closures': ('id', 'location_id', 'start', 'end'),
    'locations': ('id', 'department_id', 'location_type_id', 'parent_id', 'calendar_id', 'capacity', 'tags', 'active', 'starts_on', 'ends_on'),
    'services': ('id', 'department_id', 'mode', 'calendar_id', 'tags', 'active', 'starts_on', 'ends_on'),
    'categories': ('id', 'department_id', 'tags', 'active', 'starts_on', 'ends_on'),
    'capabilities': ('id', 'department_id', 'tags', 'active', 'starts_on', 'ends_on'),
    '_duty_capabilities': ('id', 'department_id', 'active', 'starts_on', 'ends_on'),
    '_duty_categories': ('id', 'department_id', 'active', 'starts_on', 'ends_on'),
    '_duty_programmes': ('id', 'department_id', 'active', 'starts_on', 'ends_on'),
    'location_types': ('id', 'department_id', 'tags', 'active', 'starts_on', 'ends_on'),
    'types': ('id', 'department_id', 'definition', 'draft_safety', 'tags', 'active', 'starts_on', 'ends_on'),
    'operating_calendars': ('id', 'department_id', 'definition', 'active', 'starts_on', 'ends_on'),
    'date_sets': ('id', 'department_id', 'name', 'entries', 'active'),
    'resource_pools': ('id', 'department_id', 'capacity', 'location_id', 'calendar_id', 'active', 'starts_on', 'ends_on'),
    'programmes': ('id', 'department_id', 'tags', 'active', 'starts_on', 'ends_on'),
    'rotation_types': ('id', 'department_id', 'leave_policy', 'tags', 'active', 'starts_on', 'ends_on'),
    'cohorts': ('id', 'department_id', 'programme_id', 'starts_on', 'ends_on', 'tags', 'active'),
    'recurring_series': ('id', 'department_id', 'name', 'description', 'assignment_type_id', 'location_id',
                         'definition', 'active', 'starts_on', 'ends_on'),
    'exceptions': ('id', 'policy_id', 'policy_revision', 'person_id', 'starts_on', 'ends_on', 'status', 'approved_by'),
    'scheduling_facts': ('id', 'department_id', 'kind', 'person_id', 'calendar_entry_id', 'status', 'on',
                         'replaces_id', 'replaces_revision', 'starts_on', 'ends_on', 'data', 'retired_at'),
    'type_lead_ownership': ('id', 'department_id', 'assignment_type_id', 'source_type_revision', 'source_history_id',
                            'source_lead_hash', 'initial_policy_id', 'initial_line_id', 'effective_on'),
    'wishes': ('id', 'person_id', 'first_day', 'last_day', 'kind', 'assignment_type_id', 'limit', 'weekend_start',
               'weekend_days', 'points', 'repeat', 'weight', 'multiplier', 'standing_wish_id'),
}
SHIFT_FIELDS = ('id', 'lineage_id', 'revision', 'workspace_id', 'assignment_type_id', 'type_revision', 'location_id', 'start', 'end', 'cancelled',
                'locked', 'attributes', 'service_ids', 'series_id', 'series_revision', 'series_snapshot', 'occurrence_on',
                'series_modified', 'template_skipped', 'closed', 'usual_assignee_unavailability', 'series_state_frozen')
PARTICIPANT_FIELDS = ('id', 'person_id', 'start', 'end', 'participation', 'overtime', 'fixed', 'supervisor_person_id',
                      'team_lead', 'segments')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=json_default).encode()).hexdigest()


def digest_rows(rows):
    """`digest(rows)` of a long list, one row at a time instead of its whole text at once."""
    value = hashlib.sha256(b'[')
    for index, row in enumerate(rows):
        value.update((',' if index else '').encode() + json.dumps(row, sort_keys=True, separators=(',', ':'),
                                                                 default=json_default).encode())
    value.update(b']')
    return value.hexdigest()


def project(row, fields):
    return {key: row[key] for key in fields if key in row}


# Snapshot fields no check reads: catalogue descriptions and revisions (a duty type's revision is read, so types keep
# theirs) and the write counters of the organisation and departments, which only the manifest's dirty hint reads (its
# token stays in `fingerprint`). tests/test_publication_coverage_projection.py checks `evaluate` ignores them.
CHECK_UNREAD = {
    **dict.fromkeys(('operating_calendars', 'resource_pools', 'categories', 'capabilities', 'location_types',
                     'locations', 'services', 'programmes', 'rotation_types', 'cohorts'), ('description', 'revision')),
    **dict.fromkeys(('departments', '_live_safety_departments'), ('revision', 'catalogue_revision')),
}
CHECK_UNREAD_RECORDS = {'organisation': ('revision', 'input_revision', 'availability_revision'),
                        'department': ('revision', 'catalogue_revision')}


def check_key(data, toolchain_digest):
    """Equal keys give equal `evaluate(data)` results, so a stored check is reused across catalogue bookkeeping edits."""
    def without(row, fields):
        return {key: value for key, value in row.items() if key not in fields}
    keyed = {name: {ident: without(row, CHECK_UNREAD[name]) for ident, row in data[name].items()}
             if isinstance(data[name], dict) else [without(row, CHECK_UNREAD[name]) for row in data[name]]
             for name in CHECK_UNREAD if isinstance(data.get(name), (dict, list))}
    records = {name: without(data[name], fields) for name, fields in CHECK_UNREAD_RECORDS.items()
               if isinstance(data.get(name), dict)}
    rest = {key: value for key, value in data.items() if key not in keyed and key not in records and key != 'input_manifest'}
    # The snapshot's sidecar read store (Fair-share read findings) reaches the check's findings too.
    return digest([toolchain_digest, rest, keyed, records, getattr(data, 'read_quality', None)])


def bound_policy_ids(data, *, include_seed_lines=True):
    """A revision is meaningful when another input refers to that version."""
    bound = {row['policy_id'] for row in data.get('exceptions') or () if row.get('status') == 'approved'}
    if include_seed_lines:
        bound.update(row['policy_id'] for row in data.get('policy_seed_lines') or ())
    for key in ('rule_adjustments', 'target_overrides'):
        bound.update(row['policy_id'] for row in data.get('workspace', {}).get(key) or ())
    for fact in data.get('scheduling_facts') or ():
        body = fact.get('data', fact)
        goal = body.get('goal_ref') if isinstance(body, dict) else None
        if isinstance(goal, dict) and isinstance(goal.get('policy_id'), str):
            bound.add(goal['policy_id'])
    return bound


def policy_input(row, *, keep_revision=False, live=False):
    if live:
        # Preserve the full governance state, including pending and inactive rules.
        value = row.copy()
        value.pop('name', None)
        value.pop('revision', None)
    else:
        value = project(row, ('id', 'department_id', 'starts_on', 'ends_on', 'active', 'definition',
            'template_line', 'count_bucket', '_count_scope', '_quota_full_window', '_protected_interval',
            '_live_zero', '_legacy_own_lines', '_overtime_fact', '_overtime_request', '_overtime_source', '_overtime_dates',
            '_balance_sources', '_balance_people', '_balance_broad'))
        definition = row['definition']
        rule = definition['rule']
        if rule['kind'] == 'block_quota':
            # active_rules has applied the line's scope, dates and settings and
            # split the bounds from the target. Only its identity is still needed.
            if line := row.get('template_line'):
                value['template_line'] = project(line, ('id', 'line', 'slot', 'person_id'))
            # The quota contract accepts integer and floating point encodings.
            value['definition'] = {**definition, 'rule': {**rule, 'amount': float(rule['amount'])}}
            if definition['severity'] == 'mandatory':
                # A default weight is consumed by the advisory copy, never a bound.
                value['definition'].pop('strength', None)
        if quality := row.get('_apply_quality'):
            value['_apply_quality'] = project(quality, ('policy_id', 'policy_revision', 'line_id', 'apply_max_deficit'))
    if keep_revision:
        value['revision'] = row.get('revision', 1)
    return value


def _review_selectors(policies, mandatory, cache):
    """Only applicability and inherited levels feed a mandatory copy from other lines."""
    sources, inherited = {}, set()
    for row in mandatory:
        for scope in (row['definition'].get('scope') or {}, row.get('_count_scope') or {}):
            refs, levels = selector_dependencies(policies, scope.get('conditions'), cache)
            sources.update((ref['key'], ref) for ref in refs if 'key' in ref)
            inherited.update(levels)
    # A plain exclusion only reads applicability. A guarded exclusion or an
    # inherited level also reads the matching number on each of its donors.
    selectors = {key: project(source, ('definition', 'starts_on', 'ends_on')) for key, source in sources.items()}
    for key, number in inherited:
        setting = sources.get(key, {}).get('inherit', {}).get(number)
        if not setting:
            continue
        selectors[key].setdefault('inherit', {})[number] = setting
        for donor in setting['sources']:
            if donor in sources:
                selectors[donor]['tier'] = sources[donor]['tier']
                selectors[donor].setdefault('numbers', {})[number] = sources[donor]['numbers'][number].get('level', 'mandatory')
    return selectors


def catalogue_overlay_input(row, *, include_mandatory):
    """Obligations that must survive when a live catalogue replaces a captured copy."""
    copies = active_rules([row], overrides=False)
    required = [copy for copy in copies
                if (safety_rule(copy['definition']) and not copy.get('_advisory_catalogue_slot'))
                or (include_mandatory and copy['definition']['severity'] == 'mandatory')]
    return [policy_input(copy) for copy in required], _review_selectors(copies, required, {})


def draft_covered_slots(saved, live, *, bound):
    """Compare each mandatory slot with its captured counterpart, retaining its selector dependencies."""
    # Wholly mandatory catalogues need only the ordinary strictest-limit reader.
    # A blank level must still go through the resolver for inheritance.
    rules = [p['definition']['rule'] for p in (saved, live) if p is not None]
    if all(rule['kind'] == 'catalogue' for rule in rules) and all(
            number.get('level', 'mandatory') == 'mandatory' for rule in rules
            for line in rule.get('lines', ()) for number in line.get('numbers', {}).values()):
        return None

    # In the comparison only, use one namespace for a line and its selectors
    # across an approved replacement. The actual live row keeps its provenance.
    def resolved(row):
        if row is None:
            return []
        definition = {**row['definition'], 'merged_ids': [], 'replaces_id': None}
        return active_rules([{**row, 'id': live['id'], 'definition': definition}], overrides=False)

    before, after = resolved(saved), resolved(live)
    if not any(p['definition']['severity'] == 'advisory' for p in chain(before, after)):
        return None
    if (bound or not before or saved['definition'].get('workspace_id') != live['definition'].get('workspace_id')
            or any(line.get('source_bindings') for rule in rules for line in rule.get('lines', ()))):
        return {}
    # A mandatory catalogue envelope can contain only advisory lines. Its
    # current revision may stand in for the capture when every goal, date
    # and selector is unchanged. Catalogue scopes come from the lines.
    if (saved['id'] == live['id'] and rules[0] == rules[1]
            and all(p['definition']['severity'] == 'advisory' for p in before)
            and [policy_input(p) for p in before] == [policy_input(p) for p in after]):
        return None

    def obligations(copies):
        slots, cache = {}, {}
        for copy in copies:
            if copy['definition']['severity'] == 'mandatory':
                slots.setdefault(obligation_slot(copy), []).append(
                    (policy_input(copy), _review_selectors(copies, [copy], cache)))
        return slots

    captured = obligations(before)
    return {slot: True for slot, values in obligations(after).items() if captured.get(slot) == values}


def live_safety_input(data, live, *, review=False):
    # Keep governance even where a stricter captured rule masks a live change.
    policies = sorted(live.get('policies') or (), key=lambda row: (row['id'], row.get('revision', 1)))
    bound = bound_policy_ids(data) | bound_policy_ids(live) | multiple_versions(policies)
    if review:
        # Resolve pending proposals as active but fingerprint their actual status.
        policies = [p for p in policies if p['status'] in ('active', 'proposed')]
        candidates = [p if p['status'] == 'active' and p.get('active', True)
                      else {**p, 'status': 'active', 'active': True} for p in policies]
        copies = active_rules(candidates, overrides=False)
        mandatory = [p for p in copies if p['definition']['severity'] == 'mandatory']
        live = {**live, 'selectors': _review_selectors(copies, mandatory, {})}
        by_version = {}
        for copy in mandatory:
            by_version.setdefault((copy['id'], copy.get('revision', 1)), []).append(policy_input(copy))
    projected = []
    for row in policies:
        value = policy_input(row, keep_revision=row['id'] in bound, live=True)
        if review:
            obligations = by_version.get((row['id'], row.get('revision', 1)))
            if not obligations:
                continue
            definition = row['definition']
            rule = definition['rule']
            if rule['kind'] == 'catalogue':
                value['definition'] = {**definition, 'rule': {**rule, 'lines': obligations}}
            elif rule['kind'] == 'block_quota':
                # Keep parent governance (including overrides), but bind the
                # same resolved obligations as the captured quota.
                governance = {k: v for k, v in definition.items() if k not in ('rule', 'per_person', 'strength')}
                value['definition'] = {**governance, 'obligations': obligations}
        projected.append(value)
    return {**live, 'policies': projected}


def shift_input(row):
    return {**project(row, SHIFT_FIELDS), 'type_snapshot': project(row.get('type_snapshot') or {},
            ('id', 'department_id', 'definition', 'active', 'starts_on', 'ends_on')),
            'participants': sorted((project(p, PARTICIPANT_FIELDS) for p in row['participants']), key=lambda p: p['id'])}


def toolchain(quota_policy_limit):
    from .validation import ENGINE_VERSION
    from .solver_rules import COMPILER_VERSION
    from .score import VERSION as SCORE_VERSION
    from .fairness import VERSION as FAIRNESS_VERSION
    from .quotas import METRIC_VERSION as QUOTA_VERSION
    return {'input_manifest': FORMAT, 'validator': ENGINE_VERSION, 'compiler': COMPILER_VERSION, 'score': SCORE_VERSION,
            'fairness': FAIRNESS_VERSION, 'quota': QUOTA_VERSION, 'quota_policy_limit': quota_policy_limit}


FEASIBILITY_COMPONENTS = ('content', 'mandatory_inputs', 'toolchain')


def feasibility_token(data):
    value = data.get('input_manifest') or manifest(data)
    return feasibility_digest(value['format'], {key: value['components'][key] for key in FEASIBILITY_COMPONENTS})


def feasibility_digest(version, components):
    return digest({'format': version, 'purpose': 'feasibility', **components})


def advice_cache_hint(status):
    """An old full-token cache cannot tell us whether a minimum applies."""
    return {'quota_advice': QUOTA_ADVICE_VERSION} if status in ('draft', 'submitted', 'approved') and QUOTA_ADVICE_VERSION else {}


def live_safety_scope_inputs(data, *, departments=None, people=None):
    """Project the same live selector definitions for manifests and raw checkpoint callers."""
    from .conditions import with_tags

    current = data.get('_current_safety_scope_inputs') or {}
    inputs = {}
    for kind, rows in current.items():
        if kind not in FIELDS:
            continue
        fields = ('id', 'department_id', 'active', 'entries') if kind == 'date_sets' else FIELDS[kind]
        default = None if kind == 'date_sets' else (data.get('workspace') or {}).get('department_id')
        inputs[kind] = {ident: project(row, fields) for ident, row in (rows or {}).items()
                        if departments is None or row.get('department_id', default) in departments}
    if days := current.get('_working_days'):
        inputs['_working_days'] = {key: value for key, value in days.items() if key != 'moved'}
    if '_safety_person_tags' in current:
        held = with_tags({'tags': current.get('tags'), 'people': current['_safety_person_tags']})['people']
        inputs['_safety_person_tags'] = {pid: sorted({name.lower() for name in row.get('tags') or ()})
                                         for pid, row in held.items() if row.get('tags') and (people is None or pid in people)}
    return inputs


def quota_advice_inputs(data, active=None):
    """One projection for full fingerprints and both checkpoint formats, including raw fact sources."""
    from .conditions import resolved_rule_context
    from .quotas import mandatory_minimum, workspace_quotas

    period = data.get('workspace') or {}
    if not period.get('starts_on') or not advice_cache_hint(period.get('status', 'draft')):
        return None, {}, {}
    # The manifest's active copies can still name tags. Bind facts and expand the original
    # catalogue lines before deriving series selectors, in the same order as cold preparation.
    if active is None or data.get('recurring_series') and (
            data.get('tags') or (data.get('_current_safety_scope_inputs') or {}).get('tags')):
        active = resolved_rule_context(data)['policies']
    minima = [p for p in workspace_quotas(period, active) if mandatory_minimum(p)
              and _within(p, period['starts_on'], period['ends_on'])]
    if not minima:
        return None, {}, {}
    changes, skills = series_write_inputs(data, minima)
    return QUOTA_ADVICE_VERSION, changes, skills


def series_write_inputs(data, minima):
    """Only changes affecting proposed occurrences belong to advice currency."""
    from .finding_causes import FindingCauses
    from .validation import ancestor_ids, service_scope_matches

    workspace = data['workspace']
    changed = data.get('_series_write_types') or {}
    if workspace.get('base_publication_id'):
        return {}, {}
    # Use the extension selector without expanding dates or consulting solver choices.
    candidates = [s for s in data.get('recurring_series', ()) if s['department_id'] == workspace['department_id']
                  and s['assignment_type_id'] in data['types'] and s['active'] and s.get('ends_on')]
    if not candidates:
        return {}, {}
    relevant = set()
    for policy in minima:
        data.get('_check_budget', lambda: None)()
        rule = policy['definition']['rule']
        last = min(workspace['ends_on'], rule.get('ends_on') or workspace['ends_on'],
                   policy.get('ends_on') or workspace['ends_on'])
        defaults = FindingCauses.series_defaults(policy)
        for series in candidates:
            ident = series['assignment_type_id']
            if (ident in relevant or series['ends_on'] >= last
                    or defaults['assignment_type_ids'] and ident not in defaults['assignment_type_ids']
                    or not service_scope_matches(defaults, series['definition'])
                    or defaults['location_ids'] and defaults['location_ids'].isdisjoint(
                        ancestor_ids(data, series['location_id']))):
                continue
            relevant.add(ident)

    def semantics(row):
        definition = row['definition']
        return {**{k: v for k, v in definition.items() if k not in ('colour', 'fields')},
                'fields': [{k: v for k, v in field.items() if k != 'label'} for field in definition.get('fields', ())]}

    changes, definitions = {}, []
    for ident in relevant:
        captured = data['types'][ident]
        row = changed.get(ident, captured)
        if row is None:
            changes[ident] = None
            continue
        definitions.append(row['definition'])
        if ident in changed:
            current = semantics(row)
            if current != semantics(captured):
                changes[ident] = current
    # A proposed duty can be the only use of a granted skill. Its expiry affects the
    # recommended extension, never the feasibility or approval of the existing rota.
    granted = {g['capability_id'] for g in data.get('grants', ()) if not g.get('revoked')
               and g['department_id'] == workspace['department_id']
               and _within(g, workspace['starts_on'], workspace['ends_on'])}
    authority = data.get('_duty_capabilities', data.get('capabilities', {}))
    skills = {ident: project(authority[ident], FIELDS['_duty_capabilities']) if ident in authority else None
              for ident in skill_dependencies(definitions, granted)}
    return changes, skills


def generation_input(value):
    return GenerationOptions.model_validate(value or {}).model_dump(mode='json', exclude=GENERATION_RUNTIME_OPTIONS)


def skill_dependencies(inputs, granted):
    """Skills used by duty requirements or condition selectors, including presence checks."""
    if not granted:
        return granted
    named = set()

    def uses_any(node):
        if isinstance(node, list):
            return any(uses_any(item) for item in node)
        if not isinstance(node, dict):
            return False
        if node.get('field') == 'capability_ids':
            values = absolute_values(node)
            if values is None or node.get('op') in {'empty', 'not_empty'}:
                return True
            named.update(values)
        if node.get('field') == COUNT_BUCKET:
            return any(uses_any(_bucket_descriptor(value)[0]) for value in absolute_values(node) or ())
        named.update(node.get('capability_ids') or ())
        if skill := node.get('capability_id'):
            named.add(skill)
        return any(uses_any(value) for value in node.values())

    return granted if any(uses_any(value) for value in inputs) else named & granted


def required_programmes(data, shifts, people=None):
    """The programmes that decide who can work these duties: those their duty types ask for, of the people who hold them."""
    from .validation import _effective_type_definition_view
    if not (held := {row['programme_id'] for row in data.get('programme_memberships', ()) if people is None or row['person_id'] in people}):
        return set()
    named, department = set(), data.get('department') or {}
    wide = any((department.get(key) or {}).get('programme_required_category_ids') for key in ('generation_defaults', 'display_settings'))
    if wide or department.get('programme_required_category_ids'):
        return held
    for shift in shifts:
        definition = _effective_type_definition_view(data, shift)
        ids = [*(definition.get('required_programme_ids') or ()), *(shift.get('required_programme_ids') or ())]
        if not ids and (definition.get('programme_required') or shift.get('programme_required')
                        or (definition.get('supervision') or {}).get('programme_required')):
            return held
        named.update(ids)
    return held & named


def duty_authority_changes(data):
    """Private duty validity that differs from the public definitions already in a checkpoint key."""
    from .conditions import resolved_rule_context
    from .validation import duty_places, effective_type_definition, inactive

    def changes(kind, ids):
        key = '_duty_' + kind
        if key not in data:
            return {}
        public, current = data.get(kind, {}), data[key]
        def validity(rows, ident):
            return project(rows[ident], FIELDS[key]) if ident in rows else None
        return {ident: value for ident in ids if (value := validity(current, ident)) != validity(public, ident)}

    ranks = changes('categories', {m['category_id'] for m in data.get('memberships', ())})
    skills = changes('capabilities', {g['capability_id'] for g in data.get('grants', ()) if not g.get('revoked')})
    if skills:
        # A held skill unused by any duty or rule cannot change the model. Proposed
        # occurrences have their own projection in series_write_inputs.
        shifts = [s for s in data.get('shifts', ()) if not inactive(s)]
        if all(isinstance((s.get('type_snapshot') or {}).get('definition'), dict) for s in shifts):
            used = skill_dependencies(chain(
                (effective_type_definition(data, s) for s in shifts),
                resolved_rule_context(data)['policies'],
                (data.get('applied_planning_population'), data.get('generation_options')),
            ), skills.keys())
            skills = {ident: skills[ident] for ident in used}
    programmes = changes('programmes', {row['programme_id'] for row in data.get('programme_memberships', ())})
    if programmes:
        used = required_programmes(data, [s for s in data.get('shifts', ()) if not inactive(s)])
        programmes = {ident: value for ident, value in programmes.items() if ident in used}
    return {kind: rows for kind, rows in (('categories', ranks), ('capabilities', skills), ('programmes', programmes),
                                      ('places', duty_places(data, [s for s in data.get('shifts', ()) if not inactive(s)]))) if rows}


def _within(row, first, last):
    return (not row.get('starts_on') or str(row['starts_on']) < last) and (not row.get('ends_on') or str(row['ends_on']) > first)


def selected_population(data):
    """The manifest's selection window, departments and people: members in the window and everyone on a duty."""
    period, zone = data['workspace'], data['organisation']['timezone']
    lo = local_midnight(date.fromisoformat(str(period['starts_on'])), zone) - timedelta(days=32)
    hi = local_midnight(date.fromisoformat(str(period['ends_on'])), zone) + timedelta(days=32)
    if data.get('quota_context'):
        lo, hi = aware(data['quota_context']['start']), aware(data['quota_context']['end'])
    first, last = lo.date().isoformat(), hi.date().isoformat()
    departments = {period['department_id']}
    departments.update(data['types'][s['assignment_type_id']]['department_id'] for s in data['shifts'])
    people = {r['person_id'] for r in data['memberships'] if r['department_id'] in departments and _within(r, first, last)}
    people.update(p['person_id'] for s in data['shifts'] for p in s['participants'])
    return lo, hi, departments, people


def manifest(data, *, content_revision=None, include_sources=True, include_review=False):
    from .validation import duty_places, effective_type_definition, inactive, location_authorities, place_capacity_inputs

    period = data['workspace']
    focus = set(data['focus_ids'])
    lo, hi, departments, people = selected_population(data)
    # Fairness leave accounting can extend the objective horizon for the selected population.
    lo = min([lo, *[aware(r['start']) for r in data.get('rotation_leave_availability', []) if r['person_id'] in people]])
    first, last = lo.date().isoformat(), hi.date().isoformat()
    def dated(row):
        return _within(row, first, last)
    active_policies = active_rules(data['policies'], context=data)
    policies = [row for row in active_policies
                if row['department_id'] in departments and dated(row)]
    active_shifts = [row for row in data['shifts'] if not inactive(row)]
    granted = {row['capability_id'] for row in data.get('grants', ())
               if row['person_id'] in people and row.get('department_id', period['department_id']) in departments
               and dated(row) and not row.get('revoked')}
    selector_cache = {}

    def policy_skill_inputs(mandatory):
        scopes = []
        for row in policies:
            definition = row['definition']
            if (definition['severity'] == 'mandatory') != mandatory:
                continue
            yield definition
            scopes.append(definition['scope'])
            if '_count_scope' in row:
                scopes.append(row['_count_scope'])
        yield from selector_scopes(active_policies, scopes, selector_cache)

    # Rule review binds duty requirements and mandatory selectors. Full checks also bind advisory selectors.
    # An incomplete issued definition cannot establish that any granted skill is irrelevant.
    mandatory_skill_ids = granted
    issued_snapshots = (row.get('type_snapshot') for row in active_shifts)
    if granted and all(isinstance(snapshot, dict) and isinstance(snapshot.get('definition'), dict)
                       for snapshot in issued_snapshots):
        mandatory_skill_ids = skill_dependencies(chain(
            (effective_type_definition(data, row) for row in active_shifts),
            policy_skill_inputs(mandatory=True),
            (data.get('applied_planning_population'),),
        ), granted)
    advisory_skill_ids = skill_dependencies(chain(
        policy_skill_inputs(mandatory=False),
        (data.get('generation_options'),),
    ), granted - mandatory_skill_ids)
    skill_ids = mandatory_skill_ids | advisory_skill_ids
    duty_authority = {
        '_duty_categories': {row['category_id'] for row in data['memberships']
                             if row['person_id'] in people and row['department_id'] in departments and dated(row)},
        'capabilities': skill_ids,
        '_duty_capabilities': skill_ids,
        '_duty_programmes': required_programmes(data, active_shifts, people),
    }
    sources, components = {}, {'content': {}, 'mandatory_inputs': {}, 'objective_inputs': {}, 'toolchain': {}}
    def add(group, kind, key, value, source=None):
        source_key = kind + ':' + str(key)
        token = digest(value)
        components[group][source_key] = token
        if not include_sources:
            return
        row = source if source is not None else (value if isinstance(value, dict) else {})
        sources[source_key] = entry = {'kind': kind, 'id': str(key), 'source_id': str(row.get('standing_wish_id') or row.get('pattern_id') or row.get('event_occurrence_id') or row.get('id', key)), 'hash': token,
            **{k: row[k] for k in ('person_id', 'first_day', 'last_day', 'starts_on', 'ends_on', 'start', 'end', 'kind', 'created_by') if k in row}}
        entry['kind'] = kind
        # The same explicit projection owns semantic currency and sanitized before/after values.
        entry['facts'] = value if isinstance(value, dict) else {'value': value}
        if kind == 'rule_lines':
            entry['source_kind'] = 'policies'
        if row.get('pattern_id'):
            entry['source_kind'] = 'availability_patterns'
        if row.get('event_occurrence_id'):
            entry['source_kind'] = 'event_occurrences'
        if kind == 'wishes':
            entry['wish_kind'] = row.get('kind')
    for kind in ('organisation', 'department'):
        facts = project(data[kind], FIELDS[kind])
        # An explicit calendar owns working days; weekends are quota inputs only for the fallback.
        if kind == 'department' and data[kind].get('operating_calendar_id') is not None:
            facts.pop('weekend_days', None)
        add('mandatory_inputs', kind, data[kind]['id'], facts)
    add('content', 'workspace', period['id'], {**project(period, FIELDS['workspace']),
        'content_revision': period['content_revision'] if content_revision is None else content_revision})
    for row in data['shifts']:
        add('content' if row['id'] in focus else 'mandatory_inputs', 'shifts', row['id'], shift_input(row), row)
    if 'staffing_role_bindings' in data:
        # Currency needs the role facts; a user-facing change explanation only needs their source.
        roles = {pid: rows for pid, rows in data['staffing_role_bindings'].items() if pid in people}
        add('mandatory_inputs', 'staffing_roles', period['department_id'], {'digest': digest(roles)})
    for kind, fields in FIELDS.items():
        if kind in ('organisation', 'department', 'workspace'):
            continue
        rows = data.get(kind, {})
        rows = rows.values() if isinstance(rows, dict) else rows
        for row in rows:
            if kind == 'people' and row['id'] not in people or row.get('person_id') and row['person_id'] not in people:
                continue
            if row.get('department_id') and row['department_id'] not in departments or not dated(row):
                continue
            if kind in duty_authority and row['id'] not in duty_authority[kind]:
                continue
            if kind == 'closures' and not (aware(row['start']) < hi and aware(row['end']) > lo):
                continue
            if kind == 'exceptions' and row.get('status') != 'approved':
                continue
            objective = kind == 'wishes' or (kind in ('capabilities', '_duty_capabilities') and row['id'] in advisory_skill_ids)
            add('objective_inputs' if objective else 'mandatory_inputs', kind, row['id'], project(row, fields), row)
    # An effective parent capacity can bind outside the ordinary catalogue date window.
    capacity = place_capacity_inputs(data, data['shifts'])
    own_capacity = {ident: row for ident, row in capacity['duties'].items() if ident in focus}
    if own_capacity:
        add('content', 'place_capacity', 'own_duties', own_capacity)
    if capacity['limits']:
        external_capacity = {ident: row for ident, row in capacity['duties'].items() if ident not in focus}
        add('mandatory_inputs', 'place_capacity', 'place_capacity',
            {'duties': external_capacity, 'limits': capacity['limits']})
    if places := duty_places(data, [row for row in active_shifts if row['id'] in focus]):
        add('mandatory_inputs', 'duty_places', period['department_id'], {'digest': digest(places)})
    if '_current_locations' in data:
        fields = ('id', 'parent_id', 'active', 'starts_on', 'ends_on')
        for location in sorted({row['location_id'] for row in active_shifts if row['id'] in focus}):
            chains = [[project(row, fields) for row in chain] for chain in location_authorities(data, location)]
            add('mandatory_inputs', 'location_authority', location, {'chains': chains})
    # The resolver owns catalogue lines, precedence and safety; do not hash retired parent blobs.
    registries = set()
    versioned = multiple_versions(active_policies)
    bound_ids = bound_policy_ids(data) | versioned
    for row in policies:
        value = policy_input(row, keep_revision=row['id'] in bound_ids)
        line = row.get('template_line') or {}
        if bound := row.get('_lead_count_sources', {}).get(line.get('id'), {}).get(line.get('slot')):
            value['lead_count_source'] = bound
        key = row['id'] + ':' + digest([line.get('id', line.get('line')), line.get('slot'),
            row['definition']['rule']['kind'], row['definition']['rule'].get('comparison'), row['definition']['severity']])
        if row['id'] in versioned:
            # Concurrent versions can share a line and slot. Neither may overwrite the other.
            key += ':' + str(row.get('revision', 1))
        registry = row.get('_catalogue_sources')
        if registry is not None and id(registry) not in registries:
            registries.add(id(registry))
            for source_id, source in registry.items():
                if dated(source):
                    add('mandatory_inputs', 'rule_lines', source_id, source, {**source, 'id': row['id']})
        mandatory = row['definition']['severity'] == 'mandatory'
        add('mandatory_inputs' if mandatory else 'objective_inputs', 'policies', key, value, row)
    if data.get('applied_planning_population') is not None:
        add('mandatory_inputs', 'applied_planning_population', period['id'], data['applied_planning_population'])
    if context := data.get('context_draft'):
        add('mandatory_inputs', 'context_draft', context['id'], context)
    for key in ('quota_context', 'score_baseline'):
        add('mandatory_inputs', key, key, data.get(key))
    # Draft safety evaluation keeps non-safety inputs frozen, but any approved
    # live rule/exception/grant/leave change invalidates checks bound to it.
    live = data.get('_live_safety_staleness')
    if live is not None:
        add('mandatory_inputs', 'live_safety', 'live_safety', live_safety_input(data, live))
    version, prospective, skills = quota_advice_inputs(data, active_policies)
    if version:
        add('objective_inputs', 'quota_advice', period['department_id'], version)
    if prospective:
        add('objective_inputs', 'series_write_types', period['department_id'], {'digest': digest(prospective)})
    if skills:
        add('objective_inputs', 'series_skills', period['department_id'], {'digest': digest(skills)})
    if data.get('_current_safety_scope_inputs'):
        scope_inputs = live_safety_scope_inputs(data, departments=departments, people=people)
        scope_skills = scope_inputs.pop('capabilities', {})
        mandatory_skills = {ident: row for ident, row in scope_skills.items() if ident in mandatory_skill_ids}
        if mandatory_skills:
            scope_inputs['capabilities'] = mandatory_skills
        advisory_skills = {ident: row for ident, row in scope_skills.items() if ident in advisory_skill_ids}
        if advisory_skills:
            add('objective_inputs', 'live_advisory_skills', period['department_id'], {'digest': digest(advisory_skills)})
        add('mandatory_inputs', 'live_safety_scope', period['department_id'], {'digest': digest(scope_inputs)})
    for key, row in data.get('date_sets', {}).items():
        if row.get('department_id') in departments:
            add('mandatory_inputs', 'date_sets', key, project(row, ('id', 'department_id', 'active', 'entries')), row)
    for key in ('fairness_history', 'fairness_strengths', 'fairness_semantics', 'fairness_history_start', 'score_context'):
        add('objective_inputs', key, key, data.get(key))
    if observations := data.get('_overtime_observations'):
        add('objective_inputs', 'overtime_observations', period['department_id'], {'digest': digest(observations)})
    add('objective_inputs', 'generation_options', 'generation_options', generation_input(data.get('generation_options')),
        {'id': period['department_id']})
    components['toolchain'] = toolchain(data.get('quota_policy_limit'))
    hashes = {key: digest(value) for key, value in components.items()}
    dirty_hint = {**advice_cache_hint(period.get('status')),
                  'input_revision': data['organisation'].get('input_revision'),
                  'availability_revision': data['organisation'].get('availability_revision'),
                  'content_revision': period['content_revision'] if content_revision is None else content_revision,
                  'baseline': [(data.get('baseline') or {}).get('id'),
                               (data.get('baseline') or {}).get('snapshot_hash')
                               or (data.get('baseline') or {}).get('hash')]}
    if context:
        dirty_hint['context_draft'] = context
    if basis := data.get('_draft_policy_basis'):
        dirty_hint['draft_policy_basis'] = basis
    if data.get('_live_safety_departments') is not None:
        dirty_hint['department_revisions'] = sorted(
            [row.get('id'), row.get('revision'), row.get('catalogue_revision')]
            for row in data['_live_safety_departments'])
    base = {'format': FORMAT, 'components': hashes, 'token': digest({'format': FORMAT, **hashes}),
            'dirty_hint': dirty_hint,
            'sources': sources, 'selection': {'workspace_id': period['id'], 'start': lo.isoformat(), 'end': hi.isoformat(),
                                            'department_ids': sorted(departments), 'person_ids': sorted(people)}}
    if include_review:
        # Preserve full check and generation fingerprints for recorded evidence.
        # Review binds catalogue applicability for mandatory copies and live
        # obligations masked by stricter captured rules.
        review_inputs = {key: value for key, value in components['mandatory_inputs'].items()
                         if not key.startswith('rule_lines:')}
        mandatory = (row for row in policies if row['definition']['severity'] == 'mandatory')
        review_inputs['selectors'] = digest(_review_selectors(active_policies, mandatory, selector_cache))
        if live is not None:
            review_inputs['live_safety:live_safety'] = digest(live_safety_input(data, live, review=True))
        base['review_token'] = digest({'purpose': 'rota_review', 'content': hashes['content'],
                                       'mandatory_inputs': digest(review_inputs), 'toolchain': hashes['toolchain']})
    return bind_generation_admission(base, data)


def bind_generation_admission(base, data):
    """Bind the group run while preserving the draft manifest used by checks."""
    if 'planning_population' not in data or not base:
        return base
    admission = project(data, ('planning_group_versions', 'planning_context', 'planning_population',
                               'generation_scope', 'lookahead'))
    components = {**base['components'], 'generation_admission': digest(admission)}
    return {**base, 'components': components, 'token': digest({'format': base['format'], **components})}
