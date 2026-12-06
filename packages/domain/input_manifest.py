"""Versioned semantic currency, projected from the canonical evaluator's snapshot.

Re-resolving the snapshot detects inserted/deleted sources as well as row edits.
Counters and labels are deliberately absent; source identity remains for explanation.
"""
from datetime import date, timedelta
import hashlib
from itertools import chain
import json

from .conditions import COUNT_BUCKET, _bucket_descriptor, absolute_values, active_rules, selector_scopes
from .serialization import json_default
from .time import aware, local_midnight
from packages.contracts.schemas import GENERATION_RUNTIME_OPTIONS, GenerationOptions

FORMAT = 2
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


def project(row, fields):
    return {key: row[key] for key in fields if key in row}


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


def feasibility_token(data):
    value = data.get('input_manifest') or manifest(data)
    return digest({'format': value['format'], 'purpose': 'feasibility',
                   **{key: value['components'][key] for key in ('content', 'mandatory_inputs', 'toolchain')}})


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


def manifest(data, *, content_revision=None, include_sources=True, include_review=False):
    from .validation import effective_type_definition, inactive, location_authorities, place_capacity_inputs

    period, zone = data['workspace'], data['organisation']['timezone']
    focus = set(data['focus_ids'])
    lo = local_midnight(date.fromisoformat(str(period['starts_on'])), zone) - timedelta(days=32)
    hi = local_midnight(date.fromisoformat(str(period['ends_on'])), zone) + timedelta(days=32)
    if data.get('quota_context'):
        lo, hi = aware(data['quota_context']['start']), aware(data['quota_context']['end'])
    first, last = lo.date().isoformat(), hi.date().isoformat()
    def dated(row):
        return (not row.get('starts_on') or str(row['starts_on']) < last) and (
            not row.get('ends_on') or str(row['ends_on']) > first)
    departments = {period['department_id']}
    departments.update(data['types'][s['assignment_type_id']]['department_id'] for s in data['shifts'])
    people = {r['person_id'] for r in data['memberships'] if r['department_id'] in departments and dated(r)}
    people.update(p['person_id'] for s in data['shifts'] for p in s['participants'])
    # Fairness leave accounting can extend the objective horizon for the selected population.
    lo = min([lo, *[aware(r['start']) for r in data.get('rotation_leave_availability', []) if r['person_id'] in people]])
    first = lo.date().isoformat()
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
    if '_current_locations' in data:
        fields = ('id', 'parent_id', 'active', 'starts_on', 'ends_on')
        for location in sorted({row['location_id'] for row in active_shifts if row['id'] in focus}):
            chains = [[project(row, fields) for row in chain] for chain in location_authorities(data, location)]
            add('mandatory_inputs', 'location_authority', location, {'chains': chains})
    # The resolver owns catalogue lines, precedence and safety; do not hash retired parent blobs.
    registries, mandatory_registries = set(), {}
    bound_exceptions = {e['policy_id'] for e in data.get('exceptions', []) if e.get('status') == 'approved'}
    for row in policies:
        value = project(row, ('id', 'revision', 'department_id', 'starts_on', 'ends_on', 'active', 'definition',
            'template_line', 'count_bucket', '_count_scope', '_quota_full_window', '_protected_interval',
            '_live_zero', '_legacy_own_lines', '_overtime_fact', '_overtime_request', '_overtime_source', '_overtime_dates',
            '_balance_sources', '_balance_people', '_balance_broad'))
        if row['id'] in bound_exceptions:
            value['exception_binding_revision'] = row.get('revision')
        line = row.get('template_line') or {}
        if bound := row.get('_lead_count_sources', {}).get(line.get('id'), {}).get(line.get('slot')):
            value['lead_count_source'] = bound
        key = row['id'] + ':' + digest([line.get('id', line.get('line')), line.get('slot'),
            row['definition']['rule']['kind'], row['definition']['rule'].get('comparison'), row['definition']['severity']])
        registry = row.get('_catalogue_sources')
        if registry is not None and id(registry) not in registries:
            registries.add(id(registry))
            for source_id, source in registry.items():
                if dated(source):
                    add('mandatory_inputs', 'rule_lines', source_id, source, {**source, 'id': row['id']})
        mandatory = row['definition']['severity'] == 'mandatory'
        if include_review and mandatory and registry is not None:
            mandatory_registries[id(registry)] = registry
        add('mandatory_inputs' if mandatory else 'objective_inputs', 'policies', key, value, row)
    if data.get('applied_planning_population') is not None:
        add('mandatory_inputs', 'applied_planning_population', period['id'], data['applied_planning_population'])
    if context := data.get('context_draft'):
        add('mandatory_inputs', 'context_draft', context['id'], context)
    for key in ('quota_context', 'score_baseline'):
        add('mandatory_inputs', key, key, data.get(key))
    # Draft safety evaluation keeps non-safety inputs frozen, but any approved
    # live rule/exception/grant/leave change invalidates checks bound to it.
    if data.get('_live_safety_staleness') is not None:
        add('mandatory_inputs', 'live_safety', 'live_safety', data['_live_safety_staleness'])
    if current := data.get('_current_safety_scope_inputs'):
        scope_inputs = {kind: {ident: project(row, FIELDS[kind]) for ident, row in rows.items()
                               if row.get('department_id', period['department_id']) in departments}
                        for kind, rows in current.items() if kind in FIELDS}
        scope_skills = scope_inputs.pop('capabilities', {})
        mandatory_skills = {ident: row for ident, row in scope_skills.items() if ident in mandatory_skill_ids}
        if mandatory_skills:
            scope_inputs['capabilities'] = mandatory_skills
        advisory_skills = {ident: row for ident, row in scope_skills.items() if ident in advisory_skill_ids}
        if advisory_skills:
            add('objective_inputs', 'live_advisory_skills', period['department_id'], {'digest': digest(advisory_skills)})
        if 'date_sets' in current:
            scope_inputs['date_sets'] = {ident: project(row, ('id', 'department_id', 'active', 'entries'))
                for ident, row in current['date_sets'].items() if row.get('department_id') in departments}
        add('mandatory_inputs', 'live_safety_scope', period['department_id'], {'digest': digest(scope_inputs)})
    for key, row in data.get('date_sets', {}).items():
        if row.get('department_id') in departments:
            add('mandatory_inputs', 'date_sets', key, project(row, ('id', 'department_id', 'active', 'entries')), row)
    for key in ('fairness_history', 'fairness_strengths', 'fairness_semantics', 'fairness_history_start', 'score_context'):
        add('objective_inputs', key, key, data.get(key))
    add('objective_inputs', 'generation_options', 'generation_options', generation_input(data.get('generation_options')),
        {'id': period['department_id']})
    components['toolchain'] = toolchain(data.get('quota_policy_limit'))
    hashes = {key: digest(value) for key, value in components.items()}
    dirty_hint = {'input_revision': data['organisation'].get('input_revision'),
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
        mandatory_lines = {f'rule_lines:{key}' for registry in mandatory_registries.values() for key in registry}
        review_inputs = {key: value for key, value in components['mandatory_inputs'].items()
                         if not key.startswith('rule_lines:') or key in mandatory_lines}
        if live := data.get('_live_safety_staleness'):
            live_policies = [row for row in (live.get('policies') or ()) if row['status'] in ('active', 'proposed')]
            # A pending mandatory proposal also changes review evidence. Resolve severity
            # as if each source were active, while hashing its actual governance state.
            candidates = [row if row['status'] == 'active' and row.get('active', True)
                          else {**row, 'status': 'active', 'active': True} for row in live_policies]
            mandatory_ids = {row['id'] for row in active_rules(candidates, overrides=False)
                             if row['definition']['severity'] == 'mandatory'}
            review_inputs['live_safety:live_safety'] = digest({**live, 'policies': [
                row for row in live_policies if row['id'] in mandatory_ids]})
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
