import pytest
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from sqlalchemy import event, select

from apps.api import commands, models as m, snapshots
from apps.api.db import transaction
from apps.api.main import create_app
from apps.api.services.jobs import require_latest_run
from apps.worker.main import JOB_LEASE_SECONDS, claim_job, prepare_deferred_generation, process_one
from tests.test_events import event as calendar_event, event_type, freeze_clock, repeat
from tests.test_generation_population import scope
from tests.test_planning_groups_drafts import REASON, group, integrated, settings, tree


DATABASES = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]


@pytest.fixture
def snapshot_builds(monkeypatch):
    builds = []
    build = snapshots._domain_snapshot

    def counted(db, *args, **kwargs):
        builds.append(bool(db.connection().info.get('rota_write')))
        return build(db, *args, **kwargs)

    monkeypatch.setattr(snapshots, '_domain_snapshot', counted)
    return builds


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('empty', [False, True])
def test_population_queue_checks_scope_off_writer(h, snapshot_builds, empty, monkeypatch):
    from packages.domain.time import aware

    freeze_clock(monkeypatch, lambda: aware('2026-10-03T06:00:00+00:00'))
    calendar_event(h, event_type(h, blocks_duties=True), repeat=repeat(), repeat_until='2026-10-19')
    workspace = h.shift(h.workspace(), people=[])['workspace']
    snapshot_builds.clear()
    selection = scope('tags', 'No matching intake') if empty else scope('person_ids', h.seed['people'][0])
    reply = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'generation', 'generation_scope': selection,
    }, revision=workspace['revision'], status=422 if empty else 200)
    if empty:
        assert reply['error']['code'] == 'INVALID_SCOPE'
    else:
        assert reply['job']['status'] == 'queued'
    assert snapshot_builds == [False]


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_group_queue_rechecks_moved_inputs_off_writer(h, snapshot_builds, monkeypatch):
    workspace, _, group = integrated(h)
    snapshot_builds.clear()
    write = commands.retry_write
    moved = False

    def advance_inputs(engine, operation, **kwargs):
        nonlocal moved
        if kwargs.get('context', {}).get('command_kind') == 'job.create' and not moved:
            with transaction(engine, write=True) as db:
                db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
            moved = True
        return write(engine, operation, **kwargs)

    monkeypatch.setattr(commands, 'retry_write', advance_inputs)
    job = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'generation', 'planning_group_version_id': group['id'], 'lookahead': 'none',
    }, revision=workspace['revision'])['job']
    assert moved
    assert job['status'] == 'queued'
    assert snapshot_builds == [False, False]


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('kind', ['job.continue', 'job.create'], ids=['group_continue', 'inferred_group_queue'])
@pytest.mark.parametrize('change', ['none', 'authority', 'inputs'])
def test_generation_prepares_implicit_admission_before_first_writer(h, snapshot_builds, monkeypatch, kind, change):
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings)
    people = h.seed['people']
    workspace, _, selected = integrated(h, membership=tree(*people))
    settings(h, group_lookahead='none')
    engine = h.app.state.engine
    payload = {'workspace_id': workspace['id'], 'kind': 'generation'}
    previous_id = None
    if kind == 'job.continue':
        previous = h.command('coordinator', 'job.create', {**payload, 'planning_group_version_id': selected['id']},
                             revision=workspace['revision'])['job']
        assert process_one(engine, settings=h.settings, scheduler=lambda *_args, **_kwargs: {'status': 'needs_more_time'})
        previous_id = previous['id']

    snapshot_builds.clear()
    writer_entries = []
    write = commands.retry_write

    def open_writer(engine, operation, **kwargs):
        if kwargs.get('context', {}).get('command_kind') == kind:
            writer_entries.append(len(snapshot_builds))
            if change == 'authority' and len(writer_entries) == 1:
                group(h, people=people, owner='admin', primary_priority=5)
            elif change == 'inputs':
                with transaction(engine, write=True) as db:
                    db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        return write(engine, operation, **kwargs)

    monkeypatch.setattr(commands, 'retry_write', open_writer)
    status = {'none': 200, 'authority': 403, 'inputs': 409}[change]
    if previous_id is None:
        reply = h.command('coordinator', kind, payload, revision=workspace['revision'], status=status)
    else:
        reply = h.command('coordinator', kind, {'reason': REASON}, previous_id, status=status)

    assert writer_entries == {'none': [1], 'authority': [1, 2], 'inputs': [1, 2, 3]}[change]
    assert snapshot_builds == [False] * len(writer_entries)
    expected_ids = {previous_id} if previous_id else set()
    if change == 'none':
        assert reply['job']['status'] == 'queued'
        expected_ids.add(reply['job']['id'])
    else:
        assert reply['error']['code'] == {'authority': 'GROUP_GENERATION_SCOPE', 'inputs': 'STALE_INPUTS'}[change]
    with transaction(engine) as db:
        assert set(db.scalars(select(m.Job.id).where(m.Job.workspace_id == workspace['id'],
                                                    m.Job.kind == 'generation'))) == expected_ids


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_unscoped_queue_does_not_load_shifts(h):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    statements = []
    engine = h.app.state.engine

    def counted(conn, _cursor, sql, *_args):
        if conn.info.get('rota_write') and 'shifts.type_snapshot' in sql:
            statements.append(sql)

    event.listen(engine, 'before_cursor_execute', counted)
    try:
        reply = h.command('coordinator', 'job.create', {
            'workspace_id': workspace['id'], 'kind': 'generation',
        }, revision=workspace['revision'])
    finally:
        event.remove(engine, 'before_cursor_execute', counted)
    assert reply['job']['status'] == 'queued'
    assert statements == []


def test_companion_roles_are_acquired_and_versioned_in_an_ordinary_draft(h):
    from packages.domain.conditions import cover_trigger_ids
    from packages.domain.input_manifest import feasibility_token

    workspace = h.workspace()
    person = h.seed['people'][0]
    binding = {'identity_id': h.seed['identities']['staff'], 'role': 'credentialer',
               'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'reason': 'Synthetic dated role'}
    first_grant = h.command('admin', 'role.grant', binding)['record']
    rule = {'kind': 'minimum_cover', 'minimum': 1, 'when_conditions': {
        'conditions': [{'field': 'roles', 'values': [binding['role']]}]}}
    h.policy(rule, workspace_id=workspace['id'])
    workspace = h.refresh_draft_baseline(h.detail(workspace)['workspace'])
    before = h.snapshot(workspace)
    first = {'start': '2026-10-04T08:00:00+02:00'}
    next_day = {'start': '2026-10-05T08:00:00+02:00'}
    assert cover_trigger_ids(before, rule, first, [person]) == {person}
    assert cover_trigger_ids(before, rule, next_day, [person]) == set()

    h.command('admin', 'role.grant', {**binding, 'starts_on': binding['ends_on'], 'ends_on': None})
    after = h.snapshot(workspace)
    assert cover_trigger_ids(after, rule, next_day, [person]) == {person}
    assert feasibility_token(before) != feasibility_token(after)
    assert after['input_manifest']['dirty_hint']['input_revision'] > before['input_manifest']['dirty_hint']['input_revision']
    key = f"staffing_roles:{workspace['department_id']}"
    assert set(after['input_manifest']['sources'][key]['facts']) == {'digest'}
    workspace = h.shift(workspace, people=h.seed['people'][1:2])['workspace']
    issued = h.publish(workspace)
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, issued['publication_id'])
        assert publication.snapshot['staffing_role_bindings'] == after['staffing_role_bindings']
    h.command('admin', 'role.revoke', {'reason': 'Synthetic role ended'}, first_grant['id'], first_grant['revision'])
    frozen = h.snapshot(issued['workspace'])
    assert frozen['staffing_role_bindings'] == after['staffing_role_bindings']
    assert cover_trigger_ids(frozen, rule, first, [person]) == {person}
    read = h.get('coordinator', f"/api/publications/{issued['publication_id']}")
    assert 'staffing_role_bindings' not in read['snapshot']


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_generation_role_lookup_is_dated_and_read_only(h):
    from packages.domain.conditions import rule_holds, scope_segments
    from packages.domain.time import aware

    workspace = h.workspace()
    person_id = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        binding = db.scalar(select(m.RoleBinding).where(
            m.RoleBinding.identity_id == h.seed['identities']['staff'], m.RoleBinding.role == 'staff'))
        binding.starts_on, binding.ends_on = date(2026, 10, 4), date(2026, 10, 5)
    with transaction(h.app.state.engine) as db:
        bindings = snapshots.generation_role_bindings(db, db.get(m.Workspace, workspace['id']))
    data = {'organisation': {'timezone': 'UTC'}, 'generation_role_bindings': bindings}
    original = deepcopy(data)
    morning = aware('2026-10-04T08:00:00+00:00'), aware('2026-10-04T12:00:00+00:00')
    tomorrow = tuple(at + timedelta(days=1) for at in morning)
    assert rule_holds(data, person_id, None, *morning)('roles') == {'staff'}
    assert rule_holds(data, person_id, None, *tomorrow)('roles') == set()
    start = aware('2026-10-03T20:00:00+00:00')
    begins = aware('2026-10-04T00:00:00+00:00')
    ends = aware('2026-10-05T00:00:00+00:00')
    role_scope = scope('roles', 'staff')
    assert list(scope_segments(data, role_scope, person_id, None, start, tomorrow[1])) == [
        (start, begins, False), (begins, ends, True), (ends, tomorrow[1], False)]
    without_roles = {'organisation': data['organisation']}
    assert list(scope_segments(without_roles, role_scope, person_id, None, start, tomorrow[1])) == [
        (start, tomorrow[1], False)]
    assert data == original


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('control', ['continue', 'lease_retry'])
@pytest.mark.parametrize('population_moved', [False, True])
def test_implicit_group_selection_stays_implicit_after_preparation(h, control, population_moved):
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings)
    owned, overlapping, stays = h.seed['people'][:3]
    group(h, people=[overlapping], owner='admin', primary_priority=5)
    workspace, shift, selected = integrated(h, membership=tree(owned, overlapping, stays))
    settings(h, group_lookahead='none')
    payload = {'workspace_id': workspace['id'], 'kind': 'generation',
               'planning_group_version_id': selected['id']}
    refused = h.command('coordinator', 'job.create', {**payload,
        'generation_scope': {'conditions': tree(owned, overlapping)}},
        revision=workspace['revision'], status=403)
    assert refused['error']['code'] == 'GROUP_GENERATION_SCOPE'
    engine = h.app.state.engine
    with transaction(engine) as db:
        assert db.scalar(select(m.Job.id).where(m.Job.workspace_id == workspace['id'],
                                                m.Job.kind == 'generation')) is None
    queued = h.command('coordinator', 'job.create', payload, revision=workspace['revision'])['job']
    with transaction(engine, write=True) as db:
        claim = claim_job(db)
    original = deepcopy(claim['input']['generation_request'])
    assert 'generation_scope' not in original
    prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, queued['id'])
        assert set(row.input_snapshot['planning_population'][shift['id']]) == {owned, stays}
        if control == 'continue':
            row.status, row.completed_at, row.result = 'succeeded', m.now(), {'status': 'needs_more_time'}
        else:
            row.heartbeat_at = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 1)
    if population_moved:
        group(h, people=[owned], owner='admin', primary_priority=5)
    if control == 'continue':
        response = h.command('coordinator', 'job.continue', {'reason': REASON}, queued['id'],
                             status=403 if population_moved else 200)
        if population_moved:
            assert response['error']['code'] == 'GROUP_GENERATION_SCOPE'
            with transaction(engine) as db:
                assert list(db.scalars(select(m.Job.id).where(m.Job.workspace_id == workspace['id'],
                                                              m.Job.kind == 'generation'))) == [queued['id']]
            return
        target = response['job']
    else:
        target = queued

    def scheduler(*_args, **_kwargs):
        assert not population_moved
        return {'status': 'needs_more_time'}

    assert process_one(engine, settings=h.settings, scheduler=scheduler)
    with transaction(engine) as db:
        row = db.get(m.Job, target['id'])
        expected = ('failed', 'GROUP_GENERATION_SCOPE') if population_moved else ('succeeded', None)
        assert (row.status, row.error_code) == expected
        assert row.attempts == (2 if control == 'lease_retry' else 1)
        assert row.input_snapshot['_generation_request'] == original


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_scope_run_supersedes_only_after_worker_authority(h):
    workspace, _, selected = integrated(h)
    settings(h, group_lookahead='none')
    engine = h.app.state.engine
    payload = {'workspace_id': workspace['id'], 'kind': 'generation',
               'planning_group_version_id': selected['id'],
               'generation_scope': scope('person_ids', h.seed['people'][0])}
    older = h.command('coordinator', 'job.create', payload, revision=workspace['revision'])['job']
    with transaction(engine, write=True) as db:
        claim = claim_job(db)
    prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, older['id'])
        row.status, row.completed_at, row.result = 'succeeded', m.now(), {'status': 'candidate_feasible'}
    newer = h.command('coordinator', 'job.create', payload, revision=workspace['revision'])['job']
    with transaction(engine) as db:
        pending = db.get(m.Job, newer['id'])
        assert pending.supersedes == []
        assert pending.read_metadata['_generation_authority_pending'] is True
        require_latest_run(db, db.get(m.Job, older['id']))
    with transaction(engine, write=True) as db:
        claim = claim_job(db)
    prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine) as db:
        admitted = db.get(m.Job, newer['id'])
        assert admitted.supersedes == [older['id']]
        assert '_generation_authority_pending' not in admitted.read_metadata
        require_latest_run(db, admitted)

def test_generation_scope_fields_refuse_outside_and_accept_owned_population(h):
    from datetime import date
    from packages.contracts.schemas import GENERATION_SCOPE_FIELDS
    from tests.governance_support import identity

    own, outside = h.seed['people'][:2]
    identity(h, 'generation_scope_outside', ['operator'], person=outside)
    starts_on, ends_on = date(2020, 1, 1), date(2026, 10, 7)
    with transaction(h.app.state.engine, write=True) as db:
        department_id = h.seed['department_id']
        own_category = m.Category(department_id=department_id, name='Owned scope category', starts_on=starts_on,
                                  ends_on=ends_on, active=True)
        outside_category = m.Category(department_id=department_id, name='Outside scope category', starts_on=starts_on,
                                      ends_on=ends_on, active=True)
        own_capability = m.Capability(department_id=department_id, name='Owned scope capability', starts_on=starts_on,
                                      ends_on=ends_on, active=True)
        outside_capability = m.Capability(department_id=department_id, name='Outside scope capability',
                                          starts_on=starts_on, ends_on=ends_on, active=True)
        own_programme = m.Programme(department_id=department_id, name='Owned scope programme', starts_on=starts_on,
                                    ends_on=ends_on, active=True)
        outside_programme = m.Programme(department_id=department_id, name='Outside scope programme', starts_on=starts_on,
                                        ends_on=ends_on, active=True)
        db.add_all([own_category, outside_category, own_capability, outside_capability, own_programme, outside_programme])
        db.flush()
        own_cohort = m.Cohort(department_id=department_id, programme_id=own_programme.id, name='Owned scope cohort',
                              starts_on=starts_on, ends_on=ends_on)
        outside_cohort = m.Cohort(department_id=department_id, programme_id=outside_programme.id,
                                 name='Outside scope cohort', starts_on=starts_on, ends_on=ends_on)
        own_rotation_type = m.RotationType(department_id=department_id, name='Owned scope rotation', starts_on=starts_on,
                                           ends_on=ends_on, active=True)
        outside_rotation_type = m.RotationType(department_id=department_id, name='Outside scope rotation',
                                               starts_on=starts_on, ends_on=ends_on, active=True)
        own_service = m.Service(department_id=department_id, name='Owned scope service', starts_on=starts_on,
                                ends_on=ends_on, active=True)
        outside_service = m.Service(department_id=department_id, name='Outside scope service', starts_on=starts_on,
                                    ends_on=ends_on, active=True)
        own_tag = m.Tag(department_id=department_id, name='Owned scope tag', labels=['people'])
        outside_tag = m.Tag(department_id=department_id, name='Outside scope tag', labels=['people'])
        db.add_all([own_cohort, outside_cohort, own_rotation_type, outside_rotation_type,
                    own_service, outside_service, own_tag, outside_tag])
        db.flush()
        db.add_all([
            m.Membership(department_id=department_id, person_id=own, category_id=own_category.id,
                         starts_on=starts_on, ends_on=ends_on),
            m.Membership(department_id=department_id, person_id=outside, category_id=outside_category.id,
                         starts_on=starts_on, ends_on=ends_on),
            m.CapabilityGrant(department_id=department_id, person_id=own, capability_id=own_capability.id,
                              granted_by=h.seed['identities']['credentialer'], evidence='Synthetic scope evidence',
                              starts_on=starts_on, ends_on=ends_on),
            m.CapabilityGrant(department_id=department_id, person_id=outside, capability_id=outside_capability.id,
                              granted_by=h.seed['identities']['credentialer'], evidence='Synthetic scope evidence',
                              starts_on=starts_on, ends_on=ends_on),
            m.ProgrammeMembership(department_id=department_id, person_id=own, programme_id=own_programme.id,
                                  starts_on=starts_on, ends_on=ends_on),
            m.ProgrammeMembership(department_id=department_id, person_id=outside, programme_id=outside_programme.id,
                                  starts_on=starts_on, ends_on=ends_on),
            m.Rotation(department_id=department_id, person_id=own, cohort_id=own_cohort.id,
                       rotation_type_id=own_rotation_type.id, service_id=own_service.id,
                       starts_on=starts_on, ends_on=ends_on),
            m.Rotation(department_id=department_id, person_id=outside, cohort_id=outside_cohort.id,
                       rotation_type_id=outside_rotation_type.id, service_id=outside_service.id,
                       starts_on=starts_on, ends_on=ends_on),
            m.Eligibility(department_id=department_id, person_id=own, service_id=own_service.id,
                          starts_on=starts_on, ends_on=ends_on),
            m.Eligibility(department_id=department_id, person_id=outside, service_id=outside_service.id,
                          starts_on=starts_on, ends_on=ends_on),
            m.TagMember(department_id=department_id, tag_id=own_tag.id, kind='people', member_id=own,
                        starts_on=starts_on, ends_on=ends_on),
            m.TagMember(department_id=department_id, tag_id=outside_tag.id, kind='people', member_id=outside,
                        starts_on=starts_on, ends_on=ends_on),
        ])

    workspace, _, _ = integrated(h, people=[])
    settings(h, group_lookahead='none')
    values = {
        'category_ids': (own_category.id, outside_category.id),
        'capability_ids': (own_capability.id, outside_capability.id),
        'programme_ids': (own_programme.id, outside_programme.id),
        'rotation_type_ids': (own_rotation_type.id, outside_rotation_type.id),
        'cohort_ids': (own_cohort.id, outside_cohort.id),
        'tags': (own_tag.name, outside_tag.name),
        'person_ids': (own, outside),
        'eligible_service_ids': (own_service.id, outside_service.id),
        'roles': ('staff', 'operator'),
    }
    assert set(values) == set(GENERATION_SCOPE_FIELDS)
    for field in GENERATION_SCOPE_FIELDS:
        for value, status in zip((values[field][1], values[field][0]), (403, 200)):
            result = h.command('coordinator', 'job.create', {
                'workspace_id': workspace['id'], 'kind': 'generation',
                'generation_scope': {'conditions': {'match': 'all', 'conditions': [
                    {'field': field, 'values': [value]}]}},
            }, revision=workspace['revision'], status=status)
            if status == 200:
                assert result['job']['status'] == 'queued'
                h.command('coordinator', 'job.cancel', {'reason': 'Synthetic scope parity case'},
                          result['job']['id'], result['job']['revision'])
