"""What a duty type itself requires is read from today's lists in an open draft, whatever its rules say (#4592).

One entry for each requirement of the contract that names a list, and one for each field of a room and of a resource pool.
The draft was made before the entry ended (or before it came back); it answers like a draft made today, both ways. Safety
keeps the stricter of both where the table says so. A new requirement or field fails here until somebody says whose it is.
"""
from functools import partial
from typing import get_args

import pytest

from packages.contracts.schemas import CATALOGUE_SCHEMAS
from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from .legacy_lead import historical_type
from .test_todays_lists import room, step
from .test_todays_lists_published import catalogue, list_entry, publication, publish
from .test_template_scheduler_audit import use_cp_sat

both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
DAYS = tuple((f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00') for day in (5, 6))
SEAT = {'requirements': [{'minimum': 1, 'maximum': None}]}
LEAD = {'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': []}


def supervised(h, skill, **more):
    """One trainee and one supervisor; the entry belongs to the first person: the supervisor's skill, or the trainee's programme."""
    first, second = h.seed['people'][:2]
    h.trainee, h.supervisor = (first, second) if more else (second, first)
    h.command('coordinator', 'membership.create', {'person_id': h.trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    return {'supervision': {'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': skill, 'trainees_per_supervisor': 1, **more}}


# requirement: (list, the duty type's part for an entry, which answer an older draft gives)
NEEDS = {
    'allowed_category_ids': ('rank', lambda h, ident: {'allowed_category_ids': [ident]}, 'today'),
    'required_programme_ids': ('programme', lambda h, ident: {'required_programme_ids': [ident]}, 'today'),
    'programme_required': ('programme', lambda h, ident: {'programme_required': True}, 'today'),
    'requirements.capabilities': ('skill', lambda h, ident: {'requirements': [{'minimum': 1, 'maximum': None, 'capabilities': [
        {'capability_id': ident, 'minimum': 1}]}]}, 'today'),
    'lead.capability_ids': ('skill', lambda h, ident: {'lead': {**LEAD, 'capability_ids': [ident]}}, 'today'),
    'lead.category_ids': ('rank', lambda h, ident: {'lead': {**LEAD, 'category_ids': [ident]}}, 'today'),
    'lead.conditions': ('programme', lambda h, ident: {'lead': {**LEAD, 'conditions': {'match': 'all', 'conditions': [
        {'field': 'programme_ids', 'op': 'any', 'values': [ident]}]}}}, 'today'),
    'supervision.capability_id': ('skill', lambda h, ident: supervised(h, ident), 'today'),
    'supervision.programme_required': ('programme', lambda h, ident: supervised(h, h.seed['supervisor_capability'], programme_required=True), 'today'),
    'allowed_location_type_ids': ('room type', lambda h, ident: {'allowed_location_type_ids': [ident]}, 'today'),
    'resources.resource_pool_id': ('pool limit', lambda h, ident: {'resources': [{'resource_pool_id': ident, 'units': 1}]}, 'today'),
    'resources.resource_pool_id (the room moves)': ('pool room', lambda h, ident: {'resources': [{'resource_pool_id': ident, 'units': 1}]}, 'today'),
}
# Named in the contract, tested elsewhere or without a list of its own to change.
ELSEWHERE = {
    'supervision.trainee_category_ids': 'either list, the stricter: test_a_trainee_by_either_list_still_needs_a_supervisor',
}
SMALLER = 'the smaller of both: test_draft_catalogue_safety.py'
LABEL = 'no check reads it'
VALIDITY = "today's: test_draft_catalogue_safety.py"
HOURS = "the draft's in its check, both at the publish check (#5011)"
# Whose value a check of an open draft reads, for each field of a room and of a pool.
FIELDS = {
    'locations': {'name': LABEL, 'short_code': LABEL, 'starts_on': VALIDITY, 'ends_on': VALIDITY, 'active': VALIDITY, 'calendar_id': HOURS,
                  'capacity': 'the smaller of both, a decision of its own (#5012)',
                  'location_type_id': "today's: allowed_location_type_ids", 'parent_id': "today's: resources.resource_pool_id"},
    'resource_pools': {'name': LABEL, 'description': LABEL, 'starts_on': VALIDITY, 'ends_on': VALIDITY, 'active': VALIDITY, 'calendar_id': HOURS, 'capacity': SMALLER,
                       'location_id': "today's: resources.resource_pool_id"},
}


def named_fields(model, prefix=''):
    """Every field of the contract that holds the id of a list entry, or conditions."""
    for name, field in model.model_fields.items():
        text = str(field.annotation)
        inner = [part for arg in (field.annotation, *get_args(field.annotation)) for part in (arg, *get_args(arg))
                 if isinstance(part, type) and hasattr(part, 'model_fields') and part.__name__ != 'Conditions']
        if name.endswith(('_id', '_ids')) or name in ('programme_required', 'conditions') or 'Conditions' in text:
            yield prefix + name
        for part in inner:
            yield from named_fields(part, prefix + name + '.')


def test_every_requirement_that_names_a_list_is_decided_here():
    definition = CATALOGUE_SCHEMAS['assignment_types'].model_fields['definition'].annotation
    found = {name.replace('requirements.capabilities.capability_id', 'requirements.capabilities') for name in named_fields(definition)}
    assert found == {name.split(' ')[0] for name in NEEDS} | ELSEWHERE.keys()


@pytest.mark.parametrize('kind', FIELDS)
def test_every_field_of_a_room_and_of_a_pool_is_decided_here(kind):
    assert CATALOGUE_SCHEMAS[kind].model_fields.keys() == FIELDS[kind].keys()


def entry_of(h, kind):
    if kind in ('pool limit', 'pool room'):
        area, leave, join = list_entry(h, 'area')
        area = area['conditions']['conditions'][0]['values'][0]
        value = {'name': 'Synthetic pool', 'capacity': 2, 'starts_on': '2020-01-01'}
        pool = h.configure('resource_pools', {**value, 'location_id': area})['record']['id']
        if kind == 'pool room':
            return pool, leave, join
        other = h.configure('locations', {'name': 'Synthetic other area', 'location_type_id': room(h)['location_type_id'],
                                          'starts_on': '2020-01-01', 'capacity': 50})['record']['id']

        def limited(ident):
            h.configure('resource_pools', {**value, 'location_id': ident}, pool, catalogue(h, 'resource_pools', pool)['revision'])
        return pool, lambda: limited(other), lambda: limited(area)
    if kind != 'room type':
        scope, leave, join = list_entry(h, kind)
        return scope['conditions']['conditions'][0]['values'][0], leave, join
    # The room gets another kind; the draft does not even know that kind yet.
    suited = h.configure('location_types', {'name': 'Synthetic suited rooms', 'starts_on': '2020-01-01'})['record']['id']

    def becomes(ident):
        now = room(h)
        fields = ('name', 'parent_id', 'calendar_id', 'capacity', 'short_code', 'starts_on', 'ends_on')
        h.configure('locations', {**{key: now[key] for key in fields if key in now}, 'location_type_id': ident}, now['id'], now['revision'])
    becomes(suited)
    return suited, lambda: becomes(h.configure('location_types', {'name': 'Synthetic other rooms', 'starts_on': '2020-01-01'})['record']['id']), lambda: becomes(suited)


def duty_type(h, part):
    value = {'name': 'Synthetic demanding duty', 'starts_on': '2020-01-01', 'definition': {'maximum_duration_minutes': 960, **SEAT, **part}}
    return historical_type(h, value)['id'] if h.lead else h.configure('assignment_types', value)['record']['id']


def rota(h, name, duty):
    made = h.workspace(name, '2026-10-04', '2026-10-18')
    who = [{'person_id': h.seed['people'][0], **({'team_lead': True} if h.lead else {})}]
    if h.trainee:
        who = [{'person_id': h.trainee, 'participation': 'trainee'}, {'person_id': h.supervisor, 'participation': 'supervisor'}]
    for start, end in DAYS:
        made = h.shift(made, start, end, typ=duty, seed_restricted=True,
                       people=[{**row, 'start': start, 'end': end} for row in who])['workspace']
    return made


def said(h, made):
    rows = finding_observations(h.lifecycle(h.detail(made)['workspace'], 'validate')['validation'])
    return sorted({(row['code'], str(row.get('person_id'))) for row in rows if row['severity'] == 'error'})


def refreshed(h, made):
    return h.refresh_draft_baseline(h.detail(made)['workspace'])


def setting(h, need, part=True):
    kind, asked, _ = NEEDS[need]
    ident, leave, join = entry_of(h, kind)
    h.lead, h.trainee = need.startswith('lead.'), None
    return duty_type(h, asked(h, ident) if part else {}), leave, join


@pytest.mark.parametrize('change', ['ends', 'comes back'])
@pytest.mark.parametrize('need', NEEDS)
def test_an_older_draft_answers_like_a_new_one(h, need, change):
    duty, leave, join = setting(h, need)
    old = rota(h, 'Old', duty)
    assert said(h, old) == []
    leave()
    if change == 'comes back':
        old = refreshed(h, old)
        join()
    after, new = said(h, old), None
    try:
        new = rota(h, 'New', duty)
    except AssertionError as refused:
        assert change == 'ends', refused  # a new draft does not even take the person or the room
    if new:
        assert after == said(h, new), (after, said(h, new))
    assert bool(after) == (change == 'ends'), after
    assert ('refused' in step(h, old, 'submit')) == (change == 'ends')
    if change == 'ends':
        assert said(h, refreshed(h, old)) == after


# The requirements an open draft did not read from today's lists before this change.
REPAIRED = ('required_programme_ids', 'programme_required', 'supervision.programme_required', 'allowed_location_type_ids',
            'resources.resource_pool_id', 'resources.resource_pool_id (the room moves)')
PROGRAMMES = [need for need in REPAIRED if NEEDS[need][0] == 'programme']
SAYS = {**dict.fromkeys(PROGRAMMES, 'NOT_ELIGIBLE'), 'allowed_location_type_ids': 'LOCATION_TYPE',
        'resources.resource_pool_id': 'RESOURCE_LOCATION', 'resources.resource_pool_id (the room moves)': 'RESOURCE_LOCATION'}


def errors_everywhere(h, made):
    """Every error that a reader of the published rota gives, whatever rule or duty type it comes from."""
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.snapshots import domain_snapshot
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, made['id'])
        checks = {flag: evaluate(domain_snapshot(db, row, operational=flag)) for flag in (False, True)}
    checks['stored'] = made['validation']
    checks['coverage page'] = h.get('coordinator', f'/api/publications/{publication(h, made)[0]}/coverage')['evaluation']
    found = {name: sorted({row['code'] for row in finding_observations(check) if row['severity'] == 'error'}) for name, check in checks.items()}
    causes = h.get('coordinator', f"/api/workspaces/{made['id']}/fix-list")['causes']
    musts = [cause for cause in causes if cause['level'] == 'must']
    return {**found, 'fix list': sorted({key.split('|')[0] for cause in musts for key in cause['finding_keys'] or [cause['title']]})}


def alerted(h, made):
    """Whether the coordinators would be told that a duty of the published rota needs cover."""
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services.published_cover_alerts import short_duties
    with transaction(h.app.state.engine) as db:
        return bool(short_duties(db, db.get(m.Workspace, made['id']), db.query(m.Shift).filter_by(workspace_id=made['id']).all()))


@both
@pytest.mark.parametrize('made_on', ['older lists', "today's lists"])
@pytest.mark.parametrize('need', REPAIRED)
def test_a_published_rota_answers_alike_whenever_its_draft_was_made(h, need, made_on):
    """The entry came back before publishing and leaves again afterwards. Every read says the same, whether the draft was made
    before it came back or after. A programme is read as published, except by the live coverage, which asks who may do the
    duty today. A booked room and a pool are read as they are today, by every fresh check."""
    duty, leave, join = setting(h, need)
    old = rota(h, 'Old', duty) if made_on == 'older lists' else None
    leave()
    old = old and refreshed(h, old)
    join()
    made = publish(h, old or rota(h, 'Fresh', duty))
    assert ('checked_lists' in publication(h, made)[1]['fairness_qualification']) == (made_on == 'older lists')
    first = errors_everywhere(h, made)
    assert not any(first.values()), first
    before = publication(h, made)
    leave()
    after = errors_everywhere(h, h.detail(made)['workspace'])
    speaking = {True, 'coverage page'} if need in PROGRAMMES else {False, True, 'coverage page', 'fix list'}
    assert {name for name, found in after.items() if found} == speaking and all(SAYS[need] in after[name] for name in speaking), after
    assert publication(h, made) == before


@pytest.mark.parametrize('need', ['allowed_category_ids', *PROGRAMMES])
def test_the_live_coverage_speaks_for_a_programme_as_for_a_rank(h, need):
    """Whoever stops being one of those a duty is for is named by the live coverage, and by no other read of the published
    rota. The cover alert speaks where a place is then short; a trainee without a programme leaves none open."""
    duty, leave, _ = setting(h, need)
    made = publish(h, rota(h, 'Published', duty))
    assert not any(errors_everywhere(h, made).values()) and not alerted(h, made)
    before = publication(h, made)
    leave()
    after = errors_everywhere(h, h.detail(made)['workspace'])
    assert {name for name, found in after.items() if found} == {True, 'coverage page'}, after
    assert after[True] == after['coverage page'] and 'NOT_ELIGIBLE' in after[True]
    assert alerted(h, made) == ('COVERAGE_GAP' in after[True]) == (not need.startswith('supervision.'))
    assert publication(h, made) == before


@both
@pytest.mark.parametrize('need', PROGRAMMES)
def test_what_a_duty_type_asks_after_publishing_is_not_asked_of_the_published_rota(h, need):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.snapshots import domain_snapshot
    ident, leave, _ = entry_of(h, 'programme')
    h.lead, h.trainee = False, None
    asked = NEEDS[need][1](h, ident)
    duty = duty_type(h, {key: {**value, 'programme_required': False} for key, value in asked.items() if key == 'supervision'})
    made = publish(h, rota(h, 'Published', duty))
    before = publication(h, made)
    leave()
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.AssignmentType, duty)
        now = {**row.definition, **asked, **({'supervision': {**row.definition['supervision'], 'programme_required': True}} if 'supervision' in asked else {})}
        row.definition, row.revision = now, row.revision + 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    after = errors_everywhere(h, h.detail(made)['workspace'])
    # Any change of a duty type is noted as such, in the check that compares definitions and in its Fix list.
    noted = {False, 'fix list'}
    assert after == {name: ['TYPE_VERSION_CHANGED'] if name in noted else [] for name in after} and noted < after.keys(), after
    assert not alerted(h, made) and publication(h, made) == before
    # The same duties under the new definition: the check does find somebody without a programme.
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, made['id']), operational=True)
        data['shifts'] = [{**row, 'type_snapshot': {**row['type_snapshot'], 'definition': now}} for row in data['shifts'] if row.get('assignment_type_id') == duty]
        assert 'NOT_ELIGIBLE' in {row['code'] for row in finding_observations(evaluate(data)) if row['severity'] == 'error'}


@pytest.mark.parametrize('need', REPAIRED)
def test_a_change_between_approval_and_publishing_is_checked_first(h, need):
    duty, leave, _ = setting(h, need)
    made = rota(h, 'Waiting', duty)
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver')] == ['accepted'] * 2
    leave()
    assert h.detail(made)['review_progress']['stale_inputs'] is True
    assert 'refused' in step(h, made, 'publish')


# A room that moves already made every approval in it wait, for its own dates and those of the places around it.
@pytest.mark.parametrize('need', [need for need in REPAIRED if NEEDS[need][0] != 'pool room'])
def test_an_approval_does_not_wait_where_no_duty_type_asks(h, need):
    duty, leave, _ = setting(h, need, part=False)
    made = rota(h, 'Waiting', duty)
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver')] == ['accepted'] * 2
    leave()
    assert h.detail(made)['review_progress']['stale_inputs'] is False
    assert step(h, made, 'publish') == 'accepted'


@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
@pytest.mark.parametrize('change', ['ends', 'comes back'])
@pytest.mark.parametrize('need', ['required_programme_ids', 'allowed_location_type_ids', 'resources.resource_pool_id',
                                  'resources.resource_pool_id (the room moves)'])
def test_both_schedulers_fill_an_older_draft_only_where_a_new_one_may_be_filled(h, need, change, engine):
    from apps.worker.main import process_one
    if engine == 'cp_sat':
        use_cp_sat(h)
    duty, leave, join = setting(h, need)
    old = h.shift(h.workspace('Old', '2026-10-04', '2026-10-18'), *DAYS[0], typ=duty, people=[])['workspace']
    leave()
    if change == 'comes back':
        old = refreshed(h, old)
        join()

    def placed():
        now = h.detail(old)['workspace']
        job = h.command('coordinator', 'job.create', {'workspace_id': now['id'], 'kind': 'generation',
                        'generation_options': {'mode': 'fill_gaps'}}, revision=now['revision'])['job']
        assert process_one(h.app.state.engine, settings=h.settings,
                           **({'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}))
        return h.get('coordinator', '/api/jobs/' + job['id'])['job']
    job = placed()
    added = {row['participant']['person_id'] for row in (job.get('result') or {}).get('additions') or ()}
    assert bool(added) == (change == 'comes back'), (job['status'], job.get('error_code'), added)
    if change == 'comes back':
        assert job['result_stale'] is False
        leave()
        assert h.get('coordinator', '/api/jobs/' + job['id'])['job']['result_stale'] is True
