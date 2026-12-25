"""One valid request per command kind, with the role, target and revision that make it succeed (Refs #109).

Each case prepares synthetic records in the seeded department and returns the request to send.
tests/test_api_command_sweep_*.py refuses that same request for everyone who may not make it, then
sends it as its rightful actor. The cases up to the last banner follow tests/undo_cases.py (pull request 4017)."""
from dataclasses import dataclass, field
from datetime import timedelta
from json import dumps
from types import SimpleNamespace
import uuid

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from scripts.system_command import LEGACY_PREFIX
from .api_reviewed_roles import OPERATOR
from .governance_support import identity, route

DATA_KEY_ATTR = f"{LEGACY_PREFIX}_data_key"  # the settings field still has its old name

REASON = 'Synthetic change to take back'
CASES = {}


@dataclass
class Change:
    role: str
    payload: dict
    row: dict = field(default_factory=dict)  # the record it targets, with the revision it was read at
    fingerprint: str | None = None
    allowed: frozenset | None = None  # the roles this payload admits, where they differ from the kind's own
    patches: tuple = ()  # (module, name, replacement) for a remote service the command would call
    environ: dict = field(default_factory=dict)  # deployment secrets it reads
    stale: dict = field(default_factory=dict)  # what names another revision, for a request that carries none itself
    # table -> ids the other organisation could send in the same request, where not just any of its records would do
    stand_ins: dict = field(default_factory=dict)

    @property
    def target(self):
        return self.row.get('id')

    @property
    def revision(self):
        return self.row.get('revision')


def case(*kinds):
    def register(build):
        for kind in kinds:
            assert kind not in CASES, kind
            CASES[kind] = build
        return build
    return register


def at(day, clock='08:00'):
    return f'2026-10-{day:02d}T{clock}:00+02:00'


def bare(revision):
    """A command bound to a revision that names its record in the payload."""
    return {'revision': revision}


# ---- Draft rotas: every edit is one server change set ----

def draft(h, people=None):
    created = h.shift(h.workspace(), people=people)
    shift, = h.detail(created['workspace'])['shifts']
    return created['workspace'], shift


def on_draft(workspace, **payload):
    return Change('coordinator', {'workspace_id': workspace['id'], 'reason': REASON, **payload}, bare(workspace['revision']))


@case('shift.create')
def _(h, kind):
    workspace = h.workspace()
    return Change('coordinator', {'workspace_id': workspace['id'], 'assignment_type_id': h.seed['type'],
        'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]], 'start': at(4), 'end': at(4, '12:00'),
        'participants': [{'person_id': h.seed['people'][0], 'start': at(4), 'end': at(4, '12:00')}], 'attributes': {}},
        bare(workspace['revision']))


@case('shift.update')
def _(h, kind):
    workspace, shift = draft(h)
    value = {key: shift[key] for key in s.ShiftInput.model_fields if key in shift}
    value['participants'] = [{'person_id': h.seed['people'][1], 'start': shift['start'], 'end': shift['end']}]
    return Change('coordinator', {**value, 'workspace_id': workspace['id'], 'shift_id': shift['id']},
                  bare(workspace['revision']))


@case('shift.action')
def _(h, kind):
    workspace, shift = draft(h)
    return on_draft(workspace, shift_ids=[shift['id']], action='cancel')


@case('shift.copy')
def _(h, kind):
    workspace, shift = draft(h)
    return on_draft(workspace, shift_ids=[shift['id']], offset_days=1)


@case('issues.resolve')
def _(h, kind):
    from .test_resolve_issues import _build_leave_rota, issues
    from apps.api.services.issues import issue_key
    workspace = _build_leave_rota(h)
    return on_draft(workspace, action='unassign', keys=[issue_key(row) for row in issues(h, workspace, 'UNAVAILABLE')])


def two_sessions(h, second):
    workspace, _ = draft(h)
    workspace = h.shift(workspace, at(5), at(5, '12:00'), people=second)['workspace']
    return workspace, h.detail(workspace)['shifts']


@case('draft.swap')
def _(h, kind):
    workspace, (first, second) = two_sessions(h, [h.seed['people'][1]])
    return on_draft(workspace, first_assignment_id=first['participants'][0]['id'],
                    second_assignment_id=second['participants'][0]['id'])


@case('draft.move')
def _(h, kind):
    workspace, (first, second) = two_sessions(h, [])
    return on_draft(workspace, assignment_id=first['participants'][0]['id'], target_shift_id=second['id'])


@case('generation.apply')
def _(h, kind):
    from .test_generation_apply_scale import completed_proposal
    workspace, shift = draft(h, people=[])
    job = completed_proposal(h, workspace, [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}])
    return on_draft(h.detail(workspace)['workspace'], job_id=job['id'])


def on_rota(workspace, **payload):
    return Change('coordinator', {'reason': REASON, **payload}, workspace)


@case('workspace.target_override')
def _(h, kind):
    from .test_block_quotas import quota
    policy = quota(h, scope={}, comparison='target', severity='advisory', amount=16, prorate_department_days=True)
    return on_rota(draft(h)[0], policy_id=policy['id'], person_id=h.seed['people'][1], amount=6)


@case('workspace.rule_adjust')
def _(h, kind):
    policy = h.policy({'kind': 'max_hours', 'hours': 12, 'window_days': 7})
    return on_rota(h.workspace(), policy_id=policy['id'], mode='off')


def department_changes(h):
    from .test_draft_config_items import read, row, two_department_changes
    workspace, _, item = two_department_changes(h)
    preview = read(h, workspace)
    return workspace, item, preview, row(preview, item)['comparison_hash']


@case('workspace.input.use_default', 'workspace.input.keep')
def _(h, kind):
    workspace, item, _, token = department_changes(h)
    return on_rota(workspace, items=[item], comparison_hash=token)


@case('workspace.input.use_all_defaults')
def _(h, kind):
    workspace, _, preview, _ = department_changes(h)
    return on_rota(workspace, baseline_hash=preview['baseline_hash'], comparison_hash=preview['comparison_hash'])


@case('workspace.resolve_overlap')
def _(h, kind):
    h.publish(draft(h)[0])
    return on_rota(h.workspace('Synthetic overlapping draft', '2026-10-08', '2026-10-15'), choice='start_after')


@case('workspace.context')
def _(h, kind):
    earlier = h.shift(h.workspace('Synthetic earlier draft'))['workspace']
    return on_rota(h.workspace('Synthetic later draft', '2026-10-11', '2026-10-18'), context_draft_id=earlier['id'])


@case('workspace.redo')
def _(h, kind):
    return on_rota(h.lifecycle(draft(h)[0], 'undo')['workspace'])


@case('workspace.archive', 'workspace.delete_draft')
def _(h, kind):
    return on_rota(h.workspace())


@case('workspace.worked')
def _(h, kind):
    published = h.publish(draft(h)[0])['workspace']
    return on_rota(h.lifecycle(h.detail(published)['workspace'], 'archive')['workspace'], worked=False)


def series(h):
    from .test_series_overlap_api import candidate, reviewed
    return reviewed(h, candidate(h))


@case('series.expand')
def _(h, kind):
    source, workspace = series(h), h.workspace()
    return Change('coordinator', {'workspace_id': workspace['id'], 'series_id': source['id']}, bare(workspace['revision']))


@case('series.reconcile')
def _(h, kind):
    from .test_resources_calendars import update
    source, workspace = series(h), h.workspace()
    workspace = h.command('coordinator', 'series.expand', {'workspace_id': workspace['id'], 'series_id': source['id']},
                          revision=workspace['revision'])['workspace']
    source = update(h, 'recurring_series', source, active=False)
    return on_draft(workspace, series_id=source['id'], expected_series_revision=source['revision'], from_on='2026-10-04',
                    replace_modified=True, participant_policy='preserve_offsets')


@case('series.occurrence.cancel')
def _(h, kind):
    return Change('admin', {'occurrence_on': '2026-10-05', 'reason': REASON}, series(h))


@case('import.apply')
def _(h, kind):
    from .test_operations import batch, csv_source, mappings
    workspace = h.workspace()
    source = batch(h, workspace, csv_source([['type', 'location', 'service', 'person', at(5), at(5, '12:00'), 'false']]))
    return on_draft(workspace, batch_id=source['id'], mappings=mappings(h, [h.seed['people'][0]]))


# ---- Score check and AI providers ----

@case('score_import.remove_source', 'score_import.discard')
def _(h, kind):
    from .test_score_check_frontend_api import upload
    scoring(h)
    value = upload(h)
    source = {'source_id': value['sources'][0]['id']} if kind.endswith('remove_source') else {}
    return Change('coordinator', {'import_id': value['id'], **source}, bare(value['revision']))


@case('ai_provider.delete')
def _(h, kind):
    from .test_score_check_ai import profile
    scoring(h)
    return Change('operator', {'reason': REASON}, profile(h))


# ---- Configuration records ----

def people(h):
    return h.get('admin', '/api/catalogues?include=people&people_scope=department')['people']


def service(h):
    return h.configure('services', {'name': 'Synthetic clinic', 'starts_on': '2020-01-01'})['record']


@case('person.contact.set')
def _(h, kind):
    phone = next(row for row in s.DEFAULT_CONTACT_TYPES if row['kind'] == 'phone')
    payload = {'person_id': h.seed['people'][0], 'contact_type_id': phone['id'], 'reason': REASON}
    saved = h.command('admin', kind, {**payload, 'value': '+1 555 0101'})['record']
    return Change('admin', {**payload, 'value': '+1 555 0102'}, saved)


@case('catalogue.create')
def _(h, kind):
    return Change('admin', {'catalogue': 'services', 'reason': REASON,
                            'value': {'name': 'Synthetic new clinic', 'starts_on': '2020-01-01'}})


@case('catalogue.update')
def _(h, kind):
    row = service(h)
    value = {key: row[key] for key in s.CATALOGUE_SCHEMAS['services'].model_fields if key in row}
    return Change('admin', {'catalogue': 'services', 'reason': REASON, 'value': {**value, 'name': 'Synthetic renamed clinic'}},
                  row)


@case('catalogue.bulk_update')
def _(h, kind):
    row = service(h)
    return Change('admin', {'catalogue': 'services', 'items': [{'id': row['id'], 'revision': row['revision']}],
                            'active': False, 'reason': REASON})


@case('bulk.apply')
def _(h, kind):
    rows = people(h)[:2]
    return Change('coordinator', {'item_kind': 'catalogue.update', 'common': {'catalogue': 'people'}, 'reason': REASON,
        'items': [{'target_id': row['id'], 'expected_revision': row['revision'],
                   'changes': [{'field': 'title', 'value': 'Synthetic bulk title'}]} for row in rows]})


@case('tag.members')
def _(h, kind):
    tag = h.configure('tags', {'name': 'Synthetic team', 'labels': ['people']})['record']
    first, second = ({'kind': 'people', 'id': ident} for ident in h.seed['people'][:2])
    tag = h.command('admin', kind, {'add': [first], 'remove': [], 'reason': REASON}, tag['id'], tag['revision'])['record']
    return Change('admin', {'add': [second], 'remove': [first], 'reason': REASON}, tag)


def dates(h):
    entry = {'id': str(uuid.uuid4()), 'name': 'Synthetic holiday', 'first_day': '2026-10-04', 'last_day': '2026-10-05',
             'repeat': 'yearly_gregorian'}
    return h.configure('date_sets', {'name': 'Synthetic holidays', 'entries': [entry]})['record'], entry


DATE_SET_CHANGES = {
    'date_set.adjust': lambda entry: {'entry_id': entry['id'], 'year': 2026,
        'override': {'year': 2026, 'first_day': '2026-10-05', 'last_day': '2026-10-06'}},
    'date_set.import': lambda entry: {'format': 'csv',
        'content': 'name,first_day,last_day\nSynthetic imported day,2026-10-08,2026-10-08\n'},
    'date_set.delete': lambda entry: {},
    'date_set.entry.create': lambda entry: {'entry': {**entry, 'id': str(uuid.uuid4()), 'name': 'Synthetic second day',
        'first_day': '2026-10-08', 'last_day': '2026-10-08'}},
    'date_set.entry.update': lambda entry: {'entry': {**entry, 'name': 'Synthetic renamed day'}},
    'date_set.entry.delete': lambda entry: {'entry_id': entry['id']},
    'date_set.copy_next_year': lambda entry: {'year': 2026},
}


@case(*DATE_SET_CHANGES)
def _(h, kind):
    row, entry = dates(h)
    return Change('admin', {'reason': REASON, **DATE_SET_CHANGES[kind](entry)}, row)


@case('planning_group.create', 'planning_group.update', 'planning_group.rollback')
def _(h, kind):
    from .test_planning_groups_drafts import group, settings, tree
    settings(h)
    if kind.endswith('create'):
        return Change('admin', {'definition': {'name': 'Synthetic population', 'starts_on': '2020-01-01',
            'membership': tree(h.seed['people'][0]), 'owner_identity_ids': [h.seed['identities']['coordinator']],
            'primary_priority': 10}, 'reason': REASON})
    first = group(h)
    renamed = {'definition': {**first['definition'], 'name': 'Synthetic renamed population'}, 'reason': REASON}
    if kind.endswith('update'):
        return Change('admin', renamed, {'id': first['group_id'], 'revision': first['revision']})
    second = h.command('admin', 'planning_group.update', renamed, first['group_id'], first['revision'])['group']
    return Change('admin', {'version_id': first['id'], 'reason': REASON},
                  {'id': first['group_id'], 'revision': second['revision']})


@case('planning.settings', 'planning.settings.rollback')
def _(h, kind):
    from .test_planning_groups_drafts import settings
    for prefix in ('sibling_', 'b_'):  # the neighbours' settings are at the same revision
        for revision in (None, 1)[:1 if kind == 'planning.settings' else 2]:
            h.command(prefix + 'admin', 'planning.settings', {'definition': {'coordinator_identity_ids': [
                h.seed['identities'][prefix + 'coordinator']], 'archive_after_days': 20 + (revision or 0)}, 'reason': REASON},
                revision=revision)
    first = settings(h, archive_after_days=30)
    if kind == 'planning.settings':
        return Change('admin', {'definition': {**first['definition'], 'archive_after_days': 60}, 'reason': REASON},
                      bare(first['revision']))
    second = settings(h, archive_after_days=60)
    return Change('admin', {'version_id': first['id'], 'reason': REASON}, bare(second['revision']))


@case('department.sessions', 'department.display', 'department.display.restore', 'department.settings')
def _(h, kind):
    me = h.get('admin', '/api/me')
    department, organisation = me['department'], me['organisation']
    if kind == 'department.sessions':
        return Change('admin', {'idle_minutes': 60, 'max_hours': 24, 'reason': REASON}, department)
    if kind == 'department.settings':
        return Change('admin', {'department_name': 'Synthetic renamed department', 'department_revision': department['revision'],
            'organisation_name': organisation['name'], 'timezone': organisation['timezone'],
            'week_start': organisation['week_start'], 'reason': REASON},
            {'id': department['id'], 'revision': organisation['revision']})
    # The first save stores every default, so the state to come back to is a saved one.
    change = {'names_default': 'short', 'reason': REASON}
    first = h.command('admin', 'department.display', change, department['id'], department['revision'])
    change['names_default'] = 'full'
    if kind == 'department.display':
        return Change('admin', change, first['department'])
    second = h.command('admin', 'department.display', change, department['id'], first['department']['revision'])
    return Change('admin', {'version_id': first['version_id'], 'reason': REASON}, second['department'])


@case('organisation.settings')
def _(h, _kind):
    from .conftest import grant_branding_editor
    grant_branding_editor(h)
    organisation = h.get('admin', '/api/me')['organisation']
    return Change('admin', {'organisation_name': 'Synthetic renamed organisation', 'settings': {'invitation_days': 5},
                            'reason': REASON}, organisation)


@case('branding.update', 'branding.undo')
def _(h, kind):
    names = {'app_name': 'Synthetic rota', 'institution_name': 'Synthetic institution', 'reason': REASON}
    saved = bare(h.command('operator', 'branding.update', names, revision=1)['branding']['revision'])
    if kind == 'branding.update':  # from a saved name: the first save stores every default
        return Change('operator', {**names, 'app_name': 'Synthetic second name'}, saved, allowed=OPERATOR)
    return Change('operator', {'reason': REASON}, saved, allowed=OPERATOR)


@case('notification.policy.update')
def _(h, kind):
    policy = {'department_id': h.seed['department_id'], 'push_enabled': True, 'reason': REASON}
    revision = h.get('staff', '/api/me/notification-preferences')['policy_revision']
    saved = h.command('admin', kind, {**policy, 'lock_screen_detail': 'event_date'}, revision=revision)
    return Change('admin', {**policy, 'lock_screen_detail': 'generic'}, bare(saved['revision']))


@case('department.leave_balance_settings')
def _(h, kind):
    from .test_leave_balances import selected
    allowance = {'leave_type_id': selected(h)['id'], 'days': 20}
    return Change('admin', {'reason': REASON, 'configuration': {'year_start_month': 1, 'year_start_day': 1, 'carry_over_days': 0,
        'allowances': [allowance, {**allowance, 'person_id': h.seed['people'][0], 'starts_on': '2027-01-01', 'days': 25}]}},
        stale={'expected_revision': 7})


# ---- Ranks, clinics, skills and programmes ----

RELATIONS = {'membership': ('coordinator', 'category_id'), 'eligibility': ('credentialer', 'service_id'),
             'grant': ('credentialer', 'capability_id')}


def relation_value(h, family):
    catalogue = {'membership': 'categories', 'eligibility': 'services', 'grant': 'capabilities'}[family]
    parent = h.configure(catalogue, {'name': 'Synthetic ' + family, 'starts_on': '2020-01-01'})['record']
    return {'person_id': h.seed['people'][0], RELATIONS[family][1]: parent['id'],
            **({'evidence': 'Synthetic committee minutes'} if family == 'grant' else {})}


def relation(h, family, starts_on='2026-01-01', ends_on='2028-01-01'):
    return h.command(RELATIONS[family][0], family + '.create', {**relation_value(h, family), 'starts_on': starts_on,
                                                                'ends_on': ends_on})['record']


@case('membership.create', 'grant.create')
def _(h, kind):
    family = kind.split('.')[0]
    return Change(RELATIONS[family][0], {**relation_value(h, family), 'starts_on': '2027-01-01', 'ends_on': '2028-01-01'})


@case('membership.end', 'eligibility.end', 'grant.revoke', 'membership.update_dates', 'eligibility.update_dates',
      'grant.update_dates', 'eligibility.extend')
def _(h, kind):
    family, action = kind.split('.')
    ends_on = {'extend': '2029-01-01'}.get(action, '2027-01-01')
    return Change(RELATIONS[family][0], {'ends_on': ends_on, 'reason': REASON}, relation(h, family))


@case('membership.withdraw', 'eligibility.withdraw', 'programme_membership.withdraw')
def _(h, kind):
    family = kind.split('.')[0]
    if family != 'programme_membership':
        return Change(RELATIONS[family][0], {'reason': REASON}, relation(h, family, '2027-06-01'))
    from .test_future_record_withdrawal import _programme
    return Change('coordinator', {'reason': REASON}, _programme(h, '2028-02-01'))


@case('staff_import.apply')
def _(h, kind):
    from .test_staff_import import csv_of, preview, row
    reviewed = preview(h, csv_of(row(display_name='Synthetic imported person', staff_number='SYN-0042')))
    return Change('coordinator', {'reason': REASON}, reviewed['batch'], reviewed['source_fingerprint'])


# ---- Leave, requests, weekly availability, wishes and swaps ----

def absence(h):
    return h.command('coordinator', 'availability.record', away(h))['record']


def away(h, **changes):
    return {'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'start': at(6), 'end': at(6, '12:00'),
            'private_reason': 'Synthetic private reason', **changes}


@case('availability.record')
def _(h, kind):
    return Change('coordinator', away(h))


@case('availability.retract', 'availability.restore')
def _(h, kind):
    row = absence(h)
    if kind.endswith('restore'):
        row = h.command('coordinator', 'availability.retract', {'reason': REASON}, row['id'], row['revision'])['record']
    return Change('coordinator', {'reason': REASON}, row)


@case('availability.update')
def _(h, kind):
    row = absence(h)
    return Change('coordinator', {'start': at(7), 'end': at(7, '12:00'), 'reason': REASON}, row)


def weekly(h):
    return h.command('staff', 'availability_pattern.propose', {'person_id': h.seed['people'][0], 'weekdays': [1],
        'start_time': '13:00', 'end_time': '17:00', 'starts_on': '2026-10-01'})['pattern']


@case('availability_pattern.end', 'availability_pattern.restore')
def _(h, kind):
    row = weekly(h)
    if kind.endswith('restore'):
        row = h.command('staff', 'availability_pattern.end', {'reason': REASON}, row['id'], row['revision'])['pattern']
    return Change('staff', {'reason': REASON}, row)


@case('availability_pattern.decide')
def _(h, kind):
    return Change('coordinator', {'decision': 'approve', 'reason': REASON}, weekly(h))


def leave_request(h, day=6):
    return h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'leave', 'start': at(day),
        'end': at(day, '12:00'), 'private_reason': 'Synthetic private reason'})['record']


@case('request.edit')
def _(h, kind):
    return Change('staff', {'person_id': h.seed['people'][0], 'kind': 'leave', 'start': at(7), 'end': at(7, '12:00'),
                            'private_reason': 'Synthetic changed reason'}, leave_request(h))


@case('request.decide')
def _(h, kind):
    return Change('approver', {'decision': 'approve', 'reason': REASON}, leave_request(h))


@case('request.decide_many')
def _(h, kind):
    return Change('approver', {'decision': 'approve', 'reason': REASON, 'items': [
        {'id': row['id'], 'expected_revision': row['revision'], 'source': 'request'}
        for row in (leave_request(h, 6), leave_request(h, 7))]})


@case('wish.create', 'wish.update', 'wish.withdraw', 'wish.restore')
def _(h, kind):
    value = {'person_id': h.seed['people'][0], 'first_day': '2026-10-06', 'last_day': '2026-10-06', 'kind': 'prefer_off',
             'points': 1}
    if kind == 'wish.create':
        return Change('staff', value)
    row = h.command('staff', 'wish.create', value)['wish']
    if kind == 'wish.update':
        return Change('staff', {**value, 'last_day': '2026-10-07', 'points': 2}, row)
    if kind == 'wish.restore':
        row = h.command('staff', 'wish.withdraw', {'reason': REASON}, row['id'], row['revision'])['wish']
    return Change('staff', {'reason': REASON}, row)


@case('swap.accept', 'swap.reject', 'swap.withdraw', 'swap.counteroffer', 'swap.confirm')
def _(h, kind):
    from .test_staff_swaps import _build_source_pair, _disable_swap_automation
    _disable_swap_automation(h)
    publication, first, second, _ = _build_source_pair(h)
    action = kind.split('.')[1]
    row = h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': first, 'reason': REASON,
        'recipient_person_id': h.seed['people'][1], 'expires_at': (m.now() + timedelta(hours=6)).isoformat(),
        **({'kind': 'give'} if action == 'accept' else {})})['swap']
    if action == 'confirm':
        row = h.command('staff_two', 'swap.counteroffer', {'assignment_id': second}, row['id'], row['revision'])['swap']
    role = {'accept': 'staff_two', 'counteroffer': 'staff_two', 'reject': 'coordinator'}.get(action, 'staff')
    return Change(role, {'reason': REASON, **({'assignment_id': second} if action == 'counteroffer' else {})}, row)


# ---- Residency ----

def residency(h):
    from .test_residency import _build_residency
    programme, cohort, types, trainees, blocks = _build_residency(h)
    value = {'person_id': trainees[0], 'cohort_id': cohort['id'], 'rotation_type_id': types[0]['id'],
             'starts_on': '2027-01-01', 'ends_on': '2027-02-01'}
    return SimpleNamespace(programme=programme, cohort=cohort, types=types, people=trainees, blocks=blocks, value=value)


@case('rotation.plan')
def _(h, kind):
    r = residency(h)
    return Change('programme_lead', {'cohort_id': r.cohort['id'], 'person_ids': r.people, 'starts_on': '2026-11-01',
                                     'blocks': r.blocks, 'stagger': True, 'reason': REASON})


@case('rotation.copy')
def _(h, kind):
    r = residency(h)
    h.configure('rotations', r.value)
    return Change('programme_lead', {'programme_id': r.programme['id'], 'cohort_id': r.cohort['id'],
        'person_ids': r.people[:1], 'starts_on': '2027-01-01', 'ends_on': '2027-02-01', 'months': 1, 'reason': REASON})


@case('rotation.import_reference')
def _(h, kind):
    r = residency(h)
    past = {**r.value, 'starts_on': '2026-08-01', 'ends_on': '2026-09-01'}
    payload = {'file_text': dumps({'rotations': [past]}), 'reason': REASON}
    reviewed = h.client('coordinator').post('/api/rotation-board/reference-preview', json=payload)
    assert reviewed.status_code == 200, reviewed.text
    return Change('coordinator', {**payload, 'expected_fingerprint': reviewed.json()['expected_fingerprint']})


@case('rotation.remove')
def _(h, kind):
    row = h.configure('rotations', residency(h).value)['record']
    return Change('programme_lead', {'items': [{'id': row['id'], 'revision': row['revision']}], 'reason': REASON})


@case('timeline.rotation')
def _(h, kind):
    return Change('programme_lead', {'action': 'create', **residency(h).value, 'reason': REASON})


@case('rotation.request_change')
def _(h, kind):
    r = residency(h)
    row = h.configure('rotations', r.value)['record']
    return Change('staff', {'rotation_id': row['id'], 'rotation_type_id': r.types[1]['id'], 'starts_on': '2027-01-01',
                            'ends_on': '2027-01-20', 'private_reason': 'Synthetic elective change'})


@case('trainee_note.create', 'trainee_note.update', 'trainee_note.delete')
def _(h, kind):
    value = {'person_id': residency(h).people[0], 'body': 'Synthetic progress note'}
    if kind.endswith('create'):
        return Change('programme_lead', value)
    row = h.command('programme_lead', 'trainee_note.create', value)['record']
    return Change('programme_lead', {'body': 'Synthetic edited note'} if kind.endswith('update') else {}, row)


# ---- Access and governance ----

@case('role.grant')
def _(h, kind):
    return Change('admin', {'role': 'coordinator', 'starts_on': '2026-01-01', 'reason': REASON,
                            'identity_id': identity(h, 'synthetic_member', ['staff'])})


@case('role.revoke')
def _(h, kind):
    member = identity(h, 'synthetic_member', ['staff', 'coordinator'])
    with transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == member, m.RoleBinding.role == 'coordinator'))
        return Change('admin', {'reason': REASON}, {'id': row.id, 'revision': row.revision})


@case('identity.disable', 'identity.enable', 'identity.link_person')
def _(h, kind):
    row = {'id': identity(h, 'synthetic_member', ['staff']), 'revision': 1}
    if kind.endswith('link_person'):
        return Change('admin', {'person_id': h.seed['people'][2], 'reason': REASON}, row)
    if kind.endswith('enable'):
        row = h.command('admin', 'identity.disable', {'reason': REASON}, row['id'], row['revision'])['record']
    return Change('admin', {'reason': REASON}, row)


@case('self_approval.grant', 'self_approval.revoke')
def _(h, kind):
    value = {'identity_id': h.seed['identities']['approver'], 'actions': ['rota.approve'], 'starts_on': '2026-01-01',
             'ends_on': '2026-12-01', 'reason': REASON}
    if kind.endswith('grant'):
        return Change('admin', value)
    return Change('admin', {'reason': REASON}, h.command('admin', 'self_approval.grant', value)['permission'])


@case('review_delegation.create', 'review_delegation.revoke')
def _(h, kind):
    from .test_review_routes import delegation
    identity(h, 'programme', ['programme_lead'])
    review = route(h, [{'key': 'programme', 'label': 'Synthetic review', 'role': 'programme_lead'}])
    if kind.endswith('revoke'):
        return Change('programme', {'reason': REASON}, delegation(h, review))
    return Change('programme', {'route_id': review['id'], 'step_key': 'programme',
        'delegate_id': h.seed['identities']['approver'],
        'starts_at': (m.now() - timedelta(minutes=1)).isoformat(), 'expires_at': (m.now() + timedelta(days=1)).isoformat(),
        'reason': REASON})


# ---- Feedback, inbox and saved views ----

@case('feedback.update')
def _(h, kind):
    from .test_feedback_api import submit
    report = h.get('operator', '/api/feedback/' + submit(h)['id'])
    return Change('operator', {'id': report['id'], 'revision': report['revision'], 'status': 'fixed'})


@case('notification.ack_all')
def _(h, kind):
    from .test_be_ui_followups import add_note
    add_note(h)
    add_note(h)
    return Change('staff', {})


def view(h, name='Synthetic view'):
    return h.command('staff', 'table_view.create', view_value(name))['view']


def view_value(name, layout='cards'):
    return {'table_key': 'people', 'name': name, 'definition': {'layout': layout}}


@case('table_view.update', 'table_view.delete')
def _(h, kind):
    return Change('staff', view_value('Synthetic renamed view', 'table') if kind.endswith('update') else {}, view(h))


@case('table_view.set_default')
def _(h, kind):
    first, second = view(h), view(h, 'Synthetic second view')
    choice = {'table_key': 'people', 'scope': 'personal', 'clear': False}
    saved = h.command('staff', kind, {**choice, 'view_id': first['id']})['default']
    return Change('staff', {**choice, 'view_id': second['id']}, saved)


@case('table_view.set_tabs')
def _(h, kind):
    # The order is the sender's own list of names: one that is no view of theirs is shown to nobody and refused to nobody.
    return Change('staff', {'table_key': 'people', 'tabs': {'order': ['week', 'month'], 'style': 'icon'}})


# ---- Rules: proposals, activation, retirement and the catalogue ----

def proposal(h, hours=12, role='coordinator'):
    return h.command(role, 'policy.create', {'name': f'Synthetic rule {hours}', 'owner': 'Synthetic owner',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'definition': {
            'rule': {'kind': 'max_hours', 'hours': hours, 'window_days': 7}, 'scope': {}, 'severity': 'mandatory',
            'exception_allowed': False}})['record']


@case('policy.create')
def _(h, kind):
    row = proposal(h)
    return Change('coordinator', {key: row[key] for key in ('owner', 'source', 'starts_on', 'definition')} |
                  {'name': 'Synthetic second rule'})


@case('policy.activate')
def _(h, kind):
    return Change('approver', {'reason': REASON}, proposal(h))


@case('policy.activate_many')
def _(h, kind):
    return Change('approver', {'reason': REASON, 'items': [
        {'policy_id': row['id'], 'expected_revision': row['revision']} for row in (proposal(h, 12), proposal(h, 24))]},
        stand_ins={'policies': [proposal(h, hours, 'b_coordinator')['id'] for hours in (12, 24)]})


@case('policy.retire')
def _(h, kind):
    return Change('approver', {'reason': REASON}, h.policy(PREFERENCE, severity='advisory'))


PREFERENCE = {'kind': 'allocation_preference', 'priority': 0, 'session_priority': 50}


@case('policy.group')
def _(h, kind):
    from .test_rule_templates import activate, propose
    for name, clinic, priority in (('First', 0, 50), ('Second', 1, 40)):
        activate(h, propose(h, {**PREFERENCE, 'session_priority': priority}, {'service_ids': [h.seed['services'][clinic]]},
                            severity='advisory', name=f'Allocation order - {name} clinic'))
    found = h.get('coordinator', '/api/policies/groups')
    return Change('coordinator', {'groups': [row['rule_ids'] for row in found['groups'] if 'payload' in row],
                                  'changes': [], 'reason': REASON})


def catalogue_rule(h):
    return {'catalogue_id': 'duties_per_period', 'expected_policy_id': None, 'expected_revision': None, 'reason': REASON,
            'lines': [{'id': str(uuid.uuid4()), 'measure': 'duties', 'period': {'kind': 'calendar_week'},
                       'numbers': {'max': {'value': 4, 'level': 'mandatory'}}}]}


@case('rule.propose')
def _(h, kind):
    value = catalogue_rule(h)
    return Change('coordinator', value, stale={'payload': {**value, 'expected_revision': 7}})


@case('policy.decline')
def _(h, kind):
    return Change('approver', {'reason': REASON}, h.command('coordinator', 'rule.propose', catalogue_rule(h))['record'])


@case('rule.migrate_to_catalogue')
def _(h, kind):
    from .test_rule_catalogue_v2_api import preview
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    return Change('coordinator', {'version': 2, 'plan_hash': preview(h)['plan_hash'], 'reason': REASON})


@case('rule.catalogue.activate')
def _(h, kind):
    from .test_rule_catalogue_v2_api import proposed
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    return Change('approver', {'reason': REASON}, proposed(h))


def fact_value(h, family):
    if family == 'person.workload':
        from .test_scheduling_facts_api import workload
        return workload(h)
    if family == 'calendar.protection':
        return {'kind': 'protected_time', 'person_id': h.seed['people'][0], 'catalogue_id': 'protected_time', 'reason': REASON,
                'line': {'id': str(uuid.uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}}}
    from .test_overtime_volunteer import conditions
    person = h.seed['people'][0]
    limit = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'metric': 'duties',
                      'comparison': 'maximum', 'amount': 2, 'overtime': 'only'}, {'person_id': person})
    return {'kind': 'overtime_offer', 'person_id': person, 'catalogue_id': 'overtime_offers', 'reason': REASON,
            'line': {'id': str(uuid.uuid4()), 'where': conditions('service_ids', h.seed['services'][0]),
                     'numbers': {'apply': {'value': None, 'level': 'medium'}},
                     'settings': {'allocation_overtime': {'required_policy_ids': [limit['id']]}}}}


def their_overtime_cap(h):
    """The other organisation's own person and overtime cap, as fact_value makes them here."""
    with transaction(h.app.state.engine) as db:
        person = db.get(m.Identity, h.seed['identities']['b_staff']).person_id
    row = h.command('b_coordinator', 'policy.create', {'name': 'Synthetic overtime cap', 'owner': 'Synthetic owner',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'block_quota',
            'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'metric': 'duties', 'comparison': 'maximum', 'amount': 2,
            'overtime': 'only'}, 'scope': {'person_id': person}, 'severity': 'mandatory', 'exception_allowed': False}})['record']
    h.command('b_approver', 'policy.activate', {'reason': REASON}, row['id'], row['revision'])
    return {'people': [person], 'policies': [row['id']]}


FACTS = ('person.workload', 'person.overtime', 'calendar.protection')


@case(*(f'{family}.{action}' for family in FACTS for action in ('propose', 'activate', 'retire')))
def _(h, kind):
    family, action = kind.rsplit('.', 1)
    value = fact_value(h, family)
    if family == 'person.overtime' and action == 'propose':
        return Change('coordinator', value, stand_ins=their_overtime_cap(h))
    if action == 'propose':
        return Change('coordinator', value)
    row = h.command('coordinator', family + '.propose', value)['fact']
    if action == 'retire':
        row = h.command('approver', family + '.activate', {'reason': REASON}, row['id'], row['revision'])['fact']
    return Change('approver', {'reason': REASON}, row)


# ---- Taking a change back, and the records its first step leaves ----

def after(h, kind):
    """Make the change of another case and return its reply."""
    change = CASES[kind](h, kind)
    return h.command(change.role, kind, change.payload, change.target, change.revision,
                     expected_fingerprint=change.fingerprint)


def ref(row):
    return {'id': row['id'], 'revision': row['revision']}


# kind -> the change it follows, its role and the key of the record in that change's reply
FOLLOWS = {
    'account.reset_link': None, 'availability_pattern.undo': ('availability_pattern.decide', 'coordinator', 'pattern'),
    'exception.approve': ('exception.create', 'approver', 'record'), 'exception.end': ('exception.create', 'coordinator', 'record'),
    'exception.undo': ('exception.end', 'coordinator', 'record'),
    'membership.restore': ('membership.withdraw', 'coordinator', 'record'),
    'eligibility.restore': ('eligibility.withdraw', 'credentialer', 'record'),
    'programme_membership.restore': ('programme_membership.withdraw', 'coordinator', 'record'),
    'policy.restore': ('policy.retire', 'approver', 'record'),
    'policy.restore_proposal': ('policy.decline', 'coordinator', 'record'),
    'request.undo': ('request.decide', 'approver', 'record'), 'role.restore': ('role.revoke', 'admin', 'record'),
    'self_approval.restore': ('self_approval.revoke', 'admin', 'permission'),
    'review_delegation.restore': ('review_delegation.revoke', 'programme', 'delegation'),
    'rule.catalogue.undo': ('rule.catalogue.activate', 'approver', 'record'),
    'rule.catalogue.retire': ('rule.catalogue.activate', 'approver', 'record'),
    'rule.catalogue.decline': ('rule.migrate_to_catalogue', 'approver', 'record'),
    'staff_import.undo': ('staff_import.apply', 'coordinator', 'batch'),
    'swap.undo': ('swap.withdraw', 'staff', 'swap'),
    'trainee_note.restore': ('trainee_note.delete', 'programme_lead', 'record'),
    'workspace.restore': ('workspace.archive', 'coordinator', 'workspace'),
    'workspace.undo': ('shift.create', 'coordinator', 'workspace'),
    'shift.undo_batch': ('shift.copy', 'coordinator', 'workspace'),
    **{f'{family}.{action}': (f'{family}.{first}', role, 'fact') for family in FACTS for action, first, role in (
        ('decline', 'propose', 'approver'), ('restore_proposal', 'decline', 'coordinator'), ('undo', 'activate', 'approver'))},
}
del FOLLOWS['account.reset_link']


@case(*FOLLOWS)
def _(h, kind):
    earlier, role, key = FOLLOWS[kind]
    payload = {} if kind == 'trainee_note.restore' else {'reason': REASON}
    return Change(role, payload, ref(after(h, earlier)[key]))


@case('exception.create', 'exception.create_many')
def _(h, kind):
    policy = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, exception=True)
    value = {'policy_id': policy['id'], 'person_id': h.seed['people'][0], 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    return Change('coordinator', {'items': [value], 'reason': REASON} if kind.endswith('many') else {**value, 'reason': REASON})


@case('eligibility.create')
def _(h, kind):
    return Change('credentialer', {**relation_value(h, 'eligibility'), 'starts_on': '2027-01-01', 'ends_on': '2028-01-01'})


@case('membership.undo_create', 'eligibility.undo_create', 'grant.undo_create')
def _(h, kind):
    family = kind.split('.')[0]
    return Change(RELATIONS[family][0], {'items': [ref(relation(h, family))], 'reason': REASON})


@case('grant.restore')
def _(h, kind):
    row = after(h, 'grant.revoke')['record']
    return Change('credentialer', {'starts_on': row['starts_on'], 'ends_on': None, 'reason': REASON}, row)


@case('membership.bulk_create', 'eligibility.bulk_create', 'grant.bulk_create')
def _(h, kind):
    family = kind.split('.')[0]
    value = relation_value(h, family)
    many = {'membership': {'category_id': value.get('category_id')}, 'eligibility': {'service_ids': [value.get('service_id')]},
            'grant': {'capability_ids': [value.get('capability_id')], 'evidence': 'Synthetic committee minutes'}}[family]
    return Change(RELATIONS[family][0], {'person_ids': h.seed['people'][:2], **many, 'starts_on': '2027-01-01', 'reason': REASON})


@case('eligibility.programme')
def _(h, kind):
    programme = h.configure('programmes', {'name': 'Synthetic learners', 'starts_on': '2026-01-01'})['record']
    people, dates = h.seed['people'][:2], {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}
    for person in people:
        h.configure('programme_memberships', {'person_id': person, 'programme_id': programme['id'], **dates}, role='coordinator')
    return Change('credentialer', {'programme_id': programme['id'], 'person_ids': people, 'service_ids': [service(h)['id']],
                                   **dates, 'reason': REASON})


@case('catalogue.undo_create')
def _(h, kind):
    return Change('admin', {'catalogue': 'services', 'reason': REASON}, service(h))


@case('closure.create')
def _(h, kind):
    return Change('coordinator', {'location_id': h.seed['locations'][0], 'start': at(6), 'end': at(6, '12:00'), 'reason': REASON})


@case('staff_import.preview')
def _(h, kind):
    from .test_staff_import import csv_of, row
    return Change('coordinator', {'source_name': 'synthetic-staff.csv',
                                  'csv_text': csv_of(row(display_name='Synthetic imported person', staff_number='SYN-0042'))})


# ---- Leave, requests and wishes taken back or answered ----

@case('availability.undo_create')
def _(h, kind):
    reply = after(h, 'availability.record')
    return Change('coordinator', {'receipt_id': reply['receipt_id'], 'reason': REASON}, reply['record'])


@case('availability.undo_update')
def _(h, kind):
    undo = after(h, 'availability.update')['undo']
    return Change('coordinator', undo['payload'], {'id': undo['target_id'], 'revision': undo['expected_revision']})


@case('request.create')
def _(h, kind):
    return Change('staff', {'person_id': h.seed['people'][0], 'kind': 'leave', 'start': at(6), 'end': at(6, '12:00'),
                            'private_reason': 'Synthetic private reason'})


@case('request.undo_edit')
def _(h, kind):
    reply = after(h, 'request.edit')
    return Change('staff', {'receipt_id': reply['receipt_id']}, reply['record'])


@case('request.link_rota')
def _(h, kind):
    row = h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'meeting', 'start': at(6),
        'end': at(6, '12:00'), 'private_reason': 'Synthetic meeting'})['record']
    row = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': REASON}, row['id'], row['revision'])['record']
    return Change('coordinator', {'workspace_id': h.workspace()['id'], 'reason': REASON}, row)


@case('availability_pattern.propose')
def _(h, kind):
    return Change('staff', {'person_id': h.seed['people'][0], 'weekdays': [1], 'start_time': '13:00', 'end_time': '17:00',
                            'starts_on': '2026-10-01'})


STANDING_WISH = {'first_day': '2026-10-04', 'last_day': '2026-10-04', 'kind': 'prefer_on', 'points': 1,
                 'repeat': {'weekdays': [6], 'starts_on': '2026-10-04'}}


@case('wish.override')
def _(h, kind):
    row = h.command('staff', 'wish.create', STANDING_WISH | {'person_id': h.seed['people'][0]})['wish']
    return Change('coordinator', {'workspace_id': h.workspace()['id'], 'skip': True}, row)


@case('swap.offer')
def _(h, kind):
    from .test_staff_swaps import _build_source_pair, _disable_swap_automation
    _disable_swap_automation(h)
    publication, first, _, _ = _build_source_pair(h)
    return Change('staff', {'publication_id': publication, 'assignment_id': first, 'reason': REASON,
        'recipient_person_id': h.seed['people'][1], 'expires_at': (m.now() + timedelta(hours=6)).isoformat()})


@case('swap.prepare')
def _(h, kind):
    return Change('coordinator', {'reason': REASON}, ref(after(h, 'swap.confirm')['swap']))


# ---- Residency ----

@case('rotation.undo_plan')
def _(h, kind):
    return Change('programme_lead', {'items': [ref(row) for row in after(h, 'rotation.plan')['created']], 'reason': REASON})


@case('rotation.restore')
def _(h, kind):
    undo = after(h, 'rotation.remove')['undo']
    return Change('programme_lead', undo['payload'])


@case('rotation.swap')
def _(h, kind):
    r = residency(h)
    first, second = (h.configure('rotations', {**r.value, 'person_id': person, 'ends_on': ends_on})['record']
                     for person, ends_on in zip(r.people, ('2027-02-01', '2027-03-01')))
    return Change('coordinator', {'rotation_id': first['id'], 'expected_revision': first['revision'],
        'other_rotation_id': second['id'], 'other_expected_revision': second['revision'], 'reason': REASON})


# ---- Draft rotas: the lifecycle, baselines, merging and published changes ----

@case('workspace.create')
def _(h, kind):
    return Change('coordinator', {'name': 'Synthetic new rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})


@case('workspace.validate', 'workspace.submit', 'workspace.approve', 'workspace.publish', 'workspace.reopen',
      'workspace.designate', 'workspace.share')
def _(h, kind):
    action = kind.removeprefix('workspace.')
    if action == 'share':
        from .test_planning_groups_drafts import private
        return on_rota(private(h))
    workspace = h.workspace() if action == 'designate' else draft(h)[0]
    if action == 'designate':
        from .test_planning_groups_drafts import settings
        settings(h)
        return Change('admin', {'reason': REASON}, workspace)
    if action in {'approve', 'publish', 'reopen'}:
        workspace = h.lifecycle(workspace, 'submit')['workspace']
    if action == 'publish':
        workspace = h.lifecycle(workspace, 'approve', 'approver')['workspace']
    return Change('approver' if action in {'approve', 'reopen'} else 'coordinator', {'reason': REASON}, workspace)


def closable(h):
    """A draft with one session whose only usual person is away, under a rule that closes such sessions."""
    from .test_absence_closure_automation import _absence_policy, _series_with_type, _zero_min_type, away_all_week, materialise
    person = h.seed['people'][0]
    clinic = _series_with_type(h, 'Synthetic clinic', 0, [person], 0, type_id=_zero_min_type(h), close_when_all_usual_unavailable=True)
    away_all_week(h, person)
    workspace = materialise(h, clinic, h.workspace())
    _absence_policy(h, scope={}, allow_closure=True, auto_close=True, exclude_from_workload_targets=True,
                    block_when_mandatory_cover_affected=True)
    return workspace


@case('workspace.reconcile_closures')
def _(h, kind):
    workspace = closable(h)
    return on_rota(workspace, workspace_id=workspace['id'])


@case('workspace.baseline.capture')
def _(h, kind):
    from datetime import date
    author = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:  # a draft from before baselines were kept
        row = m.Workspace(department_id=h.seed['department_id'], created_by=author, last_edited_by=author,
                          name='Synthetic older draft', starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11), status='draft')
        db.add(row)
        db.flush()
        return Change('coordinator', {'reason': REASON}, {'id': row.id, 'revision': row.revision})


@case('workspace.archive_due')
def _(h, kind):
    from .test_planning_groups_drafts import private, settings
    settings(h, archive_after_days=30)
    workspace = private(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, workspace['id']).created_at = m.now() - timedelta(days=31)
    return Change('coordinator', {'reason': REASON})


@case('workspace.baseline.refresh.preview', 'workspace.baseline.refresh.apply', 'workspace.input.preview')
def _(h, kind):
    workspace = department_changes(h)[0]
    if kind.endswith('preview'):
        return Change('coordinator', {}, workspace)
    preview = h.command('coordinator', 'workspace.baseline.refresh.preview', {}, workspace['id'], workspace['revision'])
    return on_rota({'id': workspace['id'], 'revision': preview['revision']},
                   expected_baseline_hash=preview['baseline']['snapshot_hash'], expected_comparison_hash=preview['comparison_hash'],
                   decisions={source: 'use_department' for source in preview['conflicts']})


@case('workspace.merge.preview', 'workspace.merge.apply')
def _(h, kind):
    from .test_perf5_edit_reply import merge_setup, queued_preview
    from apps.worker.main import process_one
    workspace, source = merge_setup(h)
    if kind.endswith('preview'):
        return on_rota(workspace, source_workspace_id=source['id'])
    job = queued_preview(h, workspace, source)
    assert process_one(h.app.state.engine)
    return on_rota(workspace, merge_id=h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']['merge']['id'])


@case('publication.change', 'publication.changes.prepare', 'publication.change.undo', 'publication.changes.submit',
      'publication.changes.withdraw')
def _(h, kind):
    from .test_published_changes import change
    publication = h.publish(draft(h)[0])['publication_id']
    shift, = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    if kind == 'publication.changes.prepare':
        return Change('coordinator', {'reason': REASON}, {'id': publication})
    if kind == 'publication.change':
        return Change('coordinator', {'kind': 'cancel', 'shift_id': shift['id'], 'reason': REASON}, {'id': publication})
    changed = change(h, publication, shift)
    payload = {'reason': REASON, **({'change_id': changed['change']['id']} if kind.endswith('undo') else {})}
    if kind.endswith('withdraw'):
        h.command('coordinator', 'publication.changes.submit', {'reason': REASON}, publication, changed['workspace']['revision'])
        changed = h.get('coordinator', f'/api/publications/{publication}/pending-changes')
    return Change('coordinator', payload, {'id': publication, 'revision': changed['workspace']['revision']})


@case('import.preview', 'import.refresh')
def _(h, kind):
    from .test_operations import batch, csv_source
    source = csv_source([['type', 'location', 'service', 'person', at(5), at(5, '12:00'), 'false']])
    workspace = h.workspace()
    if kind == 'import.preview':
        return Change('coordinator', {'workspace_id': workspace['id'], 'source_name': 'synthetic.csv', 'csv_text': source},
                      bare(workspace['revision']))
    row = batch(h, workspace, source)
    workspace = h.shift(workspace)['workspace']
    return Change('coordinator', {'batch_id': row['id'], 'workspace_id': workspace['id'], 'reason': REASON},
                  bare(workspace['revision']))


# ---- Background jobs ----

def queued(h, kind='generation'):
    workspace, _ = draft(h, people=[])
    return workspace, h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': kind},
                                revision=workspace['revision'])['job']


@case('job.create')
def _(h, kind):
    workspace, _ = draft(h, people=[])
    return Change('coordinator', {'workspace_id': workspace['id'], 'kind': 'generation'}, bare(workspace['revision']))


@case('job.cancel')
def _(h, kind):
    return Change('coordinator', {'reason': REASON}, {'id': queued(h)[1]['id']})  # it takes no revision: a run moves on by itself


@case('job.dismiss')
def _(h, kind):
    _, job = queued(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.status, row.result = 'succeeded', {'status': 'candidate_feasible', 'additions': []}
    return Change('coordinator', {'reason': REASON}, job)


@case('job.attach', 'job.release')
def _(h, kind):
    from .test_fill_options_async import enqueue
    workspace, shift = draft(h, people=[])
    first = enqueue(h, workspace, shift['id'])
    payload = ({'token': first['consumer_token']} if kind.endswith('release') else
               {'workspace_id': workspace['id'], 'shift_id': shift['id'], 'expected_revision': workspace['revision']})
    return Change('coordinator', payload, {'id': first['job']['id']})


@case('generation.sequence.start')
def _(h, kind):
    from .test_generation_sequence import linked, request
    object.__setattr__(h.settings, 'generation_engine', 'cp_sat')
    return Change('coordinator', request(linked(h)))


# ---- Accounts and sign-ins ----

def member(h, person=None):
    return {'id': identity(h, 'synthetic_member', ['staff'], person), 'revision': 1}


def with_accounts(h):
    """Managed accounts need the sign-in file; the prepared harness carries its path to the API under test."""
    import tempfile
    path = tempfile.NamedTemporaryFile('w', suffix='.yml', prefix='users-', delete=False, encoding='utf-8')
    with path:
        path.write(dumps({'users': {}}))
    object.__setattr__(h.settings, 'identity_users_file', path.name)
    return h


@case('account.invite')
def _(h, kind):
    with_accounts(h)
    return Change('admin', invitation(h))


def invitation(h):
    return {'display_name': 'New Person (test)', 'email': 'new.person@example.test', 'username': 'new.person',
            'roles': ['staff'], 'person_id': h.seed['people'][1], 'reason': REASON}


@case('account.resend', 'account.revoke_invite', 'account.test_classification', 'account.reset_link', 'account.end_sessions')
def _(h, kind):
    with_accounts(h)
    if kind.endswith(('reset_link', 'end_sessions')):
        from .test_accounts import PASSWORD, accepted, sign_in
        target = accepted(h)
        if kind.endswith('sessions'):
            assert sign_in(h, 'new.person', PASSWORD)[1] == 200
        return Change('admin', {'reason': REASON}, {'id': target})
    row = h.command('admin', 'account.invite', invitation(h))['record']
    if kind.endswith('classification'):
        return Change('admin', {'is_test': True, 'reason': REASON}, row)
    return Change('admin', {'reason': REASON}, {'id': row['id']})


@case('account.end_other_sessions')
def _(h, kind):
    from .conftest import TEST_PASSWORD
    from .test_accounts import sign_in
    assert sign_in(h, 'staff', TEST_PASSWORD)[1] == 200
    return Change('staff', {'reason': REASON})


@case('session.revoke')
def _(h, kind):
    member(h, h.seed['people'][1])
    h.client('synthetic_member')
    person = h.seed['people'][1]
    row = next(row for row in h.get('admin', f'/api/people/{person}/sessions')['sessions'] if row['active'])
    return Change('admin', {'reason': REASON}, row)


@case('person.anonymise')
def _(h, kind):
    row = h.configure('people', {'display_name': 'Synthetic leaver'}, role='coordinator')['record']
    row = h.configure('people', {'display_name': 'Synthetic leaver', 'active': False}, row['id'], row['revision'],
                      role='coordinator')['record']
    return Change('admin', {'reason': REASON}, row)


@case('identity.bind')
def _(h, kind):
    issuer = 'https://idp.test'
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuthConfiguration(id='environment', data=s.AuthSettings(mode='both', institutional_enabled=True, issuer=issuer,
            client_id='synthetic-client', allowed_hosts=['idp.test']).model_dump(mode='json')))
    return Change('admin', {'issuer': issuer, 'subject': 'synthetic-subject', 'person_id': h.seed['people'][1],
                            'display_name': 'Institutional person (test)', 'reason': REASON})


# ---- Events, announcements and the inbox ----

def notice(h, **changes):
    return h.configure('department_content', {'name': 'Synthetic notice', 'description': 'Synthetic notice body',
        'starts_on': '2020-01-01', 'audience': {'everyone': True}, 'notify': False, **changes}, role='coordinator')['record']


@case('department_content.seen')
def _(h, kind):
    return Change('staff', {'ids': [notice(h)['id']]})


@case('department_content.remind')
def _(h, kind):
    return Change('coordinator', {'reason': REASON}, notice(h))


@case('event.rsvp', 'event.occurrence.update')
def _(h, kind):
    from .test_events import event, event_type, input_of
    row = event(h, event_type(h, rsvp=True))
    occurrence = h.get('coordinator', '/api/events/occurrences?starts_on=2026-10-01&ends_on=2026-12-01')['occurrences'][0]
    if kind == 'event.rsvp':
        return Change('staff', {'response': 'going', 'reason': REASON}, occurrence)
    return Change('coordinator', {'value': {**input_of(row), 'heading': 'Synthetic changed occurrence'}, 'reason': REASON}, occurrence)


@case('event_types.import_defaults')
def _(h, kind):
    with transaction(h.app.state.engine, write=True) as db:  # a department from before the defaults existed
        for row in db.scalars(select(m.EventType).where(m.EventType.department_id == h.seed['department_id'])):
            db.delete(row)
    return Change('admin', {'reason': REASON})


@case('notification.ack', 'notification.unack', 'notification.acknowledge')
def _(h, kind):
    from .test_be_ui_followups import add_note
    add_note(h)
    row = h.get('staff', '/api/notifications')['notifications'][0]
    if kind.endswith('acknowledge'):
        row = notice(h, importance='must_acknowledge')
        row = h.command('staff', 'department_content.seen', {'ids': [row['id']]})['receipts'][row['id']]
        return Change('staff', {'reason': REASON}, row)
    if kind.endswith('unack'):
        return Change('staff', h.command('staff', 'notification.ack_all', {})['undo']['payload'])
    return Change('staff', {'reason': REASON}, row)


@case('outbox.retry')
def _(h, kind):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Outbox(department_id=h.seed['department_id'], event_key=m.uid(), kind='request', payload={}, state='failed',
                       last_error='SYNTHETIC')
        db.add(row)
        db.flush()
        return Change('operator', {'reason': REASON}, {'id': row.id, 'revision': row.revision})


@case('notification.policy.undo')
def _(h, kind):
    first = after(h, 'notification.policy.update')
    return Change('admin', {'department_id': h.seed['department_id'], 'version_id': first['previous_version_id'],
                            'reason': REASON}, bare(first['revision']))


@case('notification.preferences.update', 'notification.preferences.undo')
def _(h, kind):
    value = {'department_id': h.seed['department_id'], 'detail': 'generic', 'reason': REASON,
             'event_overrides': {'publication': {'push': 'off'}}}
    first = h.command('staff', 'notification.preferences.update', value,
                      revision=h.get('staff', '/api/me/notification-preferences')['revision'])
    change = {**value, 'event_overrides': {'publication': {'push': 'on'}}}
    if kind.endswith('update'):
        return Change('staff', change, bare(first['revision']))
    second = h.command('staff', 'notification.preferences.update', change, revision=first['revision'])
    return Change('staff', {'department_id': h.seed['department_id'], 'version_id': first['version_id'], 'reason': REASON},
                  bare(second['revision']))


def push_ready(h):
    from .test_pwa_push import ready
    ready.__wrapped__(h)
    for prefix, scope in (('sibling_', 'sibling'), ('b_', 'organisation')):  # push is on for the neighbours too
        h.command(prefix + 'admin', 'notification.policy.update', {'department_id': h.seed['neighbours'][scope]['department_id'],
            'push_enabled': True, 'reason': REASON}, revision=1)


@case('push.subscribe', 'push.rotate', 'push.unsubscribe', 'push.test')
def _(h, kind):
    from .test_pwa_push import browser_keys, subscribe
    push_ready(h)
    device, _, payload = subscribe(h)
    if kind == 'push.subscribe':
        return Change('staff', {**payload, 'keys': browser_keys()[1], 'installation_hint': 'test-device-2',
                                'endpoint': payload['endpoint'] + '-second'})
    installation = {'installation_id': device['installation_id']}
    if kind == 'push.rotate':
        return Change('staff', {**payload, **installation, 'endpoint': payload['endpoint'] + '-replaced',
                                'expected_revision': device['revision']})
    return Change('staff', {**installation, 'reason': REASON}, bare(device['revision']) if kind == 'push.unsubscribe' else {})


@case('pwa.system.update')
def _(h, kind):
    return Change('operator', {**s.PwaSystemSettings(enabled=True).model_dump(), 'reason': REASON}, bare(1))


@case('pwa.provider.resume')
def _(h, kind):
    push_ready(h)
    origin = 'https://fcm.googleapis.com'
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.PushProviderState(origin=origin, key_id='test-active', paused=True))
    return Change('operator', {'origin': origin, 'key_id': 'test-active', 'reason': REASON})


@case('calendar_feed.create', 'calendar_feed.revoke', 'calendar_feed.settings')
def _(h, kind):
    if kind.endswith('create'):
        return Change('staff', {'expected_person_id': h.seed['people'][0], 'expected_feed_id': None}, bare(1))
    row = h.command('staff', 'calendar_feed.create', {})
    if kind.endswith('revoke'):
        return Change('staff', {'expected_person_id': h.seed['people'][0], 'expected_feed_id': row['feed_id']}, bare(row['revision']))
    return Change('staff', {'detail': 'event_date'}, {'id': row['feed_id'], 'revision': row['revision']})


@case('planner_view.create', 'planner_view.update', 'planner_view.delete', 'table_view.create')
def _(h, kind):
    if kind == 'table_view.create':
        return Change('staff', view_value('Synthetic view'))
    value = {'name': 'Synthetic planner view', 'definition': {'mode': 'month', 'person_id': h.seed['people'][0]}}
    if kind.endswith('create'):
        return Change('coordinator', value)
    row = h.command('coordinator', 'planner_view.create', value)['view']
    return Change('coordinator', {**value, 'name': 'Synthetic renamed view'} if kind.endswith('update') else {'reason': REASON}, row)


@case('bulk.stage', 'bulk.staged.drop')
def _(h, kind):
    value = {'payload': {'item_kind': 'availability.record', 'reason': REASON, 'items': [{'payload': away(h)}]}}
    if kind == 'bulk.stage':
        return Change('coordinator', value)
    return Change('coordinator', {'reason': REASON}, h.command('coordinator', 'bulk.stage', value)['staged'])


@case('feedback.create')
def _(h, kind):
    return Change('staff', {'kind': 'problem', 'message': 'Synthetic feedback', 'route': '#planner'})


@case('feedback.undo', 'feedback.export_github')
def _(h, kind):
    row = after(h, 'feedback.update')['report']
    return Change('operator', ref(row) if kind.endswith('undo') else {'id': row['id'], 'include_message': True})


# ---- Settings, review routes and rules ----

@case('absence_report.settings')
def _(h, kind):
    return Change('admin', {'document_required': True, 'reason': REASON}, bare(1))


@case('department.bulk_settings')
def _(h, kind):
    return Change('admin', {'bulk_direct_max': 12, 'reason': REASON}, h.get('admin', '/api/me')['department'])


@case('department.create')
def _(h, kind):
    from .test_department_create import payload, token
    value = payload(h, name='Third department (test)')
    return Change('operator', value, fingerprint=token(h, value))


@case('email.settings')
def _(h, kind):
    current = h.get('admin', '/api/email/settings')
    return Change('admin', {'value': {**current['value'], 'sender_name': 'Synthetic sender'}, 'reason': REASON},
                  {'id': h.seed['department_id'], 'revision': current['revision']})


@case('email.microsoft.connect', 'email.microsoft.disconnect')
def _(h, kind):
    from .test_mailboxes import CLIENT, TENANT
    object.__setattr__(h.settings, DATA_KEY_ATTR, '17' * 32)
    with transaction(h.app.state.engine, write=True) as db:
        for department in db.scalars(select(m.Department)):
            department.email_settings = {'m365_enabled': True, 'm365_tenant_id': TENANT, 'm365_client_id': CLIENT}
        if kind.endswith('disconnect'):
            db.add(m.MailboxConnection(department_id=h.seed['department_id'], identity_id=h.seed['identities']['coordinator'],
                                       encrypted_refresh_token='synthetic', configuration_hash='a' * 64))
    return Change('coordinator', {'reason': REASON}, environ={'ROTA_M365_CLIENT_SECRET': 'synthetic-client-secret',
                                                              'ROTA_DATA_KEY': '17' * 32})


@case('score.settings', 'score.settings.rollback')
def _(h, kind):
    department = h.seed['department_id']
    value = {'definition': h.get('admin', '/api/score-settings')['definition'], 'reason': REASON}
    first = h.command('admin', 'score.settings', value, department)
    value['definition'] = {**value['definition'], 'strengths': {'low': 1, 'medium': 4, 'high': 12, 'critical': 30}}
    if kind == 'score.settings':
        return Change('admin', value, {'id': department, 'revision': first['settings']['revision']})
    second = h.command('admin', 'score.settings', value, department, first['settings']['revision'])
    return Change('admin', {'version_id': second['undo']['payload']['version_id'], 'reason': REASON},
                  {'id': department, 'revision': second['settings']['revision']})


@case('review_route.create', 'review_route.update', 'review_route.activate', 'review_route.retire')
def _(h, kind):
    value = {'name': 'Synthetic review', 'purpose': 'swap', 'starts_on': '2020-01-01',
             'definition': {'steps': [{'key': 'clinical', 'label': 'Synthetic review'}]}, 'reason': REASON}
    if kind.endswith('create'):
        return Change('admin', value)
    row = h.command('admin', 'review_route.create', value)['route']
    if kind.endswith('update'):
        return Change('admin', {**value, 'name': 'Synthetic renamed review'}, row)
    if kind.endswith('retire'):
        row = h.command('approver', 'review_route.activate', {'reason': REASON}, row['id'], row['revision'])['route']
    return Change('approver', {'reason': REASON}, row)


@case('policy.withdraw_approval')
def _(h, kind):
    from .test_policy_transition_approvals import settings
    row = h.policy({'kind': 'min_rest', 'hours': 11})
    settings(h, 3)
    h.command('approver', 'policy.retire', {'reason': REASON}, row['id'], row['revision'])
    return Change('approver', {'reason': REASON}, row)


@case('rule.acknowledge', 'rule.unacknowledge')
def _(h, kind):
    value = {**catalogue_rule(h)}
    value['lines'][0]['ends_on'] = '2026-10-20'
    row = h.command('coordinator', 'rule.propose', value)['record']
    h.command('approver', 'policy.activate', {'reason': REASON}, row['id'], row['revision'])
    found = h.get('coordinator', '/api/rules/catalogue')['attention'][0]
    if kind.endswith('unacknowledge'):
        h.command('coordinator', 'rule.acknowledge', {'fingerprints': [found['fingerprint']]})
    return Change('coordinator', {'fingerprints': [found['fingerprint']]})


@case('rule.catalogue.check')
def _(h, kind):
    from .test_rule_catalogue_v2_api import preview
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    h.workspace()
    return Change('approver', {'version': 2, 'plan_hash': preview(h, proof=False)['plan_hash'], 'reason': REASON})


# ---- Score checks and AI providers ----

def scoring(h):
    """On in every department: a neighbour is then refused for the record, not for a switched-off feature."""
    with transaction(h.app.state.engine, write=True) as db:
        for department in db.scalars(select(m.Department)):
            department.score_check_enabled = True


@case('score_import.restore_source', 'score_import.restore', 'score_import.time', 'score_import.profile',
      'score_import.check', 'score_import.update_source', 'score_check.check', 'score_check.update')
def _(h, kind):
    from .test_score_check_frontend_api import change, upload
    scoring(h)
    value = upload(h)
    source, payload = value['sources'][0]['id'], {'import_id': value['id']}
    if kind.endswith('restore_source'):
        value, payload['source_id'] = change(h, value, 'remove_source', source_id=source), source
    elif kind.endswith('restore'):
        value = change(h, value, 'discard')
    elif kind.endswith('update_source'):
        payload |= {'source_id': source, 'group': 'Synthetic group'}
    elif kind.endswith('time'):
        payload['time'] = {'work_hours': 40, 'people': 4}
    elif kind.endswith('profile'):
        payload['profile_id'] = None
    elif kind.startswith('score_check.'):
        payload = {'batch_id': value['id'], **({'name': 'Synthetic renamed import'} if kind.endswith('update') else {})}
    return Change('coordinator', payload, bare(value['revision']))


@case('ai_provider.save', 'ai_provider.key', 'ai_provider.enabled', 'ai_provider.restore', 'ai_provider.test')
def _(h, kind):
    from .test_score_check_ai import enable, profile
    scoring(h)
    row = profile(h, enabled=True)
    if kind.endswith('save'):
        return Change('operator', {'name': 'Synthetic renamed provider', 'kind': 'openai_chat', 'model': 'synthetic-model',
                                   'base_url': 'https://example.com/v1'}, row)
    if kind.endswith('key'):
        return Change('operator', {'profile_id': row['id'], 'api_key': 'fictional-replacement-key'}, bare(row['revision']))
    if kind.endswith('enabled'):
        return Change('operator', {'enabled': True}, bare(h.get('admin', '/api/me')['department']['revision']))
    if kind.endswith('restore'):
        undo = h.command('operator', 'ai_provider.delete', {'reason': REASON}, row['id'], row['revision'])['undo']
        return Change('operator', undo['payload'], {'id': row['id'], 'revision': undo['expected_revision']})
    enable(h)
    return Change('operator', {'reason': REASON}, row)


# ---- Searches the CP-SAT scheduler keeps, agent connections and the GitHub integration ----

@case('job.add_time', 'job.stop_keep_best', 'job.continue')
def _(h, kind):
    from unittest.mock import patch
    from packages.domain import cp_sat
    object.__setattr__(h.settings, 'generation_engine', 'cp_sat')
    _, job = queued(h)
    if kind == 'job.add_time':
        return Change('coordinator', {'minutes': 1, 'reason': REASON}, {'id': job['id']})
    if kind == 'job.stop_keep_best':
        return Change('coordinator', {'reason': REASON}, {'id': job['id']})

    def cancelled(snapshot, *, checkpoint, **_):
        checkpoint({'key': 'saved-checkpoint', 'model': 'synthetic model', 'hint': [1]})
        h.command('coordinator', 'job.cancel', {'reason': REASON}, job['id'])
        return {'status': 'cancelled', 'additions': [], 'removals': []}

    with patch.object(cp_sat, 'generate', cancelled):
        assert h.process_jobs()
    return Change('coordinator', {'reason': REASON}, {'id': job['id']})


@case('agent_grant.revoke')
def _(h, kind):
    from packages.contracts.agent_access import EMPLOYEE_READ
    with transaction(h.app.state.engine, write=True) as db:
        for department in db.scalars(select(m.Department)):
            department.agent_access_enabled = True
        client = m.AgentClient(id='https://agent.example.test/client', name='Synthetic agent',
                               redirect_uris=['http://127.0.0.1/callback'])
        db.add(client)
        db.flush()
        row = m.AgentGrant(organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'],
            identity_id=h.seed['identities']['staff'], person_id=h.seed['people'][0], client_id=client.id,
            resource='https://rota.example.test/agent', scopes=[EMPLOYEE_READ], last_refresh_at=m.now())
        db.add(row)
        db.flush()
        return Change('staff', {'reason': REASON}, {'id': row.id, 'revision': row.revision})


@case('integration.github.connect', 'integration.github.test', 'integration.github.disconnect')
def _(h, kind):
    from apps.api.services import github_integrations
    from .test_github_integrations import KEY, OTHER_TOKEN, REPO, TOKEN
    object.__setattr__(h.settings, DATA_KEY_ATTR, KEY)
    accepted = (github_integrations, 'check_repository', lambda repo, token: (True, None))  # never the real host
    if kind.endswith('connect') and not kind.endswith('disconnect'):
        return Change('operator', {'repo': REPO, 'token': OTHER_TOKEN}, patches=(accepted,), stale={'expected_revision': 7})
    from unittest.mock import patch
    with patch.object(*accepted):
        saved = h.command('operator', 'integration.github.connect', {'repo': REPO, 'token': TOKEN})
    return Change('operator', {'revision': saved['revision']} if kind.endswith('disconnect') else {}, patches=(accepted,),
                  stale={} if kind.endswith('disconnect') else {'expected_revision': saved['revision'] + 1})


@case('score_import.decide', 'score_import.save', 'score_check.decide', 'score_check.undo', 'score_check.save')
def _(h, kind):
    from .test_score_check_frontend_api import check, current, decide, upload
    scoring(h)
    value = upload(h)
    if kind.endswith('save'):
        for section, decision in (('clinic', {'kind': 'confirm', 'location_id': h.seed['locations'][0]}),
                                  ('missing', {'kind': 'acknowledge'})):
            for item in check(h, value)['items']:
                if section in (item['kind'], item['section']):
                    decide(h, value, item, decision)
                    value = current(h, value)
        return Change('coordinator', {'import_id' if kind.startswith('score_import') else 'batch_id': value['id']},
                      bare(value['revision']))
    item = next(item for item in check(h, value)['items'] if item['section'] == 'missing')
    if kind == 'score_import.decide':
        return Change('coordinator', {'import_id': value['id'], 'item_id': item['id'], 'decision': {'kind': 'acknowledge'}},
                      bare(value['revision']))
    if kind == 'score_check.decide':
        return Change('coordinator', {'batch_id': value['id'], 'gap_id': item['id'], 'action': 'acknowledge'}, bare(value['revision']))
    decide(h, value, item, {'kind': 'acknowledge'})
    with transaction(h.app.state.engine) as db:
        decision = db.scalar(select(m.ScoreCheckGapDecision.id).where(m.ScoreCheckGapDecision.batch_id == value['id']))
    return Change('coordinator', {'batch_id': value['id'], 'decision_id': decision}, bare(current(h, value)['revision']))


@case('score_check.auto', 'score_check.benchmark')
def _(h, kind):
    from .test_score_check_benchmark import imported
    scoring(h)
    object.__setattr__(h.settings, 'generation_engine', 'cp_sat')
    workspace = imported(h)
    if kind.endswith('benchmark'):
        return Change('coordinator', {'workspace_ids': [workspace['id']]})
    return Change('coordinator', {'workspace_id': workspace['id']}, bare(workspace['revision']))


# ---- The same kind with a payload that admits other roles: named kind:what ----

DEPARTMENT_RECORDS = frozenset({'admin', 'coordinator'})
PROGRAMME_RECORDS = frozenset({'admin', 'coordinator', 'programme_lead'})


@case('catalogue.create:people', 'catalogue.update:people', 'catalogue.bulk_update:people', 'catalogue.undo_create:people')
def _(h, kind):
    value = {'display_name': 'Synthetic colleague', 'staff_number': 'SYN-0099'}
    if kind == 'catalogue.create:people':
        return Change('coordinator', {'catalogue': 'people', 'reason': REASON, 'value': value}, allowed=DEPARTMENT_RECORDS)
    row = h.configure('people', value, role='coordinator')['record']
    payload = {'catalogue': 'people', 'reason': REASON}
    if kind == 'catalogue.bulk_update:people':
        return Change('coordinator', {**payload, 'items': [ref(row)], 'active': False}, allowed=DEPARTMENT_RECORDS)
    if kind == 'catalogue.update:people':
        payload['value'] = {**value, 'display_name': 'Synthetic renamed colleague'}
    return Change('coordinator', payload, row, allowed=DEPARTMENT_RECORDS)


@case('catalogue.update:department_content', 'catalogue.update:events')
def _(h, kind):
    if kind.endswith('events'):
        from .test_events import event, input_of
        row, catalogue = event(h), 'events'
        value = input_of(row, heading='Synthetic changed event')
    else:
        row, catalogue = notice(h), 'department_content'
        value = {'name': 'Synthetic changed notice', 'description': 'Synthetic', 'starts_on': '2020-01-01',
                 'audience': {'everyone': True}, 'notify': False}
    return Change('coordinator', {'catalogue': catalogue, 'value': value, 'reason': REASON}, row, allowed=DEPARTMENT_RECORDS)


@case('catalogue.create:rotations', 'catalogue.create:programme_memberships')
def _(h, kind):
    r = residency(h)
    if kind.endswith('rotations'):
        return Change('programme_lead', {'catalogue': 'rotations', 'value': r.value, 'reason': REASON}, allowed=PROGRAMME_RECORDS)
    value = {'person_id': h.seed['people'][2], 'programme_id': r.programme['id'], 'starts_on': '2026-11-01', 'ends_on': '2027-11-01'}
    # A lead changes the members they have; a coordinator or admin adds somebody new.
    return Change('coordinator', {'catalogue': 'programme_memberships', 'value': value, 'reason': REASON}, allowed=DEPARTMENT_RECORDS)


@case('job.create:feasibility')
def _(h, kind):
    row, workspace = proposal(h), h.workspace()
    return Change('approver', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': row['id'], 'expected_revision': row['revision']}]}, bare(workspace['revision']),
        allowed=frozenset({'admin', 'coordinator', 'approver'}))


@case('request.decide:withdraw')
def _(h, kind):
    return Change('staff', {'decision': 'withdraw', 'reason': REASON}, leave_request(h), allowed=frozenset(s.ROLE_NAMES))


# ---- The same kind where it changes an earlier record, and so takes that record's revision ----

@case('publication.change:again', 'publication.changes.prepare:again')
def _(h, kind):
    from .test_published_changes import change
    publication = h.publish(draft(h)[0])['publication_id']
    shift, = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    revision = change(h, publication, shift)['workspace']['revision']
    payload = {'reason': REASON, **({'kind': 'cancel', 'shift_id': shift['id']} if kind == 'publication.change:again' else {})}
    return Change('coordinator', payload, {'id': publication, 'revision': revision})


@case('timeline.rotation:move')
def _(h, kind):
    r = residency(h)
    row = h.configure('rotations', r.value)['record']
    return Change('programme_lead', {'action': 'move', 'person_id': row['person_id'], 'rotation_id': row['id'],
        'expected_revision': row['revision'], 'starts_on': '2027-02-01', 'ends_on': '2027-03-01', 'reason': REASON})


@case('person.workload.propose:replacing')
def _(h, kind):
    value = fact_value(h, 'person.workload')
    row = h.command('coordinator', 'person.workload.propose', value)['fact']
    row = h.command('approver', 'person.workload.activate', {'reason': REASON}, row['id'], row['revision'])['fact']
    return Change('coordinator', {**value, 'replaces_id': row['id'], 'expected_revision': row['revision']})
