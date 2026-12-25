"""What archiving a published rota does to its people (issue 4840): they hear once that their duties to come are withdrawn,
never that an archived rota was published, and a coordinator can say that a rota was not worked, so it counts nowhere."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import archive_effect
from apps.api.services.common import UNDO_GRACE_SECONDS
from apps.worker.main import dispatch_batch
from packages.domain.time import aware
from .test_archived_rota_counts import archive, archived_at, rest, rota, rotas, short_rests  # noqa: F401
from .governance_support import identity


def publication_of(h, workspace):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == workspace['id']))


def deliver(h):
    """The worker's own delivery of every waiting notice, whatever its time."""
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(m.Outbox.__table__.update().where(m.Outbox.state == 'queued').values(next_attempt_at=m.now()))
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch(db)


def deliver_due(h):
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch(db)


def inbox(h, role='staff'):
    return [(n['title'], n['message']) for n in h.get(role, '/api/notifications')['notifications']]


def two_people(h):
    """The staff member (A) with a duty running now and one to come, and B with one to come."""
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)
    identity(h, 'staff_b', ['staff'], person=b)
    w = rota(h, 'October rota', '10-03', '10-10', (3, '08:00', '10:00'))  # running: it is 09:00
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[a])['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[b])['workspace']
    return a, b, h.publish(w)['workspace']


def test_each_person_hears_once_which_duties_are_withdrawn(rotas):  # noqa: F811
    h = rotas
    a, b, w = two_people(h)
    deliver(h)
    before = len(inbox(h)), len(inbox(h, 'staff_b'))
    assert {k: h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")[k] for k in ('worked', 'coming', 'people')} == {
        'worked': 1, 'coming': 2, 'people': 2}
    archive(h, w)
    deliver(h)
    deliver(h)
    for role, known, day in (('staff', before[0], '05 Oct'), ('staff_b', before[1], '06 Oct')):
        mine = inbox(h, role)
        assert len(mine) == known + 1
        title, message = mine[0]
        assert title == 'Your duties in October rota changed' and day in message and 'Now: No duty' in message
    assert not any('03 Oct' in message for _, message in inbox(h)[:1])  # the running duty was worked


def test_whoever_has_a_duty_tonight_hears_of_the_archive_and_of_the_way_back(rotas):  # noqa: F811
    """The day of the archive stays with the archived rota, but a duty that has not begun is off all the same."""
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00'), (3, '18:00', '24:00')))
    old, w = w['publication_id'], w['workspace']
    deliver(h)
    known = len(inbox(h))
    found = h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")
    assert (found['worked'], found['coming'], found['people'], found['on_duty']) == (1, 1, 1, 1)
    archive(h, w)
    deliver(h)
    with transaction(h.app.state.engine) as db:  # counted again when it was archived
        assert db.scalar(select(m.AuditEvent).where(m.AuditEvent.target_id == w['id'], m.AuditEvent.action == 'workspace.archive')).detail['on_duty'] == 1
    title, message = inbox(h)[0]
    assert len(inbox(h)) == known + 1 and title == 'Your duties in October rota changed'
    assert '18:00' in message and '08:00' not in message and 'Now: No duty' in message
    # Changed before it comes back: tonight's duty is news again, the running one is not.
    draft = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-01', 'ends_on': '2026-10-10',
                      'replaces_publication_id': old})['workspace']
    done = h.publish(h.detail(draft)['workspace'])
    with transaction(h.app.state.engine) as db:
        told = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + done['publication_id'])).payload['person_changes']
    [change] = told.values()
    assert change['removed'] == [] and [aware(d['start']).hour for d in change['added']] == [16]  # 18:00 here


def test_the_persons_own_pages_the_feed_and_who_is_on_say_the_same_as_the_notice(rotas):  # noqa: F811
    h = rotas
    me = h.get('staff', '/api/me')['person_id']
    w = h.publish(rota(h, 'October rota', '10-03', '10-10', (3, '18:00', '23:00')))['workspace']
    [duty] = h.detail(w)['shifts']
    assert [p['person_id'] for p in duty['participants']] == [me]
    feed = h.command('staff', 'calendar_feed.create', {})['path']
    today = 'start=2026-10-03&end=2026-10-04'

    def shown():
        card = h.get('staff', f'/api/people/{me}/card')
        return {'own schedule': [s['id'] for s in h.get('staff', '/api/schedule/sessions?' + today)['shifts']],
                'who is on, for a colleague': [s['id'] for s in h.get('staff', f'/api/schedule/sessions?{today}&include_colleagues=true')['shifts']],
                'who is on, for a planner': [s['id'] for s in h.get('coordinator', '/api/schedule/sessions?' + today)['shifts']],
                'own card': [duty['id']] * (duty['id'] in str(card)),
                'calendar feed': [duty['id']] * h.client('staff').get(feed).text.count('BEGIN:VEVENT')}
    theirs, gone = {key: [duty['id']] for key in shown()}, {key: [] for key in shown()}
    assert shown() == theirs
    archived = archive(h, w)
    deliver(h)
    assert 'Now: No duty' in inbox(h)[0][1] and shown() == gone
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert inbox(h)[0][1].startswith('Was: No duty') and shown() == theirs


def test_a_waiting_notice_of_an_archived_rota_is_not_sent(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    archive(h, w)
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['Your duties in October rota changed']


def test_an_archive_undone_at_once_tells_nobody_and_the_first_notice_still_goes_out(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    h.lifecycle(archive(h, w), 'restore')
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['October rota published']
    # A second time is as quiet as the first.
    h.lifecycle(archive(h, w), 'restore')
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['October rota published']


def test_back_after_a_minute_exactly_the_people_who_were_sent_the_withdrawal_hear_it(rotas, monkeypatch):  # noqa: F811
    """The withdrawal goes out seconds after the archive. Whoever read it must not stay at home (issue 4840)."""
    from .clock_support import freeze_clock
    h = rotas
    a, b, w = two_people(h)
    # C is on the rota too, with a duty that is running only: nothing of theirs is withdrawn.
    c = next(p for p in h.seed['people'] if p not in (a, b))
    identity(h, 'staff_c', ['staff'], person=c)
    change = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10',
                       'base_publication_id': publication_of(h, w)})['workspace']
    w = h.publish(h.shift(change, '2026-10-03T08:30:00+02:00', '2026-10-03T16:00:00+02:00', people=[c])['workspace'])['workspace']
    deliver(h)
    known = {role: len(inbox(h, role)) for role in ('staff', 'staff_b', 'staff_c')}
    archived = archive(h, w)
    deliver(h)
    assert {role: len(inbox(h, role)) - n for role, n in known.items()} == {'staff': 1, 'staff_b': 1, 'staff_c': 0}
    minute = m.now() + timedelta(minutes=1)
    freeze_clock(monkeypatch, lambda: minute)
    h.lifecycle(archived, 'restore')
    minute += timedelta(minutes=1)
    deliver(h)
    deliver(h)
    assert {role: len(inbox(h, role)) - n for role, n in known.items()} == {'staff': 2, 'staff_b': 2, 'staff_c': 0}
    for role, date in (('staff', '05 Oct'), ('staff_b', '06 Oct')):
        title, message = inbox(h, role)[0]
        assert title == 'Your duties in October rota changed' and message.startswith('Was: No duty') and date in message


def test_back_before_the_worker_sent_anything_nobody_hears_of_it_however_late(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:  # an hour ago, while the worker stood still
        db.get(m.Workspace, w['id']).archived_at = m.now() - timedelta(hours=1)
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == known


def test_a_rota_that_was_not_worked_counts_nowhere_and_the_history_says_who_said_so(rest):  # noqa: F811
    h = rest
    over = h.publish(rota(h, 'Test rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    draft = rota(h, 'Next rota', '10-03', '10-10', (3, '06:00', '10:00'))
    now = h.detail(over)['workspace']
    archived = h.command('coordinator', 'workspace.archive', {'reason': 'Only a trial', 'worked': False}, now['id'], now['revision'])['workspace']
    assert short_rests(h, draft) == []
    # Said wrongly, it is put right without restoring the rota.
    again = h.command('coordinator', 'workspace.worked', {'worked': True, 'reason': 'People did work it'}, archived['id'], archived['revision'])['workspace']
    assert short_rests(h, draft) == [6.0]
    h.command('coordinator', 'workspace.worked', {'worked': False, 'reason': 'It was a trial'}, again['id'], again['revision'])
    assert short_rests(h, draft) == []
    with transaction(h.app.state.engine) as db:
        said = [(e.action, e.reason, e.detail.get('worked'), e.actor_id) for e in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.target_id == over['id'], m.AuditEvent.action.in_(('workspace.archive', 'workspace.worked'))).order_by(m.AuditEvent.seq))]
    me = h.seed['identities']['coordinator']
    assert said == [('workspace.archive', 'Only a trial', False, me), ('workspace.worked', 'People did work it', True, me),
                    ('workspace.worked', 'It was a trial', False, me)]


def test_only_an_archived_published_rota_can_be_marked_and_only_by_who_may_archive_it(rotas):  # noqa: F811
    h = rotas
    live = h.detail(h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace'])['workspace']
    say = lambda role, w, status: h.command(role, 'workspace.worked', {'worked': False, 'reason': 'A trial'}, w['id'], w['revision'], status=status)
    assert say('coordinator', live, 409)['error']['code'] == 'WORKFLOW_STATE'
    archived = archive(h, live)
    say('approver', archived, 403)
    say('coordinator', archived, 200)
    plan = h.lifecycle(rota(h, 'Only a plan', '10-10', '10-17'), 'archive')['workspace']
    assert say('coordinator', plan, 409)['error']['code'] == 'WORKFLOW_STATE'


def test_home_asks_about_rotas_archived_before_the_question_existed_until_somebody_answers(rotas):  # noqa: F811
    h = rotas

    def asked(role='coordinator'):
        return [r['name'] for i in h.get(role, '/api/home')['attention'] if i['key'] == 'archived_worked' for r in i['sample']]
    over = h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    archived = archive(h, over)
    rota(h, 'Next rota', '10-03', '10-10')
    assert asked() == []  # answered when it was archived
    with transaction(h.app.state.engine, write=True) as db:  # as an earlier release archived it
        row = db.get(m.Workspace, over['id'])
        row.archive_state = {k: v for k, v in row.archive_state.items() if k not in ('worked', 'inputs')}
    archived_at(h, over, '2026-10-03T06:00:00+00:00')
    assert asked() == ['September rota'] and asked('approver') == []
    h.command('coordinator', 'workspace.worked', {'worked': True, 'reason': 'Answered on Home: worked'}, archived['id'], archived['revision'])
    assert asked() == []


def test_home_does_not_ask_about_a_rota_that_nothing_open_reads(rotas):  # noqa: F811
    h = rotas
    over = h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    archive(h, over)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, over['id'])
        row.archive_state = {k: v for k, v in row.archive_state.items() if k not in ('worked', 'inputs')}
    archived_at(h, over, '2026-10-03T06:00:00+00:00')
    rota(h, 'December rota', '12-01', '12-08')
    assert [i for i in h.get('coordinator', '/api/home')['attention'] if i['key'] == 'archived_worked'] == []


def final(h, workspace):
    with transaction(h.app.state.engine) as db:
        return archive_effect.is_final(db, db.get(m.Workspace, workspace['id']))


def withdrawal(db, publication_id):
    return db.scalar(select(m.Outbox).where(m.Outbox.event_key.startswith(archive_effect.withdrawn_key(publication_id)))
                     .order_by(m.Outbox.seq.desc()).limit(1))


def test_the_archive_is_final_once_the_worker_sent_the_withdrawal_however_long_it_stands_still(rotas):  # noqa: F811
    h = rotas
    _, b, w = two_people(h)
    pid = publication_of(h, w)
    duty = sorted(h.get('coordinator', '/api/publications/' + pid)['snapshot']['shifts'], key=lambda s: s['start'])[1]
    h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': duty['participants'][0]['id'],
              'person_id': b, 'reason': 'Waits for its approval'}, pid)
    waiting = lambda: h.get('coordinator', f'/api/publications/{pid}/pending-changes')['changes']
    before = waiting()
    assert len(before) == 1
    archived = archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        due = archive_effect.final_at(row)
        assert due == aware(row.archived_at) + timedelta(seconds=UNDO_GRACE_SECONDS)
        assert aware(withdrawal(db, pid).next_attempt_at) == due
        row.archived_at = m.now() - timedelta(hours=1)  # an hour ago, while the worker stood still
    assert not final(h, w)
    restored = h.lifecycle(archived, 'restore')['workspace']
    assert waiting() == before and not final(h, w)
    archive(h, restored)
    assert not final(h, w)
    deliver(h)
    assert final(h, w)


def test_an_archive_with_nobody_to_tell_becomes_final_too_and_nobody_hears_of_it(rotas):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-03', '10-10', (3, '08:00', '08:30')))['workspace']  # over at 09:00
    deliver(h)
    known = {role: inbox(h, role) for role in ('staff', 'approver', 'admin')}
    archived = archive(h, w)
    assert not final(h, w)
    deliver(h)
    assert final(h, w)
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert {role: inbox(h, role) for role in known} == known


def test_an_archive_of_an_earlier_release_is_final_when_its_time_is_over(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(withdrawal(db, publication_of(h, w)))
    assert not final(h, w)
    archived_at(h, w, '2026-10-03T06:00:00+00:00')
    assert final(h, w)


def test_what_ends_with_the_archive_and_the_withdrawal_happen_both_or_neither(rotas, monkeypatch):  # noqa: F811
    from apps.worker import main as worker
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    pid, known, calls = publication_of(h, w), len(inbox(h)), []
    archive(h, w)

    def ends(db, event, fails=True):
        calls.append(event.payload['publication_id'])
        db.get(m.Workspace, w['id']).archive_reason = 'Ended with it'
        db.flush()
        if fails:
            raise RuntimeError('cannot end it')

    def reason():
        with transaction(h.app.state.engine) as db:
            return db.get(m.Workspace, w['id']).archive_reason, withdrawal(db, pid).state
    monkeypatch.setattr(worker, 'on_final', ends)
    before = reason()[0]
    deliver(h)
    assert reason() == (before, 'retry') and before != 'Ended with it'
    assert len(inbox(h)) == known and not final(h, w)
    monkeypatch.setattr(worker, 'on_final', lambda db, event: ends(db, event, fails=False))
    with transaction(h.app.state.engine, write=True) as db:
        withdrawal(db, pid).next_attempt_at = m.now()
    deliver(h)
    deliver(h)
    assert reason() == ('Ended with it', 'available_in_app') and calls == [pid, pid]
    assert len(inbox(h)) == known + 1 and final(h, w)


def test_only_the_people_named_hear_of_an_archive_and_a_failed_withdrawal_dies_with_the_restore(rotas):  # noqa: F811
    """Coordinators and approvers get every publication notice: this one would tell them that the rota was published."""
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    known = {role: inbox(h, role) for role in ('approver', 'admin')}
    archived = archive(h, w)
    deliver(h)
    restored = h.lifecycle(archived, 'restore')['workspace']
    deliver(h)
    assert {role: inbox(h, role) for role in known} == known
    heard = len(inbox(h))
    again = archive(h, restored)
    with transaction(h.app.state.engine, write=True) as db:
        withdrawal(db, publication_of(h, w)).state = 'failed'
    assert not final(h, w)
    h.lifecycle(again, 'restore')
    with transaction(h.app.state.engine) as db:
        assert withdrawal(db, publication_of(h, w)).state == 'superseded'  # an operator can no longer send it
    deliver(h)
    assert len(inbox(h)) == heard


def test_a_back_notice_lost_to_a_second_archive_is_made_up_for(rotas, monkeypatch):  # noqa: F811
    """Told of the withdrawal, restored, archived again before the worker sent "back", undone: the last word stays right."""
    from .clock_support import freeze_clock
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    freeze_clock(monkeypatch)  # the second withdrawal is never due by itself, however slow the machine is
    archived = archive(h, w)
    deliver(h)
    restored = h.lifecycle(archived, 'restore')['workspace']
    again = archive(h, restored)
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch(db)  # only what is due: "back" is, and dropped; the second withdrawal is not yet
    h.lifecycle(again, 'restore')
    deliver(h)
    heard = [message for title, message in inbox(h) if title == 'Your duties in October rota changed']
    assert len(heard) == 2 and heard[0].startswith('Was: No duty') and 'Now: No duty' in heard[1]


@pytest.mark.postgres
def test_a_restore_while_the_worker_sends_waits_and_tells_the_same_people(pg, monkeypatch):
    """The withdrawal is written but not yet stored when Restore is pressed: it must not be missed."""
    from apps.worker import main as worker
    h = pg
    _, _, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, w)
    sending, go_on = Event(), Event()

    def held(db, event):
        sending.set()
        assert go_on.wait(20)
    monkeypatch.setattr(worker, 'on_final', held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            delivery = pool.submit(deliver, h)
            assert sending.wait(20)
            pressed = pool.submit(h.lifecycle, archived, 'restore')
            Event().wait(.5)
            assert not pressed.done()  # it waits for the delivery under way
        finally:
            go_on.set()
        delivery.result(30)
        assert pressed.result(30)['workspace']['status'] == 'published'
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == (known[0] + 2, known[1] + 2)
    assert inbox(h)[0][1].startswith('Was: No duty') and 'Now: No duty' in inbox(h)[1][1]


@pytest.mark.postgres
def test_a_delivery_while_restore_is_under_way_sends_no_withdrawal(pg, monkeypatch):
    from apps.api.services import restore_check
    h = pg
    _, _, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:  # due now
        withdrawal(db, publication_of(h, w)).next_attempt_at = m.now()
    told, go_on, tell = Event(), Event(), restore_check.tell

    def held(*args):
        answer = tell(*args)
        args[0].flush()
        told.set()
        assert go_on.wait(20)
        return answer
    monkeypatch.setattr(restore_check, 'tell', held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            pressed = pool.submit(h.lifecycle, archived, 'restore')
            assert told.wait(20)
            delivery = pool.submit(deliver_due, h)
            Event().wait(.5)
        finally:
            go_on.set()
        assert pressed.result(30)['workspace']['status'] == 'published'
        delivery.result(30)
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == known
