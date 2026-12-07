"""Duty staffing proposals retain the active limits until independent approval."""
from copy import deepcopy

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import TypeDefinition
from packages.domain.time import aware
from packages.domain.validation import weakens_type_staffing
from .clock_support import freeze_clock
from .governance_support import identity
from .test_catalogue_preview import preview
from .test_operations import batch, csv_source, mappings

CATALOGUE = 'assignment_types'
PENDING = '/api/rules/duty-staffing-proposals'
REASON = 'Review the synthetic staffing limit'


def definition(minimum=2, maximum=5, **segment):
    return {'requirements': [{'minimum': minimum, 'maximum': maximum, **segment}]}


@pytest.mark.parametrize(('before', 'after', 'weakens'), [
    (definition(), definition(minimum=1), True),
    (definition(), definition(maximum=6), True),
    (definition(), definition(maximum=None), True),
    (definition(0, 0), definition(0, 1), True),
    (definition(), {'requirements': []}, True),
    (definition(), definition(to_minute=180), True),
    (definition(to_minute=180), definition(from_minute=60, to_minute=240), True),
    (definition(), {**definition(), 'maximum_duration_minutes': 360}, True),
    (definition(), {**definition(), 'extra_cover': True, 'extra_cover_unfilled': 'open'}, True),
    (definition(), {**definition(), 'extra_cover': True, 'extra_cover_unfilled': 'gap'}, False),
    ({**definition(0, None), 'lead': {'minimum': 1}},
     {**definition(0, None), 'lead': {'minimum': 1}, 'extra_cover': True}, True),
    ({**definition(), 'extra_cover': True, 'extra_cover_unfilled': 'gap'}, {**definition(), 'extra_cover': True}, True),
    ({**definition(), 'extra_cover': True}, definition(), False),
    ({**definition(), 'extra_cover': True}, {**definition(maximum=6), 'extra_cover': True}, True),
    (definition(), definition(minimum=3, maximum=4), False),
    (definition(), definition(minimum=1, maximum=4), True),
    ({'requirements': [{}]}, definition(minimum=0, maximum=None), True),
    (definition(), {'requirements': [*definition(minimum=2, from_minute=180)['requirements'],
                                    *definition(minimum=2, to_minute=180)['requirements']]}, False),
    ({'requirements': [{**definition()['requirements'][0]}, {'minimum': 4, 'from_minute': 60, 'to_minute': 180}]},
     {'requirements': [{'minimum': 2, 'maximum': 5, 'to_minute': 60},
                       {'minimum': 4, 'maximum': 5, 'from_minute': 60, 'to_minute': 180},
                       {'minimum': 2, 'maximum': 5, 'from_minute': 180}]}, False),
])
def test_effective_duty_staffing_bounds(before, after, weakens):
    original = deepcopy((before, after))
    assert weakens_type_staffing(before, after) is weakens
    assert (before, after) == original


def skilled_definition(*clauses, distinct=False, **segment):
    return definition(capabilities=[{'capability_id': skill, 'minimum': count} for skill, count in clauses],
                      distinct_capability_seats=distinct, **segment)


capability_edits = pytest.mark.parametrize(('before', 'after', 'weakens'), [
    pytest.param(skilled_definition(('first', 1)), skilled_definition(), True, id='remove-clause'),
    pytest.param(skilled_definition(('first', 2)), skilled_definition(('first', 1)), True, id='lower-minimum'),
    pytest.param(skilled_definition(('first', 1)), skilled_definition(('second', 1)), True, id='swap-skill'),
    pytest.param(skilled_definition(('first', 1), ('second', 1), distinct=True),
                 skilled_definition(('first', 1), ('second', 1)), True, id='distinct-seats-off'),
    pytest.param(skilled_definition(('first', 1)), skilled_definition(('first', 2)), False, id='raise-minimum'),
    pytest.param(skilled_definition(('first', 1)), skilled_definition(('first', 1), ('second', 1)), False,
                 id='add-clause'),
    pytest.param(skilled_definition(('first', 2), ('second', 1), distinct=True),
                 skilled_definition(('first', 1), ('second', 2), distinct=True), True, id='mixed-edit'),
    pytest.param(skilled_definition(('first', 1), minimum=0),
                 {**skilled_definition(('first', 1), minimum=0), 'extra_cover': True}, True,
                 id='zero-headcount-to-open-cover'),
    pytest.param(skilled_definition(minimum=0), {**skilled_definition(minimum=0), 'extra_cover': True}, True,
                 id='no-clause-to-open-cover'),
    pytest.param({**skilled_definition(('first', 1), minimum=0), 'extra_cover': True},
                 {**skilled_definition(('first', 2), minimum=0), 'extra_cover': True}, False,
                 id='open-cover-raise-minimum'),
])


@capability_edits
def test_effective_capability_bounds(before, after, weakens):
    original = deepcopy((before, after))
    assert weakens_type_staffing(before, after) is weakens
    assert (before, after) == original


def test_distinct_seat_totals_keep_their_skills_across_overlapping_segments():
    whole_duty = skilled_definition(('first', 1), ('second', 1), ('third', 1))['requirements']

    def seats(*skills):
        return {'requirements': whole_duty + skilled_definition(
            *((skill, 1) for skill in skills), distinct=True, from_minute=60, to_minute=180)['requirements']}

    before = seats('first', 'second')
    assert weakens_type_staffing(before, seats('first', 'third'))
    assert not weakens_type_staffing(before, seats('first', 'second', 'third'))


def duty_type(h, name='Staffing review duty', **fields):
    return h.configure(CATALOGUE, {
        'name': name, 'starts_on': '2020-01-01', 'definition': definition(), **fields})['record']


def edit(duty, minimum=1, maximum=5, **fields):
    value = {key: duty[key] for key in ('name', 'short_code', 'description', 'starts_on', 'ends_on', 'active')}
    return {'catalogue': CATALOGUE, 'value': {**value, 'definition': definition(minimum, maximum), **fields},
            'reason': REASON}


def save(h, duty, payload, *, role='admin', kind='catalogue.update', **options):
    return h.command(role, kind, payload, duty['id'], duty['revision'], **options)


def decide(h, proposal, role='approver', kind='policy.activate', **options):
    return h.command(role, kind, {'catalogue': CATALOGUE, 'reason': 'Independent staffing review'},
                     proposal['id'], proposal['revision'], **options)


def current(h, duty):
    return next(row for row in h.get('admin', '/api/catalogues')[CATALOGUE] if row['id'] == duty['id'])


def test_tightening_applies_and_a_mixed_reduction_waits_as_one_version(h):
    duty = duty_type(h)
    tightened = save(h, duty, edit(duty, 3, 4))['record']
    assert tightened['revision'] == duty['revision'] + 1 and current(h, duty) == tightened
    requested = edit(tightened, 1, 3, name='Revised staffing duty')
    saved = save(h, tightened, requested)
    proposal = saved['staffing_proposal']
    assert saved['record'] == current(h, duty) == tightened
    assert proposal['source_revision'] == tightened['revision'] and proposal['reason'] == REASON
    shown, = h.get('approver', PENDING)['proposals']
    assert shown['proposal'] == proposal and shown['may_approve'] is True
    assert shown['current']['name'] == tightened['name'] and shown['proposed']['name'] == 'Revised staffing duty'
    assert h.get('admin', PENDING)['proposals'][0]['may_approve'] is False
    refused = save(h, tightened, requested, status=409)
    assert refused['error']['code'] == 'PROPOSAL_WAITING'
    assert decide(h, proposal, 'coordinator', status=403)['error']['code'] == 'FORBIDDEN'
    assert decide(h, proposal, 'admin', status=403)['error']['code'] == 'SELF_APPROVAL'
    active = decide(h, proposal)['record']
    assert active['revision'] == tightened['revision'] + 1 and current(h, duty) == active
    assert active['name'] == requested['value']['name']
    assert [active['definition']['requirements'][0][key] for key in ('minimum', 'maximum')] == [1, 3]
    assert h.get('approver', PENDING)['proposals'] == []

    with transaction(h.app.state.engine) as db:
        history = list(db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.object_id == duty['id'],
            m.DefinitionHistory.kind == CATALOGUE).order_by(m.DefinitionHistory.object_revision)))
        assert [row.actor_id for row in history] == [h.seed['identities'][role] for role in ('admin', 'admin', 'approver')]
        assert history[-1].snapshot['staffing_proposal_id'] == proposal['id']
        audit = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id.in_([duty['id'], proposal['id']]))))
        assert {(row.action, row.actor_id, row.reason) for row in audit} >= {
            ('catalogue.update', h.seed['identities']['admin'], REASON),
            ('rule.propose', h.seed['identities']['admin'], REASON),
            ('policy.activate', h.seed['identities']['approver'], 'Independent staffing review')}


@capability_edits
def test_capability_edits_use_staffing_approval_and_audit(h, before, after, weakens):
    capability_ids = {'first': h.seed['capability'], 'second': h.seed['supervisor_capability']}
    before, after = deepcopy((before, after))
    for candidate in (before, after):
        for requirement in candidate['requirements']:
            for clause in requirement['capabilities']:
                clause['capability_id'] = capability_ids[clause['capability_id']]

    duty = duty_type(h, definition=before)
    expected = TypeDefinition.model_validate(after).model_dump(mode='json')
    saved = save(h, duty, edit(duty, definition=after))
    proposed = h.get('approver', PENDING)['proposals']
    if weakens:
        shown, = proposed
        proposal = saved['staffing_proposal']
        assert shown['proposal'] == proposal and proposal['source_revision'] == duty['revision']
        assert shown['proposed']['definition'] == expected
        assert saved['record'] == shown['current'] == current(h, duty) == duty
        activated = decide(h, proposal)['record']
        assert h.get('approver', PENDING)['proposals'] == []
    else:
        assert proposed == [] and 'staffing_proposal' not in saved
        activated = saved['record']
        with transaction(h.app.state.engine) as db:
            audit = db.scalars(select(m.AuditEvent).where(
                m.AuditEvent.target_id == duty['id'], m.AuditEvent.action == 'catalogue.update')).one()
            assert (audit.actor_id, audit.reason) == (h.seed['identities']['admin'], REASON)
    assert activated['definition'] == expected and activated['revision'] == duty['revision'] + 1
    assert current(h, duty) == activated


def test_grant_and_second_sign_in_do_not_authorise_own_staffing_reduction(h, monkeypatch):
    freeze_clock(monkeypatch, aware('2026-10-05T08:00:00+03:00'))
    staff = h.seed['people'][0]
    writer = identity(h, 'staffing-proposer', ['admin', 'approver'], person=staff)
    identity(h, 'staffing-linked-login', ['approver'], person=staff)
    h.command('admin', 'self_approval.grant', {'identity_id': writer, 'actions': ['rule.activate'],
        'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'reason': 'Temporary review cover'})
    duty = duty_type(h)
    payload = edit(duty)
    trial = preview(h, {'kind': 'catalogue.update', 'target_id': duty['id'],
                       'expected_revision': duty['revision'], 'payload': payload}, role='staffing-proposer')
    assert trial['staffing_approval_required'] is True
    assert h.get('approver', PENDING)['proposals'] == [] and current(h, duty)['revision'] == duty['revision']
    proposal = save(h, duty, payload, kind='rule.propose', role='staffing-proposer',
                    expected_fingerprint=trial['source_fingerprint'])['staffing_proposal']
    for username in ('staffing-proposer', 'staffing-linked-login'):
        assert h.get(username, PENDING)['proposals'][0]['may_approve'] is False
        assert decide(h, proposal, username, status=403)['error']['code'] == 'SELF_APPROVAL'
    assert current(h, duty)['revision'] == duty['revision']
    assert decide(h, proposal)['record']['revision'] == duty['revision'] + 1


def test_new_revision_invalidates_pending_staffing_and_decline_allows_a_new_proposal(h):
    duty = duty_type(h)
    proposal = save(h, duty, edit(duty))['staffing_proposal']
    tightened = save(h, duty, edit(duty, 3))['record']
    assert decide(h, proposal, status=409)['error']['code'] == 'STALE_REVISION'
    assert h.get('approver', PENDING)['proposals'] == []
    first = save(h, tightened, edit(tightened))['staffing_proposal']
    decide(h, first, kind='policy.decline')
    assert decide(h, first, status=409)['error']['code'] == 'WORKFLOW_STATE'
    second = save(h, tightened, edit(tightened))['staffing_proposal']
    assert second['source_revision'] == first['source_revision'] and second['revision'] > first['revision']
    assert current(h, duty)['revision'] == tightened['revision']


def test_catalogue_bulk_reduction_is_pending_and_undo_withdraws_it(h):
    duty = duty_type(h)
    reply = h.command('admin', 'catalogue.bulk_update', {'catalogue': CATALOGUE,
        'items': [{'id': duty['id'], 'revision': duty['revision']}],
        'set': {'definition': definition(maximum=None)}, 'reason': REASON})
    assert reply['records'] == []
    proposed, = reply['staffing_proposals']
    assert proposed['source_revision'] == current(h, duty)['revision'] == duty['revision']
    assert current(h, duty)['definition']['requirements'][0]['maximum'] == 5
    h.command('admin', **reply['undo'])
    assert h.get('approver', PENDING)['proposals'] == [] and current(h, duty)['revision'] == duty['revision']


def test_bulk_undo_of_tightening_requests_approval(h):
    duty = duty_type(h)
    forward = h.command('admin', 'bulk.apply', {'item_kind': 'catalogue.update', 'reason': REASON,
        'items': [{'target_id': duty['id'], 'expected_revision': duty['revision'], 'payload': edit(duty, 3)}]})
    tightened = forward['items'][0]['record']
    assert tightened['revision'] == duty['revision'] + 1
    undone = h.command('admin', **forward['undo'])
    assert undone['items'][0]['result'] == 'waiting'
    proposal = undone['items'][0]['results'][0]['staffing_proposal']
    assert proposal['source_revision'] == tightened['revision']
    assert current(h, duty)['definition']['requirements'][0]['minimum'] == 3
    assert decide(h, proposal)['record']['definition']['requirements'][0]['minimum'] == 2


def test_rota_import_captures_current_staffing_with_a_reduction_pending(h):
    duty = duty_type(h)
    save(h, duty, edit(duty))
    workspace = h.workspace()
    source = csv_source([['type', 'location', 'service', 'person', '2026-10-05T08:00:00+03:00',
                          '2026-10-05T12:00:00+03:00', 'false']])
    uploaded = batch(h, workspace, source)
    mapping = {**mappings(h, [h.seed['people'][0]])[0], 'assignment_type_id': duty['id']}
    result = h.command('coordinator', 'import.apply', {'batch_id': uploaded['id'], 'workspace_id': workspace['id'],
        'mappings': [mapping], 'reason': REASON}, revision=workspace['revision'])
    session, = h.detail(result['workspace'])['shifts']
    assert session['type_revision'] == duty['revision']
    assert session['type_snapshot']['definition']['requirements'][0]['minimum'] == 2
