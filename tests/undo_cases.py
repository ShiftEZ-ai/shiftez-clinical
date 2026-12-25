"""One real change for every entry of the client's Undo registry (api.ts UNDO).

Each case prepares synthetic records and returns the change to make; tests/test_undo_registry.py saves it through the
compiled client, runs the Undo the client offers and compares the stored records with those before the change."""
from dataclasses import dataclass, field
from datetime import timedelta
from json import dumps
from types import SimpleNamespace
import uuid

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity, route

REASON = 'Synthetic change to take back'
CASES = {}


@dataclass
class Change:
    role: str
    payload: dict
    row: dict = field(default_factory=dict)  # the record it targets, with the revision it was read at
    fingerprint: str | None = None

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
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).score_check_enabled = True
    value = upload(h)
    source = {'source_id': value['sources'][0]['id']} if kind.endswith('remove_source') else {}
    return Change('coordinator', {'import_id': value['id'], **source}, bare(value['revision']))


@case('ai_provider.delete')
def _(h, kind):
    from .test_score_check_ai import profile
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).score_check_enabled = True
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
    organisation = h.command('admin', 'organisation.settings', {'settings': {'invitation_days': 7, 'password_reset_hours': 48},
        'reason': REASON}, organisation['id'], organisation['revision'])['organisation']
    return Change('admin', {'organisation_name': 'Synthetic renamed organisation', 'settings': {'invitation_days': 5},
                            'reason': REASON}, organisation)


@case('branding.update', 'branding.undo')
def _(h, kind):
    from datetime import date
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    names = {'app_name': 'Synthetic rota', 'institution_name': 'Synthetic institution', 'reason': REASON}
    saved = bare(h.command('admin', 'branding.update', names, revision=1)['branding']['revision'])
    if kind == 'branding.update':  # from a saved name: the first save stores every default
        return Change('admin', {**names, 'app_name': 'Synthetic second name'}, saved)
    return Change('admin', {'reason': REASON}, saved)


@case('notification.policy.update')
def _(h, kind):
    policy = {'department_id': h.seed['department_id'], 'push_enabled': True, 'reason': REASON}
    revision = h.get('staff', '/api/me/notification-preferences')['policy_revision']
    saved = h.command('admin', kind, {**policy, 'lock_screen_detail': 'event_date'}, revision=revision)
    return Change('admin', {**policy, 'lock_screen_detail': 'generic'}, bare(saved['revision']))


@case('department.leave_balance_settings')
def _(h, kind):
    from .test_leave_balances import configure
    configure(h, 20)
    saved = h.get('admin', '/api/leave-balance-settings')
    configuration = saved['configuration']
    later = {**configuration['allowances'][0], 'person_id': h.seed['people'][0], 'starts_on': '2027-01-01', 'days': 25}
    return Change('admin', {'reason': REASON, 'configuration': {
        **configuration, 'allowances': [*configuration['allowances'], later]}}, bare(saved['revision']))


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


@case('table_view.create')
def _(h, kind):
    # Only a view saved in a built-in one's place has an Undo: it gives the place back.
    return Change('staff', {'table_key': 'planner', 'name': 'Synthetic week', 'definition': {'planner': {'mode': 'week'}, 'look': {'replaces': 'week'}}})


@case('table_view.set_default')
def _(h, kind):
    first, second = view(h), view(h, 'Synthetic second view')
    choice = {'table_key': 'people', 'scope': 'personal', 'clear': False}
    saved = h.command('staff', kind, {**choice, 'view_id': first['id']})['default']
    return Change('staff', {**choice, 'view_id': second['id']}, saved)


# ---- Rules: proposals, activation, retirement and the catalogue ----

def proposal(h, hours=12):
    return h.command('coordinator', 'policy.create', {'name': f'Synthetic rule {hours}', 'owner': 'Synthetic owner',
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
        {'policy_id': row['id'], 'expected_revision': row['revision']} for row in (proposal(h, 12), proposal(h, 24))]})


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
    return Change('coordinator', catalogue_rule(h))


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


FACTS = ('person.workload', 'person.overtime', 'calendar.protection')


@case(*(f'{family}.{action}' for family in FACTS for action in ('propose', 'activate', 'retire')))
def _(h, kind):
    family, action = kind.rsplit('.', 1)
    value = fact_value(h, family)
    if action == 'propose':
        return Change('coordinator', value)
    row = h.command('coordinator', family + '.propose', value)['fact']
    if action == 'retire':
        row = h.command('approver', family + '.activate', {'reason': REASON}, row['id'], row['revision'])['fact']
    return Change('approver', {'reason': REASON}, row)
