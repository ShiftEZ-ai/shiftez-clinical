"""GET /api/home: role-scoped counts and short lists, cheap at department scale."""
from packages.domain.time import now as clock_now
import random
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import coverage
import pytest
from sqlalchemy import insert

from apps.api import models as m
from apps.api.auth import SESSION_EVENT_REASONS
from apps.api.db import transaction
from packages.domain.quotas import METRIC_VERSION
from .governance_support import add_department_people, identity, other_department_person, swap_automation, transition
from .test_staff_swaps import source_pair

# What each role may be told about (the union for a person holding several roles).
ALLOWED = {
    'staff': {'my_swaps'},
    'coordinator': {'blocking', 'resubmit', 'overlap', 'open_places', 'ready_to_submit', 'unchecked', 'to_publish',
                    'leave_conflicts', 'patterns', 'swaps_to_apply', 'no_rank', 'rule_problems', 'archived_worked'},
    'approver': {'reviews', 'to_publish', 'requests', 'rules', 'exceptions', 'rule_problems'},
    'programme_lead': {'reviews', 'rotations_soon', 'rule_problems'},
    'credentialer': {'no_eligibility'},
    'auditor': {'in_review', 'self_approved', 'failed_notifications', 'failed_runs', 'rule_problems'},
    'operator': {'failed_notifications', 'failed_runs', 'self_approved', 'feedback'},
}


def keys(reply):
    return {i['key'] for i in reply['attention']}


def counts(reply):
    return {i['key']: i['count'] for i in reply['attention']}


def test_roles_see_only_their_work(h):
    me = h.seed['people'][0]
    w = h.shift(h.workspace('Home draft'), people=[])['workspace']  # one session nobody is on yet
    request = h.command('staff', 'request.create', {'person_id': me, 'start': '2026-10-06T09:00:00+02:00',
        'end': '2026-10-06T12:00:00+02:00', 'private_reason': 'Private family arrangement'})['record']
    h.command('coordinator', 'policy.create', {'name': 'Home proposed rule', 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 3}, 'scope': {}, 'severity': 'mandatory'}})
    identity(h, 'programme', ['programme_lead'])
    for role in ('staff', 'coordinator', 'approver', 'credentialer', 'auditor', 'operator', 'programme'):
        reply = h.get(role, '/api/home')
        allowed = ALLOWED['programme_lead' if role == 'programme' else role]
        assert keys(reply) <= allowed, (role, keys(reply))
        assert all(i['count'] > 0 for i in reply['attention'])
    approver = {i['key']: i for i in h.get('approver', '/api/home')['attention']}
    assert approver['requests']['count'] == 1 and approver['rules']['count'] == 1
    # A row says which: the person and times of the first requests, the rule's name and who proposed it, nothing private.
    sample = approver['requests']['sample']
    assert [(r['person'], r['kind'], r['start'][:10]) for r in sample] == [('Staff 01(test)', 'leave', '2026-10-06')]
    assert set(sample[0]) == {'person', 'person_id', 'kind', 'start', 'end'}
    assert approver['rules']['sample'] == [{'name': 'Home proposed rule', 'by': 'Coordinator · Demo'}]
    assert keys(h.get('coordinator', '/api/home')) & {'unchecked', 'blocking'}
    item = next(i for i in h.get('coordinator', '/api/home')['attention'] if i.get('rota_id'))
    assert item['rota_id'] == w['id'] and item['rota_name'] == 'Home draft'
    # Staff read their own requests (latest first), never a private reason.
    mine = h.get('staff', '/api/home')['my_requests']
    assert [r['id'] for r in mine] == [request['id']] and mine[0]['status'] == 'submitted' and 'private_reason' not in mine[0]
    assert h.get('approver', '/api/home')['my_requests'] == []  # no linked person
    # Recent changes only for those who read the audit log.
    assert h.get('auditor', '/api/home')['recent_changes'] and not h.get('coordinator', '/api/home')['recent_changes']
    # An administrator holds the department roles: their union, ordered by priority, each kind once.
    admin = h.get('admin', '/api/home')['attention']
    assert len({i['key'] for i in admin}) == len(admin)
    assert 'requests' in {i['key'] for i in admin} and {i['key'] for i in admin} & {'unchecked', 'blocking'}


def test_self_approved_row_opens_decisions_the_reader_may_read(h):
    """A planner who decides their own work holds no audit role, yet Home's Self-approved decisions row is theirs: it counts their
    own decisions and the self-approved view lists exactly those; audit readers keep the department's; nobody else's."""
    def grant(**subject):
        return h.command('admin', 'self_approval.grant', {'actions': ['rule.activate', 'rota.approve'], 'starts_on': '2026-01-01',
                         'ends_on': '2027-01-01', 'reason': 'Only one approver this quarter', **subject})['permission']
    grant(identity_id=h.seed['identities']['admin'])  # the only admin granting themselves: self-approved
    identity(h, 'owner', ['coordinator', 'approver'])
    grant(identity_id=h.seed['identities']['owner'])
    rule = h.command('owner', 'policy.create', {'name': 'Own rest rule', 'owner': 'QA', 'source': 'Home self-approval test',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'min_rest', 'hours': 11}}})['record']
    h.command('owner', 'policy.activate', {'reason': 'Reviewed with the clinical lead by phone'}, rule['id'], rule['revision'])
    everyone = {e['id']: e['actor_id'] for e in h.get('auditor', '/api/audit?self_approved=true')['events']}
    assert sorted(everyone.values()) == sorted([h.seed['identities']['admin'], h.seed['identities']['owner']])
    assert counts(h.get('owner', '/api/home'))['self_approved'] == 1
    reply = h.get('owner', '/api/audit?self_approved=true')
    assert [e['actor_id'] for e in reply['events']] == [h.seed['identities']['owner']] and reply['people'] == []
    # Naming someone else does not widen it; the rest of the audit log stays with audit readers.
    other = h.seed['identities']['admin']
    assert h.get('owner', f'/api/audit?self_approved=true&actor_id={other}')['events'] == reply['events']
    assert h.client('owner').get('/api/audit').status_code == 403
    assert h.client('owner').get('/api/audit.csv?self_approved=true').status_code == 403
    for who in ('admin', 'auditor'):
        assert counts(h.get(who, '/api/home'))['self_approved'] == 2
    # A role that decided nothing for itself is told nothing and reads nothing.
    assert 'self_approved' not in keys(h.get('coordinator', '/api/home'))
    assert h.get('coordinator', '/api/audit?self_approved=true')['events'] == []
    assert h.client('staff').get('/api/audit').status_code == 403


def test_home_cache_is_scoped_to_the_actor(h):
    leave_type = h.get('staff', '/api/leave-types')['leave_types'][0]['id']
    request = h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'leave',
        'leave_type_id': leave_type, 'start': '2026-10-06T09:00:00+02:00',
        'end': '2026-10-06T12:00:00+02:00', 'private_reason': 'Actor cache probe'})['record']
    own = h.get('staff', '/api/home')['my_requests']
    coordinator = h.get('coordinator', '/api/home')['my_requests']
    assert request['id'] in {row['id'] for row in own}
    assert request['id'] not in {row['id'] for row in coordinator}


def test_coordinator_home_keeps_last_fix_summary_for_a_stale_draft(h):
    from tests.test_be18_command_latency import edit, worker_up

    w = h.shift(h.workspace('Stale Home draft'), people=[])['workspace']
    before = next(row for row in h.get('coordinator', '/api/home')['attention'] if row.get('rota_id') == w['id'])
    assert before['checked'] is True
    before_checked_at = before['fix_list']['summary']['checked_at']
    shift = h.detail(w)['shifts'][0]
    worker_up(h)
    saved = edit(h, w, shift, [{'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}])
    assert saved['validation']['scope'] == 'command_changes'

    rows = [row for row in h.get('coordinator', '/api/home')['attention'] if row.get('rota_id') == w['id']]
    assert len(rows) == 1
    row = rows[0]
    assert row['checked'] is False
    assert row['fix_list']['summary']['checked_at'] == before_checked_at


def test_home_keeps_a_checked_draft_current_after_role_grant_and_revoke(h):
    workspace = h.shift(h.workspace())['workspace']
    h.lifecycle(workspace, 'validate')
    path = f"/api/home/rotas?start={workspace['starts_on']}&end={workspace['ends_on']}"

    def checked_fingerprint():
        attention = [row for row in h.get('coordinator', '/api/home')['attention'] if row.get('rota_id') == workspace['id']]
        timeline = h.get('coordinator', path)['workspaces']
        detail = h.detail(workspace)
        assert detail['workspace']['validation_current'] is True
        assert [(row['key'], row['checked']) for row in attention] == [('ready_to_submit', True)]
        assert [(row['id'], row['health']['fresh']) for row in timeline] == [(workspace['id'], True)]
        return detail['current_fingerprint']

    before = checked_fingerprint()
    binding = h.command('admin', 'role.grant', {'identity_id': h.seed['identities']['staff'], 'role': 'coordinator',
        'starts_on': '2020-01-01', 'reason': 'Synthetic temporary access'})['record']
    assert checked_fingerprint() == before
    h.command('admin', 'role.revoke', {'reason': 'End synthetic temporary access'}, binding['id'], binding['revision'])
    assert checked_fingerprint() == before


def test_home_marks_a_checked_draft_stale_after_a_role_change_that_a_cover_trigger_reads(h):
    # No duty-blocking events: only the cover trigger reads roles.
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'when_conditions': {
        'conditions': [{'field': 'roles', 'values': ['coordinator']}]}})
    workspace = h.shift(h.workspace())['workspace']
    path = f"/api/home/rotas?start={workspace['starts_on']}&end={workspace['ends_on']}"

    def checked():
        attention = {row['checked'] for row in h.get('coordinator', '/api/home')['attention'] if row.get('rota_id') == workspace['id']}
        [fresh] = [row['health']['fresh'] for row in h.get('coordinator', path)['workspaces'] if row['id'] == workspace['id']]
        current = h.detail(workspace)['workspace']['validation_current']
        assert attention == {current} and fresh is current
        return current

    h.lifecycle(h.detail(workspace)['workspace'], 'validate')
    assert checked() is True
    binding = h.command('admin', 'role.grant', {'identity_id': h.seed['identities']['staff'], 'role': 'coordinator',
        'starts_on': '2020-01-01', 'reason': 'Synthetic temporary access'})['record']
    assert checked() is False
    h.lifecycle(h.detail(workspace)['workspace'], 'validate')
    assert checked() is True
    h.command('admin', 'role.revoke', {'reason': 'End synthetic temporary access'}, binding['id'], binding['revision'])
    assert checked() is False


def test_home_lists_each_unchecked_draft_as_its_own_attention_row(h):
    drafts = [h.workspace(f'Unchecked draft {index}') for index in range(3)]
    # New drafts are checked on creation. A live safety-rule change makes those checks stale.
    h.policy({'kind': 'min_rest', 'hours': 11})
    rows = [row for row in h.get('coordinator', '/api/home')['attention'] if row['key'] == 'unchecked']

    assert {row['rota_id'] for row in rows} == {draft['id'] for draft in drafts}
    assert all(row['count'] == 1 and row['checked'] is False for row in rows)


def test_home_counts_only_decisions_this_person_may_take(h):
    """Their own leave request, weekly availability and proposed rule are not theirs to decide (the commands refuse them
    without a self-approval permission), so Home does not offer them; someone else's are offered."""
    me = h.seed['people'][0]
    identity(h, 'staff-approver', ['staff', 'approver', 'coordinator'], me)
    h.command('staff-approver', 'request.create', {'person_id': me, 'start': '2026-10-06T09:00:00+02:00',
        'end': '2026-10-06T12:00:00+02:00', 'private_reason': 'Own request'})
    h.command('staff-approver', 'availability_pattern.propose', {'person_id': me, 'weekdays': [1], 'start_time': '08:00',
        'end_time': '12:00', 'starts_on': '2026-10-04'})
    h.command('staff-approver', 'policy.create', {'name': 'Own proposed rule', 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 3}, 'scope': {}, 'severity': 'mandatory'}})
    mine = keys(h.get('staff-approver', '/api/home'))
    assert not mine & {'requests', 'patterns', 'rules'}, mine
    other = counts(h.get('approver', '/api/home'))
    assert other['requests'] == 1 and other['rules'] == 1
    assert counts(h.get('coordinator', '/api/home'))['patterns'] == 1


def test_a_rota_months_ahead_waits_on_home_for_whoever_may_review_it(h):
    _check_distant_rota_review(h)


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_a_distant_rota_waits_for_the_eligible_reviewer_on_postgres(h):
    _check_distant_rota_review(h)


def _check_distant_rota_review(h):
    """A submitted rota three months ahead is outside Home's near-dates window, yet the Schedule offers it for review:
    Home offers it too, to the approver only, and offers it to publish once approved."""
    identity(h, 'programme', ['programme_lead'])
    identity(h, 'planner-approver', ['coordinator', 'approver'])
    start = clock_now().date() + timedelta(days=99)

    def submitted(name, role, day):
        at = lambda hour: f'{day.isoformat()}T{hour:02}:00:00+02:00'
        w = h.command(role, 'workspace.create', {'name': name, 'starts_on': day.isoformat(),
                      'ends_on': (day + timedelta(days=7)).isoformat()})['workspace']
        w = h.shift(w, start=at(8), end=at(12), role=role)['workspace']
        return h.lifecycle(w, 'submit', role=role)['workspace']

    # Whoever made the rota may not approve it, however far its month: Home follows the same rule.
    own = submitted('Own far rota', 'planner-approver', start + timedelta(days=35))
    progress = h.get('planner-approver', '/api/workspaces/' + own['id'])['review_progress']
    assert not progress['can_decide'] and progress['decision_reason'] == 'SELF_APPROVAL'
    far = submitted('Far review rota', 'coordinator', start)
    # A revision change alone leaves review current, including on Home's first read.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    review = next(i for i in h.get('approver', '/api/home')['attention'] if i['key'] == 'reviews')
    assert review['rota_id'] == far['id'] and review['rota_name'] == 'Far review rota'
    assert review['rota_ids'] == [far['id'], own['id']]
    assert h.get('approver', '/api/workspaces/' + far['id'])['review_progress']['can_decide']
    for role in ('coordinator', 'programme', 'staff'):
        assert 'reviews' not in keys(h.get(role, '/api/home')), role
    attention = h.get('planner-approver', '/api/home')['attention']
    mine = next((i for i in attention if i['key'] == 'reviews'), None)
    assert mine and mine['count'] == 1 and mine['rota_id'] == far['id'], attention
    approved = h.lifecycle(far, 'approve', role='approver')['workspace']
    assert approved['status'] == 'approved'
    publish = next(i for i in h.get('approver', '/api/home')['attention'] if i['key'] == 'to_publish')
    assert publish['rota_id'] == far['id']


def test_people_attention_counts_only_active_people_with_the_relevant_gap(h):
    missing_eligibility = h.configure('people', {'display_name': 'Active eligibility gap'})['record']
    missing_rank = h.configure('people', {'display_name': 'Active rank gap'})['record']
    inactive = h.configure('people', {'display_name': 'Inactive both gaps', 'active': False})['record']
    h.configure('people', {'display_name': 'No department membership'})
    h.command('coordinator', 'membership.create', {'person_id': missing_eligibility['id'],
        'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    with transaction(h.app.state.engine, write=True) as db:
        former_rank = m.Category(department_id=h.seed['department_id'], name='Ended rank',
                                 starts_on=date(2020, 1, 1), ends_on=date(2026, 10, 3))
        db.add(former_rank)
        db.flush()
        db.add_all([m.Membership(department_id=h.seed['department_id'], person_id=pid,
                    category_id=former_rank.id, starts_on=date(2020, 1, 1))
                    for pid in (missing_rank['id'], inactive['id'])])
    h.command('credentialer', 'eligibility.create', {'person_id': missing_rank['id'],
        'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
    for role, expected in [('admin', {'no_eligibility', 'no_rank'}),
                           ('credentialer', {'no_eligibility'}), ('coordinator', {'no_rank'})]:
        counts = {item['key']: item['count'] for item in h.get(role, '/api/home')['attention']
                  if item['key'] in {'no_eligibility', 'no_rank'}}
        assert counts == dict.fromkeys(expected, 1)


def test_no_eligibility_ignores_people_linked_only_to_another_department(h):
    before = {role: counts(h.get(role, '/api/home')).get('no_eligibility', 0) for role in ('admin', 'credentialer')}
    other_department_person(h)
    other_department_person(h, eligible=True)
    assert {role: counts(h.get(role, '/api/home')).get('no_eligibility', 0) for role in ('admin', 'credentialer')} == before
    # The same direct write into this department is counted, so the unchanged total is not a cached read.
    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=h.seed['organisation_id'], display_name='Fictional local eligibility gap')
        db.add(person)
        db.flush()
        db.add(m.Membership(department_id=h.seed['department_id'], person_id=person.id,
                            category_id=h.seed['category'], starts_on=date(2020, 1, 1)))
    assert {role: counts(h.get(role, '/api/home')).get('no_eligibility', 0) for role in ('admin', 'credentialer')} == {
        role: count + 1 for role, count in before.items()}


def test_decided_and_offered_work_moves_between_people(h):
    me = h.seed['people'][0]
    request = h.command('staff', 'request.create', {'person_id': me, 'start': '2026-10-06T09:00:00+02:00',
        'end': '2026-10-06T12:00:00+02:00', 'private_reason': 'Private'})['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approved for cover'}, request['id'], request['revision'])
    assert 'requests' not in keys(h.get('approver', '/api/home'))
    assert h.get('staff', '/api/home')['my_requests'][0]['status'] == 'approved'
    pattern = {'person_id': me, 'weekdays': [1], 'start_time': '08:00', 'end_time': '12:00', 'starts_on': '2026-10-04', 'note': 'School run'}
    h.command('staff', 'availability_pattern.propose', pattern)
    assert counts(h.get('coordinator', '/api/home'))['patterns'] == 1
    assert 'patterns' not in keys(h.get('approver', '/api/home'))


def test_swap_rows_name_both_people_and_the_offered_duty(h):
    start = (clock_now() + timedelta(days=3)).astimezone(timezone(timedelta(hours=2))).replace(hour=8, minute=0, second=0, microsecond=0)
    day = start.date().isoformat()
    w = h.shift(h.workspace('Home swap rota', day, (start.date() + timedelta(days=7)).isoformat()),
                start.isoformat(), (start + timedelta(hours=4)).isoformat())['workspace']
    w = h.shift(w, (start + timedelta(days=1)).isoformat(), (start + timedelta(days=1, hours=4)).isoformat(),
                people=[h.seed['people'][1]])['workspace']
    publication = h.publish(w)['publication_id']
    other = h.seed['people'][1]
    identity(h, 'colleague', ['staff'], other)
    duty = h.get('staff', '/api/swaps/options')['assignments'][0]
    h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': duty['assignment_id'], 'recipient_person_id': other,
                                      'expires_at': (clock_now() + timedelta(days=1)).isoformat(), 'reason': 'Private family matter'})
    item = next(i for i in h.get('colleague', '/api/home')['attention'] if i['key'] == 'my_swaps')
    assert item['count'] == 1
    assert item['sample'] == [{'proposer': 'Staff 01(test)', 'recipient': 'Staff 02(test)', 'proposer_id': h.seed['people'][0],
                               'recipient_id': other, 'start': item['sample'][0]['start'], 'end': item['sample'][0]['end']}]
    assert datetime.fromisoformat(item['sample'][0]['start']) == start  # the offered duty, never the message
    assert 'my_swaps' not in keys(h.get('staff', '/api/home'))  # the proposer waits; nothing needs them yet


def agreed_home_swap(h):
    publication, first, second, _ = source_pair(h)
    row = h.command('staff', 'swap.offer', {
        'publication_id': publication, 'assignment_id': first, 'recipient_person_id': h.seed['people'][1],
        'expires_at': (clock_now() + timedelta(hours=1)).isoformat(), 'reason': 'Offer a duty swap',
    })['swap']
    row = transition(h, row, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'Offer a duty in return'})['swap']
    return transition(h, row, 'confirm')['swap']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_home_keeps_one_action_for_an_actionable_swap_amendment(h):
    swap_automation(h, prepare=False, publish=False)
    original = h.workspace('A separate rota', '2026-10-03', '2026-10-04')
    separate_start = '2026-10-03T12:00:00+02:00'
    original = h.shift(original, separate_start, '2026-10-03T14:00:00+02:00')['workspace']
    publication = h.publish(original)['publication_id']
    swap = agreed_home_swap(h)
    assert swap['status'] == 'accepted' and swap['workspace_id'] is None
    assert counts(h.get('admin', '/api/home'))['swaps_to_apply'] == 1

    prepared = transition(h, swap, 'prepare', 'coordinator')['workspace']
    swap_amendment = h.lifecycle(prepared, 'submit')['workspace']
    unrelated = h.workspace('Separate amendment', '2026-10-03', '2026-10-04', base=publication)
    unrelated = h.lifecycle(unrelated, 'submit')['workspace']

    source = h.get('coordinator', '/api/publications/' + publication)['snapshot']
    other = h.command('staff', 'swap.offer', {
        'kind': 'give', 'publication_id': publication, 'assignment_id': source['shifts'][0]['participants'][0]['id'],
        'recipient_person_id': h.seed['people'][1], 'expires_at': (clock_now() + timedelta(hours=2)).isoformat(),
        'reason': 'Offer a separate duty',
    })['swap']
    other = transition(h, other, 'accept', 'staff_two')['swap']
    other = transition(h, other, 'confirm')['swap']
    assert other['status'] == 'accepted' and other['workspace_id'] is None

    def admin_attention():
        return {item['key']: item for item in h.get('admin', '/api/home')['attention']}

    for workspace in (swap_amendment, unrelated):
        assert h.get('admin', '/api/workspaces/' + workspace['id'])['review_progress']['can_decide']
    admin = admin_attention()
    assert admin['reviews']['count'] == 2 and admin['reviews']['rota_id'] == unrelated['id']
    assert admin['swaps_to_apply']['count'] == 2

    h.lifecycle(unrelated, 'approve', 'approver')
    assert h.get('admin', '/api/workspaces/' + swap_amendment['id'])['review_progress']['can_decide']
    admin = admin_attention()
    assert admin['reviews']['count'] == 1 and admin['reviews']['rota_id'] == swap_amendment['id']
    remaining = admin['swaps_to_apply']
    assert remaining['count'] == 1
    assert datetime.fromisoformat(remaining['sample'][0]['start']) == datetime.fromisoformat(separate_start)
    coordinator = counts(h.get('coordinator', '/api/home'))
    assert coordinator['swaps_to_apply'] == 2 and 'reviews' not in coordinator
    approver = counts(h.get('approver', '/api/home'))
    assert approver['reviews'] == 1 and 'swaps_to_apply' not in approver
    assert not keys(h.get('staff', '/api/home')) & {'reviews', 'swaps_to_apply'}


def test_empty_department(h):
    with transaction(h.app.state.engine, write=True) as db:
        dept = m.Department(organisation_id=h.seed['organisation_id'], name='Empty department')
        db.add(dept)
        db.flush()
        dept_id = dept.id
    for role in ('coordinator', 'approver', 'auditor', 'credentialer'):
        identity(h, 'empty-' + role, [role], department=dept_id)
        reply = h.get('empty-' + role, '/api/home')
        assert reply['my_requests'] == []
        assert reply['recent_changes'] == []
        assert not keys(reply), (role, reply)
    assert h.get('empty-coordinator', '/api/home')['rotas'] == 0
    assert h.get('empty-credentialer', '/api/home')['rotas'] is None


def test_home_reuses_revision_keyed_result_and_invalidates_after_write(h, monkeypatch):
    from apps.api.services import home as home_service
    calls = 0
    original = home_service._home_uncached

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(home_service, '_home_uncached', counted)
    first = h.get('coordinator', '/api/home')
    second = h.get('coordinator', '/api/home')
    assert second == first and calls == 1
    h.command('coordinator', 'policy.create', {'name': 'Cache invalidation rule', 'owner': 'Test owner',
        'source': 'Scale test', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 3}, 'scope': {}, 'severity': 'mandatory'}})
    h.get('coordinator', '/api/home')
    assert calls == 2


def test_home_cache_stamp_tracks_validation_job_status_without_revision_or_audit(h):
    w = h.shift(h.workspace('Home check liveness'), people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'},
                    revision=w['revision'])['job']

    def summary():
        return next(row for row in h.get('coordinator', '/api/home')['attention']
                    if row.get('rota_id') == w['id'])['fix_list']['summary']

    assert summary()['check_status'] == 'queued'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job['id']).status = 'running'
    assert summary()['check_status'] == 'running'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job['id']).status = 'failed'
    failed = summary()
    assert failed['checking'] is False and failed['check_status'] == 'failed'


def test_summary_etag_tracks_worker_liveness_without_a_write(h):
    w = h.shift(h.workspace('Summary liveness'), people=[])['workspace']
    worker_id = 'summary-etag-worker-' + str(uuid.uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id=worker_id, started_at=clock_now(), last_seen_at=clock_now()))
    path = f"/api/workspaces/{w['id']}/summary"
    client = h.client('coordinator')
    running = client.get(path)
    assert running.status_code == 200 and running.json()['worker_liveness'] == 'running'
    assert client.get(path, headers={'If-None-Match': running.headers['etag']}).status_code == 304
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.WorkerHeartbeat, worker_id).last_seen_at = clock_now() - timedelta(
            seconds=h.settings.worker_heartbeat_max_age_seconds + 1)
    stale = client.get(path, headers={'If-None-Match': running.headers['etag']})
    assert stale.status_code == 200 and stale.json()['worker_liveness'] == 'not_responding'
    assert client.get(path, headers={'If-None-Match': stale.headers['etag']}).status_code == 304


def test_recent_changes_filters_auth_before_limiting_and_keeps_department_scope(h):
    now, actor = clock_now(), h.seed['identities']['staff']
    person = h.seed['people'][0]
    auth_ids = {str(uuid.uuid4()) for _ in range(45)}
    sessions = {event_id: str(uuid.uuid4()) for event_id in auth_ids}
    actions = list(SESSION_EVENT_REASONS)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Other department')
        db.add(other)
        db.flush()
        db.execute(insert(m.AuditEvent), [{'department_id': h.seed['department_id'], 'actor_id': actor,
            'action': 'shift.updated', 'created_at': now - timedelta(minutes=60 + n), 'reason': 'Synthetic change',
            'detail': {}, 'correlation_id': f'change-{n}'} for n in range(45)])
        db.execute(insert(m.AuditEvent), [{'id': event_id, 'department_id': h.seed['department_id'],
            'actor_id': actor, 'target_id': sessions[event_id], 'action': actions[n % len(actions)],
            'created_at': now - timedelta(minutes=n),
            'reason': SESSION_EVENT_REASONS[actions[n % len(actions)]],
            'detail': {'person_id': person, 'identity_id': actor, 'session_id': sessions[event_id]}, 'correlation_id': f'auth-{n}'}
            for n, event_id in enumerate(sorted(auth_ids))])
        db.add(m.AuditEvent(department_id=other.id, actor_id=actor, action='shift.updated',
            created_at=now + timedelta(minutes=1), reason='Other department change', detail={}, correlation_id='foreign'))
    for role in ('admin', 'operator', 'auditor'):
        recent = h.get(role, '/api/home')['recent_changes']
        assert [row['correlation_id'] for row in recent] == [f'change-{n}' for n in range(40)]
        assert {row['department_id'] for row in recent} == {h.seed['department_id']}
    assert h.get('coordinator', '/api/home')['recent_changes'] == []
    # Home's presentation filter does not remove durable audit or person access history.
    assert auth_ids <= {row['id'] for row in h.get('auditor', '/api/audit?limit=100')['events']}
    history = h.get('admin', f'/api/people/{person}/auth-activity?limit=100')
    assert auth_ids <= {row['id'] for row in history['events']}


def test_recent_changes_excludes_reads_and_acknowledgements_before_limiting(h):
    now, actor = clock_now(), h.seed['identities']['staff']
    read_actions = (
        'department_content.seen', 'notification.ack', 'notification.ack_all', 'notification.unack',
        'notification.acknowledge', 'person.organisation_read', 'feedback.screenshot.read', 'schedule.export',
        'import.preview', 'import.reference_preview', 'staff_import.preview',
        'workspace.baseline.refresh.preview', 'workspace.merge.preview',
        'ai_provider.test', 'integration.github.test', 'push.test', 'session.logout',
    )
    change_actions = ('shift.update', 'workspace.publish', 'policy.activate', 'auth.config.update', 'rule.acknowledge')
    read_ids = [str(uuid.uuid4()) for _ in range(51)]
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Other department')
        db.add(other)
        db.flush()
        db.execute(insert(m.AuditEvent), [{'department_id': h.seed['department_id'], 'actor_id': actor,
            'action': change_actions[n % len(change_actions)], 'created_at': now - timedelta(minutes=120 + n),
            'reason': 'Synthetic change', 'detail': {}, 'correlation_id': f'real-change-{n}'} for n in range(45)])
        db.execute(insert(m.AuditEvent), [{'id': event_id, 'department_id': h.seed['department_id'], 'actor_id': actor,
            'action': read_actions[n % len(read_actions)], 'created_at': now - timedelta(minutes=n),
            'reason': 'Synthetic read or receipt', 'detail': {}, 'correlation_id': f'read-{n}'}
            for n, event_id in enumerate(read_ids)])
        db.add(m.AuditEvent(department_id=other.id, actor_id=actor, action='workspace.publish',
            created_at=now + timedelta(minutes=1), reason='Other department change', detail={}, correlation_id='foreign'))
    for role in ('operator', 'auditor'):
        recent = h.get(role, '/api/home')['recent_changes']
        assert [row['correlation_id'] for row in recent] == [f'real-change-{n}' for n in range(40)]
        assert {row['department_id'] for row in recent} == {h.seed['department_id']}
        assert not ({row['action'] for row in recent} & set(read_actions))
    # Full audit history still retains every read and read-acknowledgement event.
    audit_ids = {row['id'] for row in h.get('auditor', '/api/audit?limit=100')['events']}
    assert set(read_ids) <= audit_ids


def test_recent_changes_excludes_live_notice_receipts_and_stays_empty_without_mutations(h):
    notice = h.command('coordinator', 'catalogue.create', {
        'catalogue': 'department_content', 'reason': 'Publish synthetic briefing',
        'value': {'kind': 'announcement', 'name': 'Synthetic safety briefing',
                  'description': 'Please confirm reading', 'importance': 'must_acknowledge',
                  'starts_on': '2020-01-01', 'audience': {'roles': ['staff']}, 'notify': False},
    })['record']
    receipt = h.command('staff', 'department_content.seen', {'ids': [notice['id']]})['receipts'][notice['id']]
    h.command('staff', 'notification.acknowledge', {'reason': 'Acknowledged by recipient'},
              receipt['id'], receipt['revision'])
    recent_actions = [row['action'] for row in h.get('auditor', '/api/home')['recent_changes']]
    assert 'catalogue.create' in recent_actions
    assert 'department_content.seen' not in recent_actions
    assert 'notification.acknowledge' not in recent_actions
    audit_actions = {row['action'] for row in h.get('auditor', '/api/audit?limit=100')['events']}
    assert {'catalogue.create', 'department_content.seen', 'notification.acknowledge'} <= audit_actions

    # When a department has only read, read-acknowledgement, and sign-in audit rows, recent_changes is empty.
    with transaction(h.app.state.engine, write=True) as db:
        dept = m.Department(organisation_id=h.seed['organisation_id'], name='Reads only department')
        db.add(dept)
        db.flush()
        dept_id = dept.id
    auditor_id = identity(h, 'reads-only-auditor', ['auditor'], department=dept_id)
    now = clock_now()
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.AuditEvent), [
            {'department_id': dept_id, 'actor_id': auditor_id, 'action': action,
             'created_at': now - timedelta(minutes=index), 'reason': 'Synthetic read activity',
             'detail': {}, 'correlation_id': f'reads-only-{index}'}
            for index, action in enumerate((
                'department_content.seen', 'notification.ack', 'notification.acknowledge',
                'person.organisation_read', 'schedule.export', 'auth.sign_in', 'session.logout',
            ))
        ])
    assert h.get('reads-only-auditor', '/api/home')['recent_changes'] == []
    reads_only_audit = {row['correlation_id'] for row in h.get('reads-only-auditor', '/api/audit?limit=50')['events']}
    assert {f'reads-only-{index}' for index in range(7)} <= reads_only_audit


def test_recent_changes_rebuilds_legacy_v16_projection_without_read_receipts(h, monkeypatch):
    from apps.api.services import home

    h.workspace('Synthetic Home anchor')
    notice = h.command('coordinator', 'catalogue.create', {
        'catalogue': 'department_content', 'reason': 'Publish synthetic notice',
        'value': {'kind': 'announcement', 'name': 'Synthetic notice', 'description': 'Read receipt check',
                  'importance': 'normal', 'starts_on': '2020-01-01', 'audience': {'roles': ['staff']}, 'notify': False},
    })['record']
    h.command('staff', 'department_content.seen', {'ids': [notice['id']]})
    build = home._home_uncached

    def legacy_v16(*args, **kwargs):
        value = build(*args, **kwargs)
        value['recent_changes'] = [{'id': 'legacy-read', 'action': 'department_content.seen', 'count': 1,
            'created_at': clock_now().isoformat(), 'actor_display_name': 'Staff'}] + value['recent_changes']
        return value

    with monkeypatch.context() as old:
        old.setattr(home, '_HOME_PROJECTION_VERSION', 16)
        old.setattr(home, '_home_uncached', legacy_v16)
        assert any(row['action'] == 'department_content.seen' for row in h.get('auditor', '/api/home')['recent_changes'])

    rebuilt = h.get('auditor', '/api/home')['recent_changes']
    assert all(row['action'] != 'department_content.seen' for row in rebuilt)
    assert any(row['action'] == 'catalogue.create' for row in rebuilt)


def test_ready_to_submit_requires_a_non_cancelled_session(h):
    empty = h.workspace('Checked empty draft')
    assert empty['validation']
    assert 'ready_to_submit' not in keys(h.get('coordinator', '/api/home'))
    result = h.shift(empty)
    workspace, shift_id = result['workspace'], result['shift_id']
    ready = next(row for row in h.get('coordinator', '/api/home')['attention'] if row['key'] == 'ready_to_submit')
    assert ready['count'] == 1 and ready['rota_id'] == workspace['id']
    h.command('coordinator', 'shift.action', {'workspace_id': workspace['id'], 'shift_ids': [shift_id],
        'action': 'cancel', 'reason': 'Synthetic cancellation'}, revision=workspace['revision'])
    assert 'ready_to_submit' not in keys(h.get('coordinator', '/api/home'))


def big_department(h, people=160, months=12, per_day=18, today_sessions=0):
    """160 people, a year of monthly publications (~540 sessions a month), three live drafts with stored checks, a year of
    requests and audit history. Inserted directly: Home must not care how much history there is. `today_sessions`: that
    many sessions today in this month's rota as Shift rows (what the windowed reads use), three people each."""
    s, rng = h.seed, random.Random(4)
    coordinator = s['identities']['coordinator']
    ids = [str(uuid.uuid4()) for _ in range(people)]
    today = clock_now().date()
    first = date(today.year - 1, today.month, 1)
    with transaction(h.app.state.engine, write=True) as db:
        add_department_people(h, db, (m.Person(id=p, organisation_id=s['organisation_id'],
                              display_name=f'Person {k:03}') for k, p in enumerate(ids)))
        former_rank = m.Category(department_id=s['department_id'], name='Ended rank', active=False,
                                 starts_on=date(2020, 1, 1))
        db.add(former_rank)
        db.flush()
        db.execute(insert(m.Membership), [{'person_id': p, 'department_id': s['department_id'], 'starts_on': date(2020, 1, 1),
                    'category_id': s['category'] if n < people - 5 else former_rank.id} for n, p in enumerate(ids)])
        db.execute(insert(m.Eligibility), [{'person_id': p, 'department_id': s['department_id'], 'starts_on': date(2020, 1, 1),
                                            'service_id': s['services'][0]} for p in ids[:-7]])
        start = first
        for k in range(months + 1):
            end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
            w = m.Workspace(department_id=s['department_id'], name=f'Rota {start:%b %Y}', starts_on=start, ends_on=end, status='draft',
                            created_by=coordinator, last_edited_by=coordinator)
            db.add(w)
            db.flush()
            if start <= today < end:
                for k in range(today_sessions):  # published duties are immutable: written while still a draft
                    a = datetime(today.year, today.month, today.day, 4 + k % 4 * 4, tzinfo=timezone.utc)
                    row = m.Shift(workspace_id=w.id, assignment_type_id=s['type'], type_revision=1, location_id=s['locations'][k % 2],
                                  type_snapshot={'name': f'Clinic {k % 4}', 'definition': {}}, start=a, end=a + timedelta(hours=4))
                    db.add(row)
                    db.flush()
                    db.add(m.ShiftService(shift_id=row.id, service_id=s['services'][k % 2]))
                    db.add_all(m.Assignment(shift_id=row.id, person_id=p, start=a, end=a + timedelta(hours=4), team_lead=j == 0)
                               for j, p in enumerate(ids[3 * k:3 * k + 3]))
                db.flush()
            w.status = 'published'
            shifts, day = [], start
            while day < end:
                for n in range(per_day):
                    a = datetime(day.year, day.month, day.day, 5 + n % 3 * 4, tzinfo=timezone.utc)
                    b = a + timedelta(hours=4)
                    team = rng.sample(ids, 2) if n % 9 else []
                    shifts.append({'id': str(uuid.uuid4()), 'cancelled': False, 'assignment_type_id': s['type'], 'service_ids': [s['services'][0]],
                                   'location_id': s['locations'][n % 2], 'type_snapshot': {'name': f'Clinic {n % 4}', 'definition': {}},
                                   'start': a.isoformat(), 'end': b.isoformat(),
                                   'participants': [{'id': str(uuid.uuid4()), 'person_id': p, 'start': a.isoformat(), 'end': b.isoformat(),
                                                     'overtime': j == 1, 'team_lead': j == 0} for j, p in enumerate(team)]})
                day += timedelta(days=1)
            db.add(m.Publication(department_id=s['department_id'], workspace_id=w.id, sequence=k + 1, starts_on=start, ends_on=end, current=True,
                                 published_by=coordinator, fingerprint='0' * 64,
                                 validation={'contracts': {'block_quota': METRIC_VERSION, 'programmes': 'programmes-v1'}},
                                 snapshot={'timezone': 'Etc/GMT-2', 'shifts': shifts, 'services': {s['services'][0]: {'name': 'Continuity clinic'}},
                                           'locations': {s['locations'][0]: {'name': 'North'}, s['locations'][1]: {'name': 'South'}}}))
            start = end
        for k in range(3):
            coverage_rows = [{'shift_id': str(uuid.uuid4()), 'status': 'gap' if n % 7 == 0 else 'covered'} for n in range(540)]
            findings = [{'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': row['shift_id']}
                        for row in coverage_rows if row['status'] == 'gap']
            findings += [{'code': 'MIN_REST', 'severity': 'error', 'person_id': f'person-{n}'} for n in range(k)]
            db.add(m.Workspace(department_id=s['department_id'], name=f'Draft {k}', starts_on=start, ends_on=start + timedelta(days=28), status='draft',
                               created_by=coordinator, last_edited_by=coordinator,
                               validation={'valid': False, 'error_count': len(findings), 'warning_count': 0,
                                           'coverage': coverage_rows, 'findings': findings}))
        db.execute(insert(m.RequestRecord), [{'department_id': s['department_id'], 'person_id': ids[n % people], 'kind': 'leave',
            'start': datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=n % 300), 'end': datetime(2026, 1, 2, tzinfo=timezone.utc) + timedelta(days=n % 300),
            'private_reason': 'Synthetic', 'status': 'submitted' if n % 50 == 0 else 'approved', 'created_by': coordinator} for n in range(3000)])
        db.execute(insert(m.AuditEvent), [{'department_id': s['department_id'], 'actor_id': coordinator, 'action': 'shift.updated',
            'reason': 'Synthetic', 'detail': {}, 'correlation_id': str(n)} for n in range(5000)])
    # Approved leave advances availability currency. Stamp the saved checks after seeding it.
    from apps.api.snapshots import domain_snapshot
    from sqlalchemy import select
    with transaction(h.app.state.engine, write=True) as db:
        for workspace in db.scalars(select(m.Workspace).where(m.Workspace.department_id == s['department_id'], m.Workspace.status == 'draft')):
            data = domain_snapshot(db, workspace)
            workspace.validation = {**workspace.validation, 'fingerprint': data['fingerprint'],
                                    'input_manifest': data['input_manifest']}
    return ids


def department_home_measurement(h):
    big_department(h)
    for role in ('admin', 'coordinator', 'approver', 'auditor', 'staff'):
        h.get(role, '/api/home')  # warm sign-in and caches
    began, wall_started = time.process_time(), time.perf_counter()
    for _ in range(3):
        coordinator = h.get('coordinator', '/api/home')
    elapsed = (time.process_time() - began) / 3
    wall_elapsed = (time.perf_counter() - wall_started) / 3
    print(f'GET /api/home (coordinator, 160 people, 13 publications, 3 drafts): {elapsed * 1000:.0f} CPU ms / {wall_elapsed * 1000:.0f} wall ms')
    # Before and after, for the record: the reads the old Overview + Today made for a coordinator against those Home makes.
    day = clock_now().date().isoformat()
    after = (clock_now().date() + timedelta(days=1)).isoformat()
    old = ['/api/content', '/api/workspaces?limit=50&offset=0', '/api/publications', '/api/requests?status=submitted',
           '/api/swaps?limit=100&offset=0', '/api/availability-patterns', f'/api/calendar?start={day}&end={after}']
    new = ['/api/home', '/api/content', f'/api/calendar?start={day}&end={after}']
    for name, paths in (('old Overview + Today', old), ('Home', new)):
        began = time.perf_counter()
        for path in paths:
            h.get('coordinator', path)
        print(f'{name}: {len(paths)} requests, {(time.perf_counter() - began) * 1000:.0f} ms')
    return h, coordinator, elapsed, wall_elapsed


@pytest.fixture(scope='module')
def department_home_scale(scale_harness):
    return department_home_measurement(scale_harness('h'))


@pytest.fixture(scope='module')
def department_home_postgres_scale(scale_harness):
    return department_home_measurement(scale_harness('pg'))


def assert_department_home(result):
    h, coordinator, _, _ = result
    attention = {i['key']: i for i in coordinator['attention']}
    gaps = [i for i in coordinator['attention'] if i['key'] == 'blocking']
    assert len(gaps) == 3, [(i['key'], i.get('checked')) for i in coordinator['attention']]
    assert all(i['fix_list']['summary']['places_open'] == 78 and i['rotas'] == 1 for i in gaps)
    assert len({i['rota_id'] for i in gaps}) == 3
    assert sorted(i['count'] for i in gaps) == [1, 2, 2]
    assert not any(i['key'] == 'open_places' for i in coordinator['attention'])
    assert attention['no_rank']['count'] == 5
    assert counts(h.get('approver', '/api/home'))['requests'] == 60
    assert counts(h.get('credentialer', '/api/home'))['no_eligibility'] == 7
    assert counts(h.get('admin', '/api/home'))['no_eligibility'] == 7
    assert len(h.get('auditor', '/api/home')['recent_changes']) <= 40


def test_department_scale_is_fast_and_right(department_home_scale):
    assert_department_home(department_home_scale)


def test_department_scale_home_rank_count_avoids_full_people_projection(department_home_scale, monkeypatch):
    from apps.api.services import people, read_projections

    h, *_ = department_home_scale
    materialized = []
    project = people.current_people

    def count_people(*args, **kwargs):
        result = project(*args, **kwargs)
        materialized.append(len(result['people']))
        return result

    monkeypatch.setattr(people, 'current_people', count_people)
    monkeypatch.setattr(read_projections, 'cached_department',
                        lambda db, actor, kind, stamp, build, **kwargs: build())

    assert counts(h.get('coordinator', '/api/home'))['no_rank'] == 5
    assert sum(materialized) <= 5, materialized


@pytest.mark.cpu_budget
def test_department_scale_is_fast_and_right_cpu_budget(department_home_scale):
    _, _, elapsed, _ = department_home_scale
    # Coverage tracing is several times slower; a full-history read would exceed either limit.
    budget = 5 if coverage.Coverage.current() else 1.5
    assert elapsed < budget, (elapsed, budget)


@pytest.mark.wall_benchmark
def test_department_scale_home_wall_benchmark(department_home_scale):
    _, _, _, elapsed = department_home_scale
    budget = 5 if coverage.Coverage.current() else 1.5
    assert elapsed < budget, (elapsed, budget)


@pytest.mark.postgres
def test_department_scale_postgres(department_home_postgres_scale):
    assert_department_home(department_home_postgres_scale)


@pytest.mark.postgres
@pytest.mark.cpu_budget
def test_department_scale_postgres_cpu_budget(department_home_postgres_scale):
    _, _, elapsed, _ = department_home_postgres_scale
    budget = 5 if coverage.Coverage.current() else 1.5
    assert elapsed < budget, (elapsed, budget)


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_department_scale_home_postgres_wall_benchmark(department_home_postgres_scale):
    _, _, _, elapsed = department_home_postgres_scale
    budget = 5 if coverage.Coverage.current() else 1.5
    assert elapsed < budget, (elapsed, budget)


@pytest.mark.postgres
def test_roles_postgres(pg):
    test_roles_see_only_their_work(pg)


def test_cold_list_and_home_show_current_submitted_rota_and_outside_months(h):
    """Cold lists and Home show a current submitted rota accurately and expose only submitted rotas for the Rota card."""
    today = clock_now().date()
    k = today.year * 12 + today.month - 1 + 5
    start = date(k // 12, k % 12 + 1, 1)

    def make_rota(name, day):
        at = lambda hour: f'{day.isoformat()}T{hour:02}:00:00+02:00'
        w = h.workspace(name, day.isoformat(), (day + timedelta(days=7)).isoformat())
        return h.shift(w, start=at(8), end=at(12))['workspace']

    far_published = h.publish(make_rota('Far published rota', start + timedelta(days=21)))
    far_submitted = h.lifecycle(make_rota('Far submitted rota', start), 'submit')['workspace']
    far_approved = h.lifecycle(
        h.lifecycle(make_rota('Far approved rota', start + timedelta(days=7)), 'submit')['workspace'],
        'approve', 'approver')['workspace']
    far_draft = make_rota('Far draft rota', start + timedelta(days=14))

    # Cold read after an unrelated input revision bump, before the background worker runs.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    listed = {row['id']: row for row in h.get('approver', '/api/workspaces?limit=50&offset=0')['workspaces']}
    assert listed[far_submitted['id']]['outdated'] is False
    assert listed[far_approved['id']]['outdated'] is False

    approver_home = h.get('approver', '/api/home')
    review = next(item for item in approver_home['attention'] if item['key'] == 'reviews')
    assert review['rota_ids'] == [far_submitted['id']]
    assert [row['id'] for row in approver_home['review_rotas']] == [far_submitted['id']]
    assert approver_home['review_rotas'][0]['status'] == 'submitted'
    assert approver_home['review_rotas'][0]['outdated'] is False
    assert far_draft['id'] not in {row['id'] for row in approver_home['review_rotas']}
    assert far_approved['id'] not in {row['id'] for row in approver_home['review_rotas']}
    assert far_published['workspace']['id'] not in {row['id'] for row in approver_home['review_rotas']}

    coordinator_home = h.get('coordinator', '/api/home')
    assert 'resubmit' not in keys(coordinator_home)
    assert [row['id'] for row in coordinator_home['review_rotas']] == [far_submitted['id']]
    assert coordinator_home['review_rotas'][0]['outdated'] is False
    assert h.get('staff', '/api/home')['review_rotas'] == []

    # A mandatory rule change marks the submitted rota outdated on cold lists and Home review_rotas.
    h.policy({'kind': 'max_hours', 'hours': 100, 'window': 'week'})
    listed_after = {row['id']: row for row in h.get('approver', '/api/workspaces?limit=50&offset=0')['workspaces']}
    assert listed_after[far_submitted['id']]['outdated'] is True
    assert 'reviews' not in keys(h.get('approver', '/api/home'))
    coord_after = h.get('coordinator', '/api/home')
    assert 'resubmit' in keys(coord_after)
    assert coord_after['review_rotas'][0]['id'] == far_submitted['id']
    assert coord_after['review_rotas'][0]['outdated'] is True


@pytest.mark.postgres
def test_cold_list_and_home_show_current_submitted_rota_and_outside_months_postgres(pg):
    test_cold_list_and_home_show_current_submitted_rota_and_outside_months(pg)
