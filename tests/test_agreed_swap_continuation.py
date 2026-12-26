"""A swap two people agreed goes on when another change of the rota is published, or ends and says why, once."""
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import current_roles
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import pwa, reviews, swaps
from apps.worker import email_delivery, main as worker
from packages.contracts.schemas import EmailSettings
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import add_department_people, identity, route, swap_automation, transition
from .test_open_offer_continuation import change_published_by_a_person, continued, give, published_shifts, swap_published_automatically
from .test_open_swaps import (_base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, audience_ready, both, h, payload,  # noqa: F401
                              pg)
from .test_published_changes import change
from .test_staff_swaps import fixed_clock  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace

ENDED = {'give': 'give-away ended', 'exchange': 'swap ended'}
READERS = ('staff', 'staff_two', 'approver')


@pytest.fixture(autouse=True)
def sign_ins_stay(monkeypatch):
    """These tests move the clock by days. Every ten minutes the worker also removes sign-ins that are over by that clock,
    which would sign the readers out at random."""
    monkeypatch.setattr(worker, 'prune_security_state', lambda _engine, **_settings: 0)


def agree(h, publication, first, second, kind='exchange'):
    """The first person's duty, for the second person's or given away: agreed by both."""
    row = h.command('staff', 'swap.offer', {**payload(publication, first, kind), 'recipient_person_id': h.seed['people'][1]})['swap']
    row = (transition(h, row, 'accept', 'staff_two') if kind == 'give' else
           transition(h, row, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'This duty in return'}))['swap']
    return transition(h, row, 'confirm')['swap']


def third_duty(h, publication):
    return max(published_shifts(h, publication), key=lambda shift: shift['start'])['participants'][0]['id']


def unrelated_change(h, publication):
    """The third person's own duty goes to the first one."""
    return change_published_by_a_person(h, publication, third_duty(h, publication), person_id=h.seed['people'][0])


def newest(h, swap_id):
    with transaction(h.app.state.engine) as db:
        while (later := continued(db, swap_id)) is not None:
            swap_id = later.id
    return h.get('coordinator', '/api/swaps/' + swap_id)['swap']


def notices(h, role):
    return h.get(role, '/api/notifications?kind=swap')['notifications']


def all_hear(h, reason, *, about=None, roles=READERS):
    """One notice each about the end. A reason about a person (`about`: their sign-in) is read by that person and by whoever
    plans or decides; the other one gets the common sentence, in the notice and in the history alike."""
    for role in roles:
        notice, = ended_notices(h, role)
        mine = about is None or role in (about, 'approver', 'coordinator')
        assert (reason if mine else swaps.ENDED_FOR_THE_OTHER) in notice['message'], role
        assert mine or reason not in notice['message'], role
        ended = [event for event in h.get(role, '/api/swaps/' + notice['link']['swap_id'])['events'] if event['action'] == 'ended']
        assert len(ended) == 1 and ended[0]['detail'] is None, role
        assert mine == (reason in ended[0]['reason']) and (mine or ended[0]['reason'] == swaps.ENDED_FOR_THE_OTHER), role


def ended_notices(h, role):
    return [item for item in notices(h, role) if item['title'].endswith(' ended')]


def approve(h, swap, status=200):
    return h.lifecycle(h.detail(swap['workspace_id'])['workspace'], 'approve', 'approver', status=status)


@pytest.mark.parametrize('kind', ['exchange', 'give'])
def test_a_swap_in_review_stays_in_review_and_is_published_after_another_change(both, kind):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second, kind)
    assert row['status'] == 'reviewing'
    audience_ready(h)
    told = {role: len(notices(h, role)) for role in READERS}
    latest = unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['publication_id'] == latest
    assert swap['status'] == swap['effective_status'] == 'reviewing'
    old, new = h.detail(row['workspace_id'])['workspace'], h.detail(swap['workspace_id'])['workspace']
    assert old['archived_at'] and new['status'] == 'submitted' and new['archived_at'] is None
    # The change waits for the approver as before: nobody is asked or told again.
    assert {role: len(notices(h, role)) for role in READERS} == told
    approve(h, swap)
    done = h.get('staff', '/api/swaps/' + swap['id'])['swap']
    assert done['status'] == 'published'
    owners = {shift['start']: shift['participants'][0]['person_id'] for shift in published_shifts(h, done['result_publication_id'])}
    people = h.seed['people']
    assert [owners[key] for key in sorted(owners)] == [people[1], people[0] if kind == 'exchange' else people[1], people[0]]


def test_two_agreed_swaps_of_one_rota_are_both_published(both):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, None, 'give')
    swap_published_automatically(h, publication, second)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'reviewing'
    approve(h, swap)
    assert newest(h, swap['id'])['status'] == 'published'


@pytest.mark.parametrize('kind', ['exchange', 'give'])
def test_an_agreed_swap_that_a_coordinator_prepares_waits_for_them_as_before(both, kind):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=False, publish=False)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second, kind)
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['status'] == 'accepted' and swap['workspace_id'] is None
    assert transition(h, swap, 'prepare', 'coordinator')['swap']['status'] == 'reviewing'


def test_an_approval_never_moves_to_another_version_and_its_approver_hears_it(h):  # noqa: F811
    swap_automation(h, prepare=True, publish=False)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    approve(h, row)
    audience_ready(h)
    before = len(notices(h, 'approver'))
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert h.detail(swap['workspace_id'])['workspace']['status'] == 'submitted'
    fresh = notices(h, 'approver')[:len(notices(h, 'approver')) - before]
    assert [item['title'] for item in fresh] == ['Swap needs approval again']
    assert 'another change was made meanwhile. The swap itself is the same.' in fresh[0]['message']


def test_whoever_prepared_the_change_before_still_cannot_approve_it(h):  # noqa: F811
    swap_automation(h, prepare=False, publish=False)
    identity(h, 'both_roles', ['coordinator', 'approver'])
    publication, first, second, _ = _base_source_pair(h)
    row = transition(h, agree(h, publication, first, second), 'prepare', 'both_roles')['swap']
    h.lifecycle(h.detail(row['workspace_id'])['workspace'], 'submit', 'coordinator')
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    workspace = h.detail(swap['workspace_id'])['workspace']
    assert workspace['status'] == 'submitted'
    with transaction(h.app.state.engine) as db:
        assert reviews.contributed(db, db.get(m.Workspace, workspace['id']), h.seed['identities']['both_roles'])
    assert h.lifecycle(workspace, 'approve', 'both_roles', status=403)['error']['code'] == 'SELF_APPROVAL'


def test_a_prepared_change_that_was_not_sent_is_not_sent_for_its_coordinator(h):  # noqa: F811
    swap_automation(h, prepare=False, publish=False)
    publication, first, second, _ = _base_source_pair(h)
    row = transition(h, agree(h, publication, first, second), 'prepare', 'coordinator')['swap']
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'reviewing' and h.detail(swap['workspace_id'])['workspace']['status'] == 'draft'


def test_another_publication_before_the_change_is_prepared_again_keeps_its_step(h):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    latest = unrelated_change(h, publication)  # the worker has not looked at it yet
    change_published_by_a_person(h, latest, third_duty(h, latest), person_id=h.seed['people'][2])
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'reviewing' and h.detail(swap['workspace_id'])['workspace']['status'] == 'submitted'
    assert ended_notices(h, 'staff') == []


@pytest.mark.parametrize('first_out', ['the swap', 'the change'])
def test_an_agreed_swap_and_a_waiting_change_of_the_same_duty_both_go_on_until_one_is_published(both, first_out):  # noqa: F811
    """A third change is published while both wait. Then the first of the two counts, and the other one ends with its reason."""
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    one, two, three = h.seed['people'][:3]
    row = agree(h, publication, first, second)
    duty = next(shift for shift in published_shifts(h, publication) if shift['participants'][0]['id'] == first)

    def waiting(version):
        return h.get('coordinator', f'/api/publications/{version}/pending-changes')

    def submit(version):
        return h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the cover'}, target=version,
                         revision=waiting(version)['workspace']['revision'])['workspace']
    change(h, publication, duty, person_id=three)
    submit(publication)
    audience_ready(h)
    # One list of changes is in review at a time, so the third change is a swap of its own.
    other = give(h, publication, third_duty(h, publication), 'staff_three', one)
    other = transition(h, transition(h, other, 'accept')['swap'], 'confirm', 'staff_three')['swap']
    approve(h, other)
    latest = h.get('staff', '/api/swaps/' + other['id'])['swap']['result_publication_id']
    audience_ready(h)
    swap, (cover,) = newest(h, row['id']), waiting(latest)['changes']
    assert swap['id'] != row['id'] and swap['status'] == swap['effective_status'] == 'reviewing'
    assert cover['status'] == 'draft' and cover['send_again'] and [ended_notices(h, role) for role in READERS] == [[], [], []]

    def on_duty(version):
        return [[p['person_id'] for p in shift['participants']] for shift in
                sorted(published_shifts(h, version), key=lambda shift: shift['start'])[:2]]
    if first_out == 'the swap':
        approve(h, swap)
        done = h.get('staff', '/api/swaps/' + swap['id'])['swap']
        assert done['status'] == 'published' and on_duty(done['result_publication_id']) == [[two], [one]]
        ended, = waiting(done['result_publication_id'])['changes']
        assert (ended['status'], ended['ended']['code']) == ('withdrawn', 'person_left')
        assert [ended_notices(h, role) for role in READERS] == [[], [], []]
        return
    final = h.lifecycle(h.lifecycle(submit(latest), 'approve', 'approver')['workspace'], 'publish')['publication_id']
    audience_ready(h)
    assert on_duty(final) == [[three], [two]] and newest(h, row['id'])['status'] == 'withdrawn'
    all_hear(h, swaps.DUTY_REASSIGNED)
    assert h.detail(swap['workspace_id'])['workspace']['archived_at']


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
@pytest.mark.parametrize('duty', ['first', 'second'])
def test_a_changed_duty_ends_the_swap_and_each_of_the_three_hears_it_once(both, duty, prepare):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    change_published_by_a_person(h, publication, first if duty == 'first' else second)
    audience_ready(h)
    swap = h.get('staff', '/api/swaps/' + row['id'])
    assert swap['swap']['status'] == 'withdrawn' and newest(h, row['id'])['id'] == row['id']
    if prepare:
        assert h.detail(row['workspace_id'])['workspace']['archived_at']
    for role in READERS:
        notice, = ended_notices(h, role)
        assert notice['title'] == ('A ' if role == 'approver' else 'Your ') + ENDED['exchange']
        assert swaps.DUTY_REASSIGNED in notice['message'] and 'Sun 04 Oct 2026 08:00–12:00' in notice['message']
        # Said only to the one whose own duty is still theirs.
        assert ('can be offered again' in notice['message']) == (role == ('staff_two' if duty == 'first' else 'staff'))
    assert ended_notices(h, 'staff_three') == []
    # The next version has nothing more to say about it.
    current = max(h.get('coordinator', '/api/publications')['publications'], key=lambda item: item['sequence'])['id']
    change_published_by_a_person(h, current, third_duty(h, current), person_id=h.seed['people'][1])
    audience_ready(h)
    assert [len(ended_notices(h, role)) for role in READERS] == [1, 1, 1]


def test_a_closed_duty_ends_the_swap(h):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    agree(h, publication, first, second)
    shift = next(shift for shift in published_shifts(h, publication) if shift['participants'][0]['id'] == second)
    staged = h.command('coordinator', 'publication.change', {'kind': 'cancel', 'shift_id': shift['id'], 'reason': 'Close this session'},
                       target=publication)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the closure'}, target=publication,
                     revision=staged['workspace']['revision'])
    h.lifecycle(h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace'], 'publish')
    audience_ready(h)
    for role in READERS:
        notice, = ended_notices(h, role)
        assert swaps.DUTY_CLOSED in notice['message']


def test_a_person_who_lost_access_ends_the_swap_and_the_other_one_hears_it_without_a_name(both):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff_two']).disabled = True
        name = db.get(m.Person, h.seed['people'][1]).display_name
    unrelated_change(h, publication)
    audience_ready(h)
    assert h.get('staff', '/api/swaps/' + row['id'])['swap']['status'] == 'withdrawn'
    all_hear(h, swaps.PERSON_UNAVAILABLE, about='staff_two', roles=('staff', 'approver'))
    assert name not in ended_notices(h, 'staff')[0]['message'] + ended_notices(h, 'approver')[0]['message']


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
@pytest.mark.parametrize('late', [False, True], ids=['at once', 'worker late'])
def test_a_person_who_loses_access_without_a_publication_ends_the_swap_with_that_reason(both, monkeypatch, late, prepare):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    binding, = [b for b in h.get('admin', '/api/access')['bindings']
                if b['identity_id'] == h.seed['identities']['staff_two'] and b['role'] == 'staff']
    h.command('admin', 'role.revoke', {'reason': 'Access ended'}, binding['id'], binding['revision'])
    start = begins(h, first, second)
    if late:
        freeze_clock(monkeypatch, lambda: start)
    assert watched(h) == 1 and watched(h) == 0
    assert newest(h, row['id'])['status'] == 'withdrawn'
    assert not prepare or h.detail(row['workspace_id'])['workspace']['archived_at']
    all_hear(h, swaps.PERSON_UNAVAILABLE, about='staff_two', roles=('staff', 'approver'))
    freeze_clock(monkeypatch, lambda: start)
    assert watched(h) == 0
    for role in ('staff', 'approver'):
        assert len(ended_notices(h, role)) == 1 and swaps.NOT_DECIDED not in str(notices(h, role))
        assert 'ended before' not in str(notices(h, role))


@pytest.mark.parametrize('covered', [True, False], ids=['covered', 'not covered'])
def test_a_colleagues_leave_sets_the_swap_aside_until_their_duty_is_covered(both, monkeypatch, covered):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    duty = max(published_shifts(h, publication), key=lambda shift: shift['start'])
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][2], 'kind': 'recorded_leave',
        'start': duty['start'], 'end': duty['end'], 'private_reason': 'Synthetic private cause'})
    assert watched(h) == 1
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == swap['effective_status'] == 'accepted' and swap['workspace_id'] is None
    # Whoever plans hears it once, sees it among what waits for them, and reads why.
    assert titles(h, 'coordinator').count('Swap needs coordinator attention') == 1
    assert 'swaps_to_apply' in str(h.get('coordinator', '/api/home'))
    assert swap['prepare_refusal']['message'] and 'private cause' not in str(swap)
    assert watched(h) == 0 and [ended_notices(h, role) for role in READERS] == [[], [], []]
    if covered:
        unrelated_change(h, publication)
        audience_ready(h)
        swap = newest(h, row['id'])
        assert swap['status'] == swap['effective_status'] == 'reviewing'
        approve(h, swap)
        assert h.get('staff', '/api/swaps/' + swap['id'])['swap']['status'] == 'published'
        return
    start = begins(h, first, second)
    freeze_clock(monkeypatch, lambda: start)
    assert watched(h) == 1 and watched(h) == 0
    for role in READERS:
        notice, = ended_notices(h, role)
        assert swaps.NOT_READY in notice['message'] and swaps.NOT_DECIDED not in notice['message']
        assert swaps.NOT_READY in str(h.get(role, '/api/requests/all?id=' + swap['id'])['history'])


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
def test_leave_recorded_meanwhile_ends_the_swap_without_saying_so(both, prepare):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][1], 'kind': 'recorded_leave',
        'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00', 'private_reason': 'Synthetic private cause'})
    unrelated_change(h, publication)
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    all_hear(h, swaps.ONE_NOT_FREE, about='staff_two')
    for role in READERS:
        notice, = ended_notices(h, role)
        assert not {'leave', 'private', 'unavailable', 'absence'} & set(notice['message'].lower().replace('.', ' ').split())
    for role, words in (('staff', swaps.ENDED_FOR_THE_OTHER), ('staff_two', swaps.ONE_NOT_FREE), ('coordinator', swaps.ONE_NOT_FREE)):
        history = str(h.get(role, '/api/requests/all?id=' + row['id'])['history'])
        assert words.replace("'", '') in history.replace("'", '') and 'private cause' not in history
    assert swaps.ONE_NOT_FREE not in str(h.get('staff', '/api/requests/all?id=' + row['id']))


TOO_LITTLE_REST = 'This swap leaves too little rest between duties.'
NOBODYS = {swaps.ONE_NOT_FREE, TOO_LITTLE_REST, swaps.ENDED_FOR_THE_OTHER}


@pytest.mark.parametrize('doubles', [0, 2], ids=['no doubles', 'two alike before it'])
@pytest.mark.parametrize('why', ['one is away', 'both are away', 'one is away, a rule stops the other'])
def test_a_reason_keeps_its_reader(both, monkeypatch, why, doubles):  # noqa: F811
    """Each person reads their own reason, and whoever decides reads the first one: in the Inbox and in the history alike.
    An alert outside the app says none. The same when other findings before it are said only once."""
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    if why == 'one is away, a rule stops the other':
        h.policy({'kind': 'min_rest', 'hours': 24})  # the first person gets the 5th, and the 6th by the other change
    for person, day in ((0, 5), (1, 4))[why != 'both are away':]:
        h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][person], 'kind': 'recorded_leave',
            'start': f'2026-10-{day:02}T08:00:00+02:00', 'end': f'2026-10-{day:02}T12:00:00+02:00', 'private_reason': 'Synthetic'})
    unrelated_change(h, publication)

    def check(data, _check=swaps.evaluate, **options):
        gap = {'code': 'CAPABILITY_GAP', 'message': 'Synthetic gap', 'severity': 'error', 'person_id': None, 'shift_id': None}
        result = _check(data, **options)
        return {**result, 'session_findings': [*({**gap} for _ in range(doubles)), *result['session_findings']]}
    monkeypatch.setattr(swaps, 'evaluate', check)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'withdrawn'
    own = {'one is away': swaps.ENDED_FOR_THE_OTHER, 'both are away': swaps.ONE_NOT_FREE}.get(why, TOO_LITTLE_REST)
    for role, reason in (('staff', own), ('staff_two', swaps.ONE_NOT_FREE), ('approver', swaps.ONE_NOT_FREE), ('coordinator', swaps.ONE_NOT_FREE)):
        notice, = ended_notices(h, role)
        event, = [item for item in h.get(role, '/api/swaps/' + swap['id'])['events'] if item['action'] == 'ended']
        history = [str(item.get('reason')) for item in h.get(role, '/api/requests/all?id=' + swap['id'])['history']]
        for said in (notice['message'], event['reason'], ' '.join(history)):
            assert {words for words in NOBODYS if words in said} == {reason}, (role, said)
        assert event['detail'] is None
    with transaction(h.app.state.engine) as db:
        for note in db.scalars(select(m.Notification).where(m.Notification.title.like('% ended'))):
            source, identity_ = db.get(m.Outbox, note.outbox_id), db.get(m.Identity, note.identity_id)
            kind = pwa.classify_event(source, identity_, current_roles(db, identity_.id, source.department_id))
            alerts = [' '.join(pwa.alert_words(db, pwa.policy(db, source.department_id)[0], level, kind, source, identity_, note)) for level in pwa.DETAIL]
            email = email_delivery._notification_message(db, SimpleNamespace(payload={'event_id': kind, 'notification_id': note.id},
                department_id=source.department_id), identity_, EmailSettings(sender_address='rota@example.org', sender_name='Rota'), h.settings)
            alerts.append(email.get_body(preferencelist=('plain',)).get_content())
            assert not [words for words in NOBODYS for said in alerts if words in said]


def test_a_worker_that_comes_back_after_the_duty_began_still_says_once_that_the_swap_ended(both, monkeypatch):  # noqa: F811
    """Nobody may go on believing in a swap. The words speak of a duty that has begun."""
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    change_published_by_a_person(h, publication, first)
    late = begins(h, first) + timedelta(days=2)
    freeze_clock(monkeypatch, lambda: late)
    assert watched(h) == 0
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    for role in READERS:
        notice, = ended_notices(h, role)
        assert 'It ended before its first duty began.' in notice['message'] and swaps.DUTY_REASSIGNED in notice['message']
        assert 'offered again' not in notice['message'] and 'Open Schedule' not in notice['message']


def test_a_check_that_fails_leaves_the_agreement_with_the_coordinator(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    unrelated_change(h, publication)

    def fail(*_args, **_kwargs):
        raise RuntimeError('Private computation details')
    monkeypatch.setattr(swaps, 'check_agreed', fail)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'accepted' and swap['prepare_refusal']['code'] == 'SWAP_NOT_CHECKED'
    assert notices(h, 'coordinator')[0]['title'] == 'Swap needs coordinator attention'
    assert transition(h, swap, 'prepare', 'coordinator')['swap']['status'] == 'reviewing'


def test_a_colleagues_change_in_the_same_session_leaves_the_duty_as_it_was(h):  # noqa: F811
    """A second person joins the first session: the first one's own part in it is what it was."""
    _base_source_pair(h)
    people = h.seed['people']
    w = fast_shift(h, fast_workspace(h, start='2026-11-01', end='2026-11-08'), '2026-11-02T08:00:00+01:00', '2026-11-02T12:00:00+01:00',
                   people=[people[0]])['workspace']
    w = fast_shift(h, w, '2026-11-03T08:00:00+01:00', '2026-11-03T12:00:00+01:00', people=[people[1]])['workspace']
    publication = fast_publish(h, w)['publication_id']
    shared, other = sorted(published_shifts(h, publication), key=lambda shift: shift['start'])
    duty = shared['participants'][0]['id']
    offer = give(h, publication, duty)
    named = agree(h, publication, duty, other['participants'][0]['id'])
    staged = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': shared['id'], 'person_id': people[2],
                                                            'reason': 'A second person helps'}, target=publication)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review'}, target=publication,
                     revision=staged['workspace']['revision'])
    h.lifecycle(h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace'], 'publish')
    audience_ready(h)
    assert newest(h, named['id'])['status'] == 'reviewing'
    assert newest(h, offer['id'])['effective_status'] == 'offered' and newest(h, offer['id'])['id'] != offer['id']


@pytest.mark.parametrize('case', ['same duties', 'without them', 'one in each rota'])
def test_a_new_rota_from_a_date_carries_the_swap_or_ends_it(both, case):  # noqa: F811
    h = both  # noqa: F811
    _base_source_pair(h)
    people = h.seed['people']

    def duty(w, day, who):
        return fast_shift(h, w, f'2026-11-{day:02}T08:00:00+01:00', f'2026-11-{day:02}T12:00:00+01:00', people=[people[who]])['workspace']
    publication = fast_publish(h, duty(duty(fast_workspace(h, start='2026-11-01', end='2026-11-15'), 3, 0), 5, 1))['publication_id']
    first, second = (shift['participants'][0]['id'] for shift in sorted(published_shifts(h, publication), key=lambda s: s['start']))
    row = agree(h, publication, first, second)
    start = 4 if case == 'one in each rota' else 2
    w = h.command('coordinator', 'workspace.create', {'name': 'Synthetic new rota', 'starts_on': f'2026-11-{start:02}', 'ends_on': '2026-11-15',
                                                      'replaces_publication_id': publication})['workspace']
    for day, who in {'same duties': ((3, 0), (5, 1)), 'without them': ((9, 0),), 'one in each rota': ((5, 1),)}[case]:
        w = duty(w, day, who)
    latest = fast_publish(h, w)['publication_id']
    audience_ready(h)
    swap = newest(h, row['id'])
    if case == 'same duties':
        assert swap['status'] == 'reviewing' and swap['publication_id'] == latest
        return
    assert swap['status'] == 'withdrawn'
    for role in READERS:
        notice, = ended_notices(h, role)
        assert (swaps.DUTIES_APART if case == 'one in each rota' else swaps.DUTY_CLOSED) in notice['message']


@pytest.mark.parametrize('kind', ['exchange', 'give'])
def test_an_unanswered_swap_with_a_named_colleague_can_still_be_answered(both, kind):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = h.command('staff', 'swap.offer', {**payload(publication, first, kind), 'recipient_person_id': h.seed['people'][1]})['swap']
    audience_ready(h)
    told = {role: len(notices(h, role)) for role in READERS}
    latest = unrelated_change(h, publication)
    audience_ready(h)
    assert {role: len(notices(h, role)) for role in READERS} == told
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['effective_status'] == 'offered' and swap['publication_id'] == latest
    if kind == 'exchange':
        second = next(p['id'] for shift in published_shifts(h, latest) for p in shift['participants'] if p['person_id'] == h.seed['people'][1])
    answered = (transition(h, swap, 'accept', 'staff_two') if kind == 'give' else
                transition(h, swap, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'This duty in return'}))['swap']
    # Half answered, it goes on once more: only the first person's confirmation is still missing.
    change_published_by_a_person(h, latest, third_duty(h, latest), person_id=h.seed['people'][2])
    audience_ready(h)
    swap = newest(h, answered['id'])
    assert swap['id'] != answered['id'] and swap['effective_status'] == 'counteroffered'
    assert transition(h, swap, 'confirm')['swap']['confirmed_at']


@pytest.mark.parametrize('answered', [False, True], ids=['unanswered', 'half answered'])
def test_an_offer_whose_duty_changed_ends_and_leaves_no_task_behind(both, answered):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = h.command('staff', 'swap.offer', {**payload(publication, first, 'exchange'), 'recipient_person_id': h.seed['people'][1]})['swap']
    if answered:
        row = transition(h, row, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'This duty in return'})['swap']
    waiting = 'staff' if answered else 'staff_two'
    assert 'my_swaps' in str(h.get(waiting, '/api/home'))
    change_published_by_a_person(h, publication, first)
    audience_ready(h)
    assert h.get('staff', '/api/swaps/' + row['id'])['swap']['status'] == 'withdrawn'
    for role in READERS:
        notice, = ended_notices(h, role)
        assert swaps.DUTY_REASSIGNED in notice['message']
    assert 'my_swaps' not in str(h.get(waiting, '/api/home'))


def begins(h, *assignments):
    with transaction(h.app.state.engine) as db:
        return min(aware(db.get(m.Assignment, a).start) for a in assignments)


def watched(h):
    worker._agreed_swaps_watched.clear()  # each call looks, as a minute later
    changed = worker.watch_agreed_swaps(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        worker.dispatch_batch(db)
    return changed


def expiry(h, swap_id):
    with transaction(h.app.state.engine) as db:
        return aware(db.get(m.SwapRequest, swap_id).expires_at)


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
def test_an_agreed_swap_waits_for_its_approval_past_the_offers_deadline(both, monkeypatch, prepare):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    later = expiry(h, row['id']) + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: later)
    assert watched(h) == 0
    swap = h.get('coordinator', '/api/swaps/' + row['id'])['swap']
    assert swap['effective_status'] == row['status']
    listed = next(item for item in h.get('coordinator', '/api/requests/all')['items'] if item['id'] == row['id'])
    assert listed['effective_status'] == row['status']
    if not prepare:
        assert 'swaps_to_apply' in str(h.get('coordinator', '/api/home'))
        swap = transition(h, swap, 'prepare', 'coordinator')['swap']
        h.lifecycle(h.detail(swap['workspace_id'])['workspace'], 'submit')
    approve(h, swap)
    assert h.get('staff', '/api/swaps/' + row['id'])['swap']['status'] == 'published'


def test_an_offer_nobody_agreed_to_still_ends_at_its_deadline(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = give(h, publication, first, recipient=h.seed['people'][1])
    row = transition(h, row, 'accept', 'staff_two')['swap']
    later = expiry(h, row['id']) + timedelta(seconds=1)
    freeze_clock(monkeypatch, lambda: later)
    assert transition(h, row, 'confirm', status=409)['error']['code'] == 'SWAP_EXPIRED'
    assert watched(h) == 0


def test_the_approver_gets_one_reminder_and_only_the_approver(both, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    start = begins(h, first, second)
    told = {role: len(notices(h, role)) for role in (*READERS, 'coordinator')}
    before, due = start - timedelta(hours=24, minutes=1), start - timedelta(hours=24)
    freeze_clock(monkeypatch, lambda: before)
    assert watched(h) == 0
    freeze_clock(monkeypatch, lambda: due)
    assert watched(h) == 1 and watched(h) == 0
    assert {role: len(notices(h, role)) - count for role, count in told.items()} == {
        'staff': 0, 'staff_two': 0, 'approver': 1, 'coordinator': 0}
    notice = notices(h, 'approver')[0]
    assert notice['title'] == 'Swap still waits for approval' and 'Sun 04 Oct 2026 08:00–12:00' in notice['message']
    # Carried on by another change afterwards, it is the same swap: no second reminder.
    unrelated_change(h, publication)
    audience_ready(h)
    told = len(notices(h, 'approver'))
    assert newest(h, row['id'])['status'] == 'reviewing' and watched(h) == 0 and len(notices(h, 'approver')) == told


def test_a_swap_agreed_within_the_lead_time_reminds_at_the_shorter_one(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    start = begins(h, first, second)
    late = start - timedelta(hours=20)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).cover_alert_lead_hours = [24, 2]
    freeze_clock(monkeypatch, lambda: late)
    row = h.command('staff', 'swap.offer', {**payload(publication, first, 'give'), 'recipient_person_id': h.seed['people'][1],
                                            'expires_at': (late + timedelta(hours=1)).isoformat()})['swap']
    transition(h, transition(h, row, 'accept', 'staff_two')['swap'], 'confirm')
    assert watched(h) == 0
    due = start - timedelta(hours=2)
    freeze_clock(monkeypatch, lambda: due)
    assert watched(h) == 1


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
def test_an_undecided_swap_ends_when_its_first_duty_begins_and_all_hear_it_once(both, monkeypatch, prepare):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    start = begins(h, first, second)
    freeze_clock(monkeypatch, lambda: start)
    assert watched(h) == 1 and watched(h) == 0
    for role in READERS:
        notice, = ended_notices(h, role)
        # The first duty has begun. The second person's own one is still to come.
        assert swaps.NOT_DECIDED in notice['message'] and ('offered again' in notice['message']) == (role == 'staff_two')
    assert h.get('staff', '/api/swaps/' + row['id'])['swap']['effective_status'] == 'expired'
    if prepare:
        assert h.detail(row['workspace_id'])['workspace']['archived_at']
        assert published_shifts(h, publication)[0]['participants'][0]['person_id'] == h.seed['people'][0]


def test_a_swap_that_ended_under_an_earlier_release_is_left_as_it_was(h, monkeypatch):  # noqa: F811
    row, _, first, second = agreed_before_the_update(h, monkeypatch)
    later = begins(h, first, second) + timedelta(days=1)
    freeze_clock(monkeypatch, lambda: later)
    assert watched(h) == 0 and h.detail(row['workspace_id'])['workspace']['archived_at'] is None
    assert ended_notices(h, 'staff') == []


@pytest.mark.parametrize('why', ['the worker stood still', 'the organisation was paused'])
def test_however_late_the_end_is_recorded_its_change_is_closed_and_all_hear_it_once(both, monkeypatch, why):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)

    def pause(moment):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Organisation, h.seed['organisation_id']).paused_at = moment
    start = begins(h, first, second)
    if why == 'the organisation was paused':
        pause(start - timedelta(hours=30))
        freeze_clock(monkeypatch, lambda: start + timedelta(hours=1))
        assert watched(h) == 0
    freeze_clock(monkeypatch, lambda: start + timedelta(days=3))
    pause(None)
    assert watched(h) == 1 and watched(h) == 0
    assert h.detail(row['workspace_id'])['workspace']['archived_at']
    for role in READERS:
        notice, = ended_notices(h, role)
        assert swaps.NOT_DECIDED in notice['message']


def test_a_duty_that_begins_just_before_a_publication_is_not_forgotten(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    later = begins(h, first, second) + timedelta(seconds=5)
    freeze_clock(monkeypatch, lambda: later)
    unrelated_change(h, publication)
    with transaction(h.app.state.engine, write=True) as db:
        worker.dispatch_batch(db)
        assert continued(db, row['id']) is None
    assert [swaps.NOT_DECIDED in notice['message'] for role in READERS for notice in ended_notices(h, role)] == [True] * 3
    assert watched(h) == 0


def agreed_by_an_earlier_release(monkeypatch):
    """Agreements from here on: without the record that they wait, and with nothing against a second one for a duty."""
    monkeypatch.setattr(m.SwapEvent, '__init__', lambda self, _init=m.SwapEvent.__init__, **values: _init(
        self, **{**values, 'detail': None if values['action'] == 'confirm' else values.get('detail')}))
    for later_rule in ('require_unpromised', 'end_others'):  # one agreed swap per duty (issue 4834)
        monkeypatch.setattr(swaps, later_rule, lambda *_args, **_kwargs: None, raising=False)


def agreed_before_the_update(h, monkeypatch, *, prepare=True, expired=True, kind='exchange'):
    """A swap as an earlier release left it: agreed, without the record that it waits and, if `expired`, its deadline passed
    unnoticed."""
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    agreed_by_an_earlier_release(monkeypatch)
    row = agree(h, publication, first, second, kind)
    with monkeypatch.context() as earlier:
        earlier.setattr(worker, 'watch_agreed_swaps', lambda _engine: 0)  # its worker knew nothing of this
        audience_ready(h)
    if not expired:
        return row, publication, first, second
    later = expiry(h, row['id']) + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: later)
    assert h.get('staff', '/api/swaps/' + row['id'])['swap']['effective_status'] == 'expired'
    return row, publication, first, second


def waiting_notices(h, role):
    return [item for item in notices(h, role) if item['title'].startswith('This agreed ')]


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
def test_a_swap_that_expired_before_the_update_waits_again_and_all_three_hear_it_once(both, monkeypatch, prepare):  # noqa: F811
    h = both  # noqa: F811
    row, _, first, second = agreed_before_the_update(h, monkeypatch, prepare=prepare)
    assert watched(h) == 1 and watched(h) == 0
    for role in READERS:
        notice, = waiting_notices(h, role)
        assert notice['title'] == 'This agreed swap still waits for approval' and 'withdraw it' in notice['message']
        assert ' Both people agreed. It can be approved until the first duty begins. ' in notice['message']
    swap = h.get('staff', '/api/swaps/' + row['id'])['swap']
    assert swap['effective_status'] == row['status']
    due = begins(h, first, second) - timedelta(hours=24)
    freeze_clock(monkeypatch, lambda: due)
    assert watched(h) == 0  # that notice was the reminder
    if prepare:
        approve(h, swap)
        assert h.get('staff', '/api/swaps/' + row['id'])['swap']['status'] == 'published'


@pytest.mark.parametrize('goes_on', [True, False], ids=['goes on', 'ends'])
@pytest.mark.parametrize('when', ['before the first look', 'before it is sent'])
@pytest.mark.parametrize('changed', ['leave', 'rule'])
def test_an_expired_swap_whose_change_is_made_anew_is_told_once_how_it_goes_on(both, monkeypatch, changed, when, goes_on):  # noqa: F811
    h = both  # noqa: F811
    row, _, first, second = agreed_before_the_update(h, monkeypatch, kind='give' if changed == 'rule' else 'exchange')

    def change():
        if changed == 'rule':  # the second person has 20 hours between the duty they take and their own one
            h.policy({'kind': 'min_rest', 'hours': 11 if goes_on else 24})
            return
        who, day = (h.seed['people'][2], '2026-10-07') if goes_on else (h.seed['people'][1], '2026-10-04')
        h.command('coordinator', 'availability.record', {'person_id': who, 'kind': 'recorded_leave', 'private_reason': 'Synthetic',
                                                         'start': day + 'T08:00:00+02:00', 'end': day + 'T12:00:00+02:00'})
    if when == 'before the first look':
        change()
    worker._agreed_swaps_watched.clear()
    assert worker.watch_agreed_swaps(h.app.state.engine) == 1
    if when == 'before it is sent':
        change()
    audience_ready(h)
    assert [waiting_notices(h, role) for role in READERS] == [[], [], []]
    watched(h)
    audience_ready(h)
    watched(h)
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['status'] == ('reviewing' if goes_on else 'withdrawn')
    assert [(len(waiting_notices(h, role)), len(ended_notices(h, role))) for role in READERS] == [(int(goes_on), int(not goes_on))] * 3
    if goes_on:
        assert ' Both people agreed. It can be approved until the first duty begins. ' in waiting_notices(h, 'staff')[0]['message']
        due = begins(h, first, second) - timedelta(hours=20)
        freeze_clock(monkeypatch, lambda: due)
        assert watched(h) == 0  # that notice was the reminder
        approve(h, swap)
        assert h.get('staff', '/api/swaps/' + swap['id'])['swap']['status'] == 'published'


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
@pytest.mark.parametrize('goes_on', [True, False], ids=['goes on', 'ends'])
def test_an_expired_swap_is_not_forgotten_when_a_change_is_published_before_the_first_look(both, monkeypatch, goes_on, prepare):  # noqa: F811
    h = both  # noqa: F811
    row, publication, first, second = agreed_before_the_update(h, monkeypatch, prepare=prepare)
    unrelated_change(h, publication) if goes_on else change_published_by_a_person(h, publication, first)
    for _ in range(2):
        audience_ready(h)
        watched(h)
    swap = newest(h, row['id'])
    assert (swap['id'] != row['id'], swap['effective_status']) == ((True, row['status']) if goes_on else (False, 'withdrawn'))
    assert [(len(waiting_notices(h, role)), len(ended_notices(h, role))) for role in READERS] == [(int(goes_on), int(not goes_on))] * 3
    if not goes_on:
        all_hear(h, swaps.DUTY_REASSIGNED)
    elif prepare:
        due = begins(h, first, second) - timedelta(hours=20)
        freeze_clock(monkeypatch, lambda: due)
        assert watched(h) == 0  # that notice was the reminder
        approve(h, swap)
        assert h.get('staff', '/api/swaps/' + swap['id'])['swap']['status'] == 'published'


@pytest.mark.parametrize('role', ['staff', 'staff_two'])
def test_either_person_can_withdraw_a_swap_that_waits_again(h, monkeypatch, role):  # noqa: F811
    row, *_ = agreed_before_the_update(h, monkeypatch)
    assert watched(h) == 1
    assert transition(h, h.get(role, '/api/swaps/' + row['id'])['swap'], 'withdraw', role)['swap']['status'] == 'withdrawn'


def _published_by_an_earlier_release(change):
    """The rota was changed after the deadline and still before the update."""
    def since(h, monkeypatch, row, publication, first, second):
        with monkeypatch.context() as earlier:
            earlier.setattr(swaps, 'watch_before_publication', lambda *_args: None)
            earlier.setattr('apps.api.services.published_changes.continue_swaps', lambda *_args: None)
            change(h, publication, first)
    return since


_duty_changed = _published_by_an_earlier_release(lambda h, publication, first: change_published_by_a_person(h, publication, first))
_newer_version = _published_by_an_earlier_release(lambda h, publication, _first: unrelated_change(h, publication))


def _person_left(h, monkeypatch, row, publication, first, second):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff_two']).disabled = True


def _offered_again(h, monkeypatch, row, publication, first, second):
    give(h, publication, first, recipient=h.seed['people'][2])


def _offered_again_and_withdrawn(h, monkeypatch, row, publication, first, second):
    transition(h, give(h, publication, first, recipient=h.seed['people'][2]), 'withdraw')


def _return_duty_offered(h, monkeypatch, row, publication, first, second):
    give(h, publication, second, 'staff_two', h.seed['people'][2])


def _no_time_left(h, monkeypatch, row, publication, first, second):
    late = begins(h, first, second) - timedelta(hours=24)
    freeze_clock(monkeypatch, lambda: late)


def _change_archived(h, monkeypatch, row, publication, first, second):
    workspace = h.detail(row['workspace_id'])['workspace']
    h.command('coordinator', 'workspace.archive', {'reason': 'Tidy up the outdated change'}, workspace['id'], workspace['revision'])


@pytest.mark.parametrize('since', [_duty_changed, _newer_version, _person_left, _offered_again, _offered_again_and_withdrawn,
                                   _return_duty_offered, _no_time_left, _change_archived],
                         ids=['duty_changed', 'newer_version', 'person_left', 'offered_again', 'offered_again_and_withdrawn',
                              'return_duty_offered', 'no_time_left', 'change_archived'])
def test_otherwise_a_swap_that_expired_before_the_update_stays_as_it_is(h, monkeypatch, since):  # noqa: F811
    row, publication, first, second = agreed_before_the_update(h, monkeypatch)
    since(h, monkeypatch, row, publication, first, second)

    def stored():
        with transaction(h.app.state.engine) as db:
            return (db.get(m.SwapRequest, row['id']).status,
                    sorted(db.scalars(select(m.SwapEvent.action).where(m.SwapEvent.swap_id == row['id']))),
                    sorted(db.scalars(select(m.Outbox.event_key).where(m.Outbox.payload['swap_id'].as_string() == row['id']))))
    before = stored()
    watched(h)
    assert stored() == before
    assert h.get('coordinator', '/api/swaps/' + row['id'])['swap']['effective_status'] == 'expired'
    assert [waiting_notices(h, role) for role in ('staff', 'approver')] == [[], []]


def test_a_swap_agreed_before_the_update_whose_offer_still_runs_waits_without_a_word(h, monkeypatch):  # noqa: F811
    row, *_ = agreed_before_the_update(h, monkeypatch, expired=False)
    told = {role: len(notices(h, role)) for role in READERS}
    assert watched(h) == 1 and watched(h) == 0
    later = expiry(h, row['id']) + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: later)
    assert watched(h) == 0 and h.get('staff', '/api/swaps/' + row['id'])['swap']['effective_status'] == 'reviewing'
    assert {role: len(notices(h, role)) for role in READERS} == told


@pytest.mark.parametrize('duty', ['given twice', 'given in return twice'])
def test_of_two_agreements_for_one_duty_the_published_one_ends_the_other(both, monkeypatch, duty):  # noqa: F811
    """Two agreements that both name one duty can exist from before the update. The first one published ends the other."""
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    with monkeypatch.context() as earlier:
        agreed_by_an_earlier_release(earlier)
        if duty == 'given twice':  # the first person's duty, for the second and for the third
            winner = agree(h, publication, first, None, 'give')
            row = give(h, publication, first, recipient=h.seed['people'][2])
            other = transition(h, transition(h, row, 'accept', 'staff_three')['swap'], 'confirm')['swap']
            of_other, not_in_it = ('staff', 'staff_three'), 'staff_two'
        else:  # the second person's duty, in return for the first one's and for the third one's
            winner = agree(h, publication, first, second)
            row = h.command('staff_three', 'swap.offer', {**payload(publication, third_duty(h, publication), 'exchange'),
                                                          'recipient_person_id': h.seed['people'][1]})['swap']
            row = transition(h, row, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'This duty in return'})['swap']
            other = transition(h, row, 'confirm', 'staff_three')['swap']
            of_other, not_in_it = ('staff_two', 'staff_three'), 'staff'
    assert winner['status'] == other['status'] == 'reviewing'
    audience_ready(h)
    approve(h, winner)
    audience_ready(h)
    assert h.get('coordinator', '/api/swaps/' + winner['id'])['swap']['status'] == 'published'
    ended = newest(h, other['id'])
    assert ended['id'] == other['id'] and ended['status'] == 'withdrawn'
    assert h.detail(other['workspace_id'])['workspace']['archived_at']
    for role in (*of_other, 'approver'):
        notice, = ended_notices(h, role)
        assert swaps.DUTY_REASSIGNED in notice['message']
    assert ended_notices(h, not_in_it) == []
    assert watched(h) == 0


def trainees_agreed_swap(h, *, rank='category'):  # noqa: F811
    """A trainee gives their duty to a fourth colleague, agreed and in review. Then another person takes the supervisor's
    place on that duty, and with it the trainee. Returns the swap and who is who."""
    _base_source_pair(h)
    old, new, trainee = h.seed['people']
    with transaction(h.app.state.engine, write=True) as db:
        colleague = m.Person(organisation_id=h.seed['organisation_id'], display_name='Fictional fourth colleague')
        add_department_people(h, db, [colleague])
        base = {'department_id': h.seed['department_id'], 'person_id': colleague.id, 'starts_on': date(2020, 1, 1)}
        db.add_all([m.Membership(category_id=h.seed[rank], **base), m.Eligibility(service_id=h.seed['services'][0], **base)])
        taker = colleague.id
    identity(h, 'staff_four', ['staff'], taker)
    typ = h.configure('assignment_types', {'name': 'Synthetic supervised clinic', 'starts_on': '2020-01-01', 'definition': {
        'supervision': {'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
                        'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']
    seat = {'start': '2026-11-03T08:00:00+01:00', 'end': '2026-11-03T12:00:00+01:00'}
    w = fast_shift(h, fast_workspace(h, start='2026-11-01', end='2026-11-08'), *seat.values(), typ=typ['id'], people=[
        {**seat, 'person_id': old, 'participation': 'supervisor'},
        {**seat, 'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': old}])['workspace']
    publication = fast_publish(h, w)['publication_id']
    seats = {p['person_id']: p['id'] for p in published_shifts(h, publication)[0]['participants']}
    row = give(h, publication, seats[trainee], 'staff_three', taker)
    row = transition(h, transition(h, row, 'accept', 'staff_four')['swap'], 'confirm', 'staff_three')['swap']
    assert row['status'] == 'reviewing'
    audience_ready(h)

    def another_supervisor():
        latest = change_published_by_a_person(h, publication, seats[old], assignment_id=seats[old], person_id=new)
        assert supervisors(h, latest) == {new: None, trainee: new}
    return row, another_supervisor, new, taker


def supervisors(h, publication):  # noqa: F811
    return {p['person_id']: p['supervisor_person_id'] for p in published_shifts(h, publication)[0]['participants']}


def test_a_trainees_swap_goes_on_when_only_the_supervisor_changed(both):  # noqa: F811
    h = both  # noqa: F811
    row, another_supervisor, new, taker = trainees_agreed_swap(h)
    another_supervisor()
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['status'] == 'reviewing' and ended_notices(h, 'staff_three') == []
    # The approver reads the supervisor of today, never the one the two agreed under.
    session, = h.get('approver', '/api/workspaces/' + swap['workspace_id'])['change_diff']['sessions']
    assert {p['person_id']: p['supervisor_person_id'] for p in session['after']['participants']} == {new: None, taker: new}
    approve(h, swap)
    done = h.get('staff_three', '/api/swaps/' + swap['id'])['swap']
    assert done['status'] == 'published' and supervisors(h, done['result_publication_id']) == {new: None, taker: new}


def test_a_trainees_swap_ends_when_the_taker_may_not_be_paired_with_the_new_supervisor(h):  # noqa: F811
    row, another_supervisor, new, _ = trainees_agreed_swap(h, rank='trainee_category')
    # The new supervisor may have the trainee's rank, not the taker's.
    h.policy({'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [h.seed['category']]}, {'person_id': new})
    another_supervisor()
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    all_hear(h, swaps.NOT_A_PAIR, about='staff_four', roles=('staff_three', 'staff_four', 'approver'))


def test_a_trainees_swap_never_goes_on_without_a_supervisor(h):  # noqa: F811
    row, another_supervisor, new, _ = trainees_agreed_swap(h)
    another_supervisor()
    with transaction(h.app.state.engine, write=True) as db:  # before the worker looks, the new one may no longer supervise
        for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == new,
                m.CapabilityGrant.capability_id == h.seed['supervisor_capability'])):
            grant.revoked = True
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'withdrawn' and swap['workspace_id'] is None
    all_hear(h, swaps.NO_SUPERVISOR, about='staff_four', roles=('staff_three', 'staff_four', 'approver'))


BROKEN_BY = {
    # The first person gets 5 Oct in the swap and 6 Oct by the other change: 20 hours between them.
    'rest': ({'kind': 'min_rest', 'hours': 24}, 'exchange', 0, 'too little rest'),
    # The second person has 5 Oct, gets 6 Oct by the other change and 4 Oct in the swap: 12 hours in seven days.
    'hours': ({'kind': 'max_hours', 'hours': 8, 'window': 'rolling', 'window_days': 7}, 'give', 1, swaps.TOO_MANY_HOURS)}


@pytest.mark.parametrize('limit', list(BROKEN_BY))
def test_a_swap_that_would_now_break_a_mandatory_limit_is_refused_and_ends_with_the_reason(both, limit):  # noqa: F811
    """Each change keeps the limit by itself, the swap on top of the other one does not."""
    h = both  # noqa: F811
    rule, kind, gets_it, words = BROKEN_BY[limit]
    publication, first, second, _ = _base_source_pair(h)
    h.policy(rule)
    row = agree(h, publication, first, second, kind)
    assert row['status'] == 'reviewing'
    audience_ready(h)
    latest = change_published_by_a_person(h, publication, third_duty(h, publication), person_id=h.seed['people'][gets_it])
    issued = published_shifts(h, latest)
    # It goes on, and its next step is refused already before the worker has looked: the old check counts for nothing.
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['status'] == 'accepted' and ended_notices(h, 'staff') == []
    old = h.detail(row['workspace_id'])['workspace']
    assert h.lifecycle(old, 'approve', 'approver', status=409)['error']['code']
    assert transition(h, swap, 'prepare', 'coordinator', status=422)['error']['code'] == 'SWAP_INVALID'
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    all_hear(h, words, about=('staff', 'staff_two')[gets_it])
    assert published_shifts(h, latest) == issued
    versions = h.get('coordinator', '/api/publications')['publications']
    assert max(versions, key=lambda item: item['sequence'])['id'] == latest


def test_a_limit_added_after_the_recheck_still_stops_the_publication(h):  # noqa: F811
    """The swap went on and waits for its approver. What is checked then are the rules of that moment."""
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    latest = unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'reviewing'
    h.policy({'kind': 'min_rest', 'hours': 24})
    refused = h.lifecycle(h.detail(swap['workspace_id'])['workspace'], 'approve', 'approver', status=(409, 422))
    assert refused['error']['code'] in {'STALE_INPUTS', 'VALIDATION_FAILED'}
    versions = h.get('coordinator', '/api/publications')['publications']
    assert max(versions, key=lambda item: item['sequence'])['id'] == latest


def two_agreed_swaps(h):  # noqa: F811
    """Two swaps in review on one rota, without a duty in common: 4 and 5 Oct are exchanged, 6 Oct is given to the first person."""
    publication, first, second, _ = _base_source_pair(h)
    one = agree(h, publication, first, second)
    row = give(h, publication, third_duty(h, publication), 'staff_three', h.seed['people'][0])
    two = transition(h, transition(h, row, 'accept')['swap'], 'confirm', 'staff_three')['swap']
    assert one['status'] == two['status'] == 'reviewing'
    audience_ready(h)
    return one, two


def both_are_published(h, one, two):  # noqa: F811
    done = [newest(h, row['id']) for row in (one, two)]
    assert [swap['status'] for swap in done] == ['published', 'published']
    versions = h.get('coordinator', '/api/publications')['publications']
    latest = max(versions, key=lambda item: item['sequence'])
    assert latest['id'] in {swap['result_publication_id'] for swap in done} and len(versions) == 3
    people = h.seed['people']
    owners = [shift['participants'][0]['person_id'] for shift in sorted(published_shifts(h, latest['id']), key=lambda s: s['start'])]
    assert owners == [people[1], people[0], people[0]]
    assert [ended_notices(h, role) for role in (*READERS, 'staff_three')] == [[], [], [], []]


@pytest.mark.parametrize('order', [(0, 1), (1, 0)], ids=['first then second', 'second then first'])
def test_two_agreed_swaps_are_published_one_after_the_other(both, order):  # noqa: F811
    h = both  # noqa: F811
    swaps_agreed = two_agreed_swaps(h)
    for index in order:
        approve(h, newest(h, swaps_agreed[index]['id']))
        audience_ready(h)
    both_are_published(h, *swaps_agreed)


@pytest.mark.postgres
def test_two_agreed_swaps_approved_at_the_same_moment_are_both_published_in_the_end(pg):  # noqa: F811
    h = pg  # noqa: F811
    identity(h, 'approver_two', ['approver'])
    agreed = two_agreed_swaps(h)
    candidates = [h.detail(row['workspace_id'])['workspace'] for row in agreed]
    clients = [h.client('approver'), h.client('approver_two')]
    barrier = threading.Barrier(2)

    def press(index):
        barrier.wait()
        return clients[index].post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={
            'kind': 'workspace.approve', 'payload': {'reason': 'Independent test review decision'},
            'target_id': candidates[index]['id'], 'expected_revision': candidates[index]['revision']}).status_code
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(press, range(2)))
    # One is published. The other approver is refused, as the rota they looked at is no longer the current one.
    assert sorted(answers) == [200, 409]
    assert len(h.get('coordinator', '/api/publications')['publications']) == 2
    late = agreed[answers.index(409)]
    audience_ready(h)
    swap = newest(h, late['id'])
    assert swap['id'] != late['id'] and swap['status'] == 'reviewing'
    approve(h, swap)
    audience_ready(h)
    both_are_published(h, *agreed)


def done_notices(h, role):  # noqa: F811
    return [item for item in notices(h, role) if item['title'].endswith(' is already done')]


@pytest.mark.parametrize('stuck', [True, False], ids=['not prepared', 'in review'])
def test_a_coordinator_who_gives_the_duty_to_the_agreed_colleague_by_hand_ends_the_give_away_as_done(both, monkeypatch, stuck):  # noqa: F811
    """Tried on v0.1.4: nobody heard anything. All three hear it once, and nothing sounds as if the colleague lost the duty."""
    h = both  # noqa: F811
    publication, first, _, _ = _base_source_pair(h)
    if stuck:
        def refused(*_args, **_kwargs):
            raise Problem(422, 'SWAP_INVALID', 'The complete duty transfer failed validation; no change was saved')
        with monkeypatch.context() as unprepared:
            unprepared.setattr(swaps, 'prepare', refused)
            row = agree(h, publication, first, None, 'give')
        assert row['status'] == 'accepted' and row['prepare_refusal']
    else:
        row = agree(h, publication, first, None, 'give')
        assert row['status'] == 'reviewing'
    audience_ready(h)
    latest = change_published_by_a_person(h, publication, first, person_id=h.seed['people'][1])
    audience_ready(h)
    assert published_shifts(h, latest)[0]['participants'][0]['person_id'] == h.seed['people'][1]
    assert newest(h, row['id'])['status'] == 'withdrawn'
    for role in (*READERS, 'coordinator'):
        assert ended_notices(h, role) == []
        notice, = done_notices(h, role)
        assert swaps.ALREADY_DONE in notice['message']
        assert not [words for words in ('somebody else', 'offered again', 'nothing was swapped') if words in notice['message']]
    assert done_notices(h, 'staff_three') == []


def test_half_of_an_exchange_done_by_hand_is_said_as_it_is(h):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    change_published_by_a_person(h, publication, first, person_id=h.seed['people'][1])
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    for role in READERS:
        notice, = ended_notices(h, role)
        assert swaps.PARTLY_DONE in notice['message'] and 'nothing was swapped' not in notice['message']


def test_a_paused_organisation_is_left_alone_until_it_runs_again(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    agree(h, publication, first, second)
    audience_ready(h)
    due = begins(h, first, second) - timedelta(hours=24)
    freeze_clock(monkeypatch, lambda: due)

    def pause(moment):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Organisation, h.seed['organisation_id']).paused_at = moment
    pause(due)
    assert watched(h) == 0
    pause(None)
    assert watched(h) == 1


def november(h, *days):  # noqa: F811
    """A rota from 1 to 15 November with one duty for each (day, person)."""
    w = fast_workspace(h, start='2026-11-01', end='2026-11-15')
    return fast_publish(h, november_duties(h, w, *days))['publication_id']


def november_duties(h, w, *days):  # noqa: F811
    for day, who in days:
        w = fast_shift(h, w, f'2026-11-{day:02}T08:00:00+01:00', f'2026-11-{day:02}T12:00:00+01:00', people=[h.seed['people'][who]])['workspace']
    return w


def november_rota_from(h, publication, start, *days):  # noqa: F811
    w = h.command('coordinator', 'workspace.create', {'name': 'Synthetic new rota', 'starts_on': f'2026-11-{start:02}', 'ends_on': '2026-11-15',
                                                      'replaces_publication_id': publication})['workspace']
    return fast_publish(h, november_duties(h, w, *days))['publication_id']


def agreed_in_november(h, kind):  # noqa: F811
    """The first person's 3rd for the second one's 5th, or given to them, in review. The third person has the 10th."""
    _base_source_pair(h)
    publication = november(h, (3, 0), (5, 1), (10, 2))
    first, second = (shift['participants'][0]['id'] for shift in sorted(published_shifts(h, publication), key=lambda s: s['start'])[:2])
    row = agree(h, publication, first, second, kind)
    assert row['status'] == 'reviewing'
    audience_ready(h)
    return publication, row


def approved_and_published(h, row, kind):  # noqa: F811
    """What proves that a swap goes on: its approver approves it and the two duties change hands."""
    swap = newest(h, row['id'])
    assert swap['status'] == swap['effective_status'] == 'reviewing'
    assert [ended_notices(h, role) for role in READERS] == [[], [], []]
    approve(h, swap)
    done = h.get('staff', '/api/swaps/' + swap['id'])['swap']
    assert done['status'] == 'published'
    owners = {shift['start'][:10]: shift['participants'][0]['person_id'] for shift in published_shifts(h, done['result_publication_id'])}
    people = h.seed['people']
    assert (owners['2026-11-03'], owners['2026-11-05']) == (people[1], people[0] if kind == 'exchange' else people[1])


@pytest.mark.parametrize('kind', ['exchange', 'give'])
@pytest.mark.parametrize('other', ['one change', 'two in a row', 'new rota before', 'new rota after', 'new rota after, in time'])
def test_after_the_reply_deadline_an_agreed_swap_still_survives_another_publication(both, monkeypatch, other, kind):  # noqa: F811
    """The copy for the new version is asked before it is saved: what the swap it comes from records must count for it."""
    h = both  # noqa: F811
    publication, row = agreed_in_november(h, kind)
    if other != 'new rota after, in time':
        later = expiry(h, row['id']) + timedelta(hours=1)
        freeze_clock(monkeypatch, lambda: later)
    if other == 'new rota before':
        november_rota_from(h, publication, 2, (3, 0), (5, 1), (10, 2))
    elif other.startswith('new rota after'):
        november_rota_from(h, publication, 8, (10, 2))
    else:
        for taker in (0, 2)[:2 if other == 'two in a row' else 1]:
            publication = change_published_by_a_person(h, publication, third_duty(h, publication), person_id=h.seed['people'][taker])
    audience_ready(h)
    approved_and_published(h, row, kind)


@pytest.mark.parametrize('case', ['with both duties', 'without them', 'after them'])
def test_an_expired_swap_is_not_forgotten_when_a_new_rota_comes_before_the_first_look(both, monkeypatch, case):  # noqa: F811
    h = both  # noqa: F811
    agreed_by_an_earlier_release(monkeypatch)
    with monkeypatch.context() as earlier:
        earlier.setattr(worker, 'watch_agreed_swaps', lambda _engine: 0)
        publication, row = agreed_in_november(h, 'exchange')
    later = expiry(h, row['id']) + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: later)
    assert newest(h, row['id'])['effective_status'] == 'expired'
    november_rota_from(h, publication, *{'with both duties': (2, (3, 0), (5, 1), (10, 2)), 'without them': (2, (10, 2)),
                                         'after them': (8, (10, 2))}[case])
    for _ in range(2):
        audience_ready(h)
        watched(h)
    ends = case == 'without them'
    assert [(len(waiting_notices(h, role)), len(ended_notices(h, role))) for role in READERS] == [(int(not ends), int(ends))] * 3
    if ends:
        all_hear(h, swaps.DUTY_CLOSED)
    else:
        approved_and_published(h, row, 'exchange')


def test_a_new_rota_after_the_duties_that_leaves_too_little_rest_ends_the_swap(both):  # noqa: F811
    """The first person would get the 5th, and has the 6th in the new rota."""
    h = both  # noqa: F811
    publication, row = agreed_in_november(h, 'exchange')
    h.policy({'kind': 'min_rest', 'hours': 24})
    november_rota_from(h, publication, 6, (6, 0))
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    all_hear(h, 'too little rest', about='staff')


def test_a_declined_swap_comes_back_by_undo_after_the_reply_deadline(both, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=False, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    later = expiry(h, row['id']) + timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: later)
    declined = transition(h, row, 'reject', 'coordinator')['swap']
    again = transition(h, declined, 'undo', 'coordinator')['swap']
    assert again['status'] == again['effective_status'] == 'accepted'
    prepared = transition(h, again, 'prepare', 'coordinator')['swap']
    h.lifecycle(h.detail(prepared['workspace_id'])['workspace'], 'submit')
    approve(h, prepared)
    assert h.get('staff', '/api/swaps/' + again['id'])['swap']['status'] == 'published'


@pytest.mark.parametrize('code,reason', [('SWAP_ACCESS_REVOKED', swaps.PERSON_UNAVAILABLE), ('SWAP_ASSIGNMENT_UNAVAILABLE', swaps.DUTY_UNAVAILABLE),
                                         ('SWAP_ALREADY_STARTED', swaps.DUTY_BEGUN), ('SWAP_STALE', swaps.NOT_POSSIBLE)])
def test_a_swap_that_cannot_go_on_says_the_true_reason(h, monkeypatch, code, reason):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)

    def refused(*_args):
        raise Problem(409, code, 'Synthetic refusal')
    with monkeypatch.context() as gate, transaction(h.app.state.engine, write=True) as db:
        gate.setattr(swaps, 'assert_live', refused)
        swaps.prepare_again(db, db.get(m.SwapRequest, row['id']))
    audience_ready(h)
    all_hear(h, reason, about='somebody' if code == 'SWAP_ACCESS_REVOKED' else None)


def test_no_reminder_while_the_change_is_still_being_prepared(h, monkeypatch):  # noqa: F811
    """Another change is published close to the duty: whose step is next is known only after the check."""
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    soon = begins(h, first, second) - timedelta(hours=20)
    freeze_clock(monkeypatch, lambda: soon)
    unrelated_change(h, publication)
    assert watched(h) == 0
    audience_ready(h)
    assert watched(h) == 1 and newest(h, row['id'])['status'] == 'reviewing'
    assert [item['title'] for item in notices(h, 'approver') if 'still waits' in item['title']] == ['Swap still waits for approval']
    assert [item for item in notices(h, 'coordinator') if 'still waits' in item['title']] == []


def titles(h, role):  # noqa: F811
    return [item['title'] for item in notices(h, role)]


CHANGED = {'leave of somebody else': lambda h: h.command('coordinator', 'availability.record', {  # noqa: F811
               'person_id': h.seed['people'][2], 'kind': 'recorded_leave', 'private_reason': 'Synthetic private cause',
               'start': '2026-10-07T08:00:00+02:00', 'end': '2026-10-07T12:00:00+02:00'}),
           'a new rule it keeps': lambda h: h.policy({'kind': 'min_rest', 'hours': 11}),
           'a new rule it breaks': lambda h: h.policy({'kind': 'min_rest', 'hours': 24})}


@pytest.mark.parametrize('late', [False, True], ids=['at once', 'worker late'])
@pytest.mark.parametrize('what', list(CHANGED))
def test_a_change_that_no_longer_fits_the_rules_and_people_is_made_anew_or_ends_the_swap(both, monkeypatch, what, late):  # noqa: F811
    """Nobody waits for an approval that can only be refused, and nobody is reminded of one."""
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, None, 'give')  # 4 Oct for the second person, who has 5 Oct: 20 hours of rest
    audience_ready(h)
    CHANGED[what](h)
    # The page of the approver says so beside the review, by this answer; pressing Approve all the same says it too.
    assert h.get('approver', '/api/workspaces/' + row['workspace_id'])['review_progress']['stale_inputs']
    refused = approve(h, row, status=409)['error']
    assert (refused['code'], refused['message']) == ('STALE_INPUTS', swaps.BEING_PREPARED)
    told = {role: len(notices(h, role)) for role in READERS}
    if late:
        due = begins(h, first) - timedelta(hours=20)
        freeze_clock(monkeypatch, lambda: due)
    assert watched(h) == 1 and {role: len(notices(h, role)) for role in READERS} == told
    audience_ready(h)
    swap = newest(h, row['id'])
    if what == 'a new rule it breaks':
        assert swap['status'] == 'withdrawn'
        all_hear(h, 'too little rest', about='staff_two')
        assert 'still waits' not in ' '.join(titles(h, 'approver'))
        return
    assert swap['status'] == 'reviewing' and swap['workspace_id'] != row['workspace_id']
    assert watched(h) == int(late) and watched(h) == 0
    assert titles(h, 'approver').count('Give-away still waits for approval') == int(late)
    approve(h, swap)
    assert h.get('staff', '/api/swaps/' + swap['id'])['swap']['status'] == 'published'


def test_a_change_is_not_made_anew_twice_within_ten_minutes(both, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    publication, first, _, _ = _base_source_pair(h)
    row = agree(h, publication, first, None, 'give')
    audience_ready(h)

    def leave(day):
        h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][2], 'kind': 'recorded_leave', 'private_reason': 'Synthetic',
                                                         'start': f'2026-10-{day:02}T08:00:00+02:00', 'end': f'2026-10-{day:02}T12:00:00+02:00'})
    leave(7)
    assert watched(h) == 1  # the first one is made at once
    audience_ready(h)
    second = newest(h, row['id'])
    assert second['id'] != row['id'] and second['status'] == 'reviewing'
    with transaction(h.app.state.engine) as db:
        made = aware(db.get(m.SwapRequest, second['id']).created_at)
    leave(8)
    freeze_clock(monkeypatch, lambda: made + timedelta(minutes=10, seconds=-1))
    assert watched(h) == 0 and newest(h, row['id'])['id'] == second['id']
    freeze_clock(monkeypatch, lambda: made + timedelta(minutes=10))
    assert watched(h) == 1
    audience_ready(h)
    third = newest(h, row['id'])
    assert third['id'] != second['id'] and watched(h) == 0
    approve(h, third)
    assert h.get('staff', '/api/swaps/' + third['id'])['swap']['status'] == 'published'


def reminded(h, monkeypatch, row, first):  # noqa: F811
    """Who has a reminder about this swap, and its words: 20 hours before its first duty, with a worker that comes late."""
    due = begins(h, first) - timedelta(hours=20)
    freeze_clock(monkeypatch, lambda: due)
    audience_ready(h)
    assert watched(h) <= 1 and watched(h) == 0
    with transaction(h.app.state.engine) as db:
        roles = [role for role in ('approver', 'approver_two', 'both_roles', 'coordinator')
                 if role in h.seed['identities'] and not db.get(m.Identity, h.seed['identities'][role]).disabled]
    found = {role: [item['message'] for item in notices(h, role) if 'still waits' in item['title']] for role in roles}
    assert all(len(messages) <= 1 for messages in found.values())
    return {role: messages[0] for role, messages in found.items() if messages}


def prepared_by(h, publication, first, second, role):  # noqa: F811
    swap_automation(h, prepare=False, publish=False)
    return transition(h, agree(h, publication, first, second), 'prepare', role)['swap']


def test_the_reminder_goes_to_those_who_can_decide(both, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    identity(h, 'both_roles', ['coordinator', 'approver'])
    row = prepared_by(h, publication, first, second, 'both_roles')
    h.lifecycle(h.detail(row['workspace_id'])['workspace'], 'submit')
    got = reminded(h, monkeypatch, row, first)
    assert list(got) == ['approver'] and 'Open Requests to decide' in got['approver']


def test_the_reminder_of_a_second_step_leaves_out_who_took_the_first(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    route(h, steps=[{'key': key, 'label': key, 'role': 'approver'} for key in ('first', 'second')])
    identity(h, 'approver_two', ['approver'])
    row = agree(h, publication, first, second)
    approve(h, row)
    assert h.detail(row['workspace_id'])['workspace']['status'] == 'submitted'
    assert list(reminded(h, monkeypatch, row, first)) == ['approver_two']


@pytest.mark.parametrize('state,words', [('draft', 'Send it for approval'), ('approved', 'Publish it'), ('nobody', 'Nobody can approve it')])
def test_the_coordinator_is_reminded_where_no_approver_can_act(h, monkeypatch, state, words):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    identity(h, 'both_roles', ['coordinator', 'approver'])
    row = prepared_by(h, publication, first, second, 'both_roles' if state == 'nobody' else 'coordinator')
    if state == 'nobody':
        with transaction(h.app.state.engine, write=True) as db:
            for role in ('approver', 'admin'):
                db.get(m.Identity, h.seed['identities'][role]).disabled = True
    if state != 'draft':
        h.lifecycle(h.detail(row['workspace_id'])['workspace'], 'submit')
    if state == 'approved':
        approve(h, row)
    got = reminded(h, monkeypatch, row, first)
    assert set(got) == {'coordinator', 'both_roles'} and all(words in message for message in got.values())


def test_a_reminder_that_waits_is_worked_out_when_it_is_sent(h, monkeypatch):  # noqa: F811
    """The change went back to draft before the worker sent it: the approver has nothing to decide."""
    publication, first, second, _ = _base_source_pair(h)
    row = prepared_by(h, publication, first, second, 'coordinator')
    w = h.lifecycle(h.detail(row['workspace_id'])['workspace'], 'submit')['workspace']
    audience_ready(h)
    due = begins(h, first) - timedelta(hours=20)
    freeze_clock(monkeypatch, lambda: due)
    worker._agreed_swaps_watched.clear()
    assert worker.watch_agreed_swaps(h.app.state.engine) == 1
    h.lifecycle(w, 'reopen')
    assert [role for role in ('approver', 'coordinator') if role in reminded(h, monkeypatch, row, first)] == ['coordinator']


def test_only_the_end_is_sent_when_the_agreement_was_not_sent_yet(both):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)  # the worker has sent nothing about it
    change_published_by_a_person(h, publication, first)
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    for role in ('staff', 'staff_two'):
        assert [title for title in titles(h, role) if title.startswith(('Swap', 'Your swap'))] == ['Your swap ended']


def test_whoever_worked_on_an_earlier_change_cannot_approve_after_a_withdrawal_and_undo(both):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    identity(h, 'both_roles', ['coordinator', 'approver'])
    row = prepared_by(h, publication, first, second, 'both_roles')
    audience_ready(h)
    unrelated_change(h, publication)
    carried = newest(h, row['id'])
    gone = transition(h, carried, 'withdraw')['swap']
    audience_ready(h)  # the withdrawal has been sent: for the notices the swap starts anew
    again = transition(h, gone, 'undo')['swap']
    prepared = transition(h, again, 'prepare', 'coordinator')['swap']
    w = h.lifecycle(h.detail(prepared['workspace_id'])['workspace'], 'submit')['workspace']
    assert h.lifecycle(w, 'approve', 'both_roles', status=403)['error']['code'] == 'SELF_APPROVAL'
    h.lifecycle(w, 'approve', 'approver')
