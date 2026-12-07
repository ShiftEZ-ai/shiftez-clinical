"""Published cover lead times through settings, issued rotas and the worker transports."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select, text

from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.services import published_cover_alerts, pwa, pwa_transport
from apps.worker import cover_alerts, email_delivery, main as worker, push_delivery
from packages.contracts import schemas as s
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_organisation_isolation import second_organisation
from .test_publish_test_people_guard import enabled as set_test_people_gate, rename
from .test_published_operational import update_duty
from .test_pwa_push import ready, subscribe  # noqa: F401


KIND = s.COVER_ALERT_EVENT_ID


def cover_notes(h, role='coordinator'):
    return h.get(role, f'/api/notifications?kind={KIND}')['notifications']


def reopen(h, *roles):
    for role in roles:
        if role in h.clients:
            h.clients.pop(role).close()


def issued(h, duty_start='2026-10-06T08:00:00+02:00', duty_end='2026-10-06T12:00:00+02:00', **period):
    typ = h.configure('assignment_types', {'name': 'Required cover', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 1, 'target': 2}]}})['record']['id']
    created = h.shift(h.workspace(**period), duty_start, duty_end, typ=typ)
    return h.publish(created['workspace'])['publication_id'], created['shift_id']


def record_absence(h, start, end, *, person_id=None, role='coordinator'):
    return h.command(role, 'availability.record', {'person_id': person_id or h.seed['people'][0],
        'kind': 'actual_absence', 'start': start, 'end': end, 'private_reason': 'Synthetic absence'})['record']


def enable_channels(h):
    subscribe(h, 'coordinator')
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = s.EmailSettings(smtp_enabled=True,
            sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json')
        identity = db.get(m.Identity, h.seed['identities']['coordinator'])
        identity.person_id = h.seed['people'][2]
        db.get(m.Person, identity.person_id).work_email = 'coordinator@example.org'
    event_defaults = {event['id']: {'push': 'off'} for event in s.PWA_NOTIFICATION_EVENTS if not event['required']}
    event_defaults[KIND] = {'push': 'on', 'email': 'off'}
    h.command('admin', 'notification.policy.update', {
        'department_id': h.seed['department_id'], 'push_enabled': True,
        'event_defaults': event_defaults,
        'reason': 'Enable cover alert channels'}, revision=2)
    h.command('coordinator', 'notification.preferences.update', {'department_id': h.seed['department_id'],
        'event_overrides': {KIND: {'email': 'on'}}, 'reason': 'Receive cover alerts by email'}, revision=1)


def test_cover_lead_times_default_validate_audit_and_undo(h):
    me = h.get('admin', '/api/me')
    dept, org = me['department'], me['organisation']
    defaults = s.COVER_ALERT_LEAD_TIMES['default']
    assert dept['cover_alert_lead_hours'] == defaults
    payload = {'department_name': dept['name'], 'department_revision': dept['revision'],
        'organisation_name': org['name'], 'timezone': org['timezone'], 'week_start': org['week_start'],
        'reason': 'Choose when to alert coordinators'}
    for invalid in (None, [], [0], [169], [1.5], ['2'], [True], [2, 2], list(range(1, 10))):
        h.command('admin', 'department.settings', {**payload, 'cover_alert_lead_hours': invalid},
                  dept['id'], org['revision'], status=422)
    h.command('coordinator', 'department.settings', {**payload, 'cover_alert_lead_hours': [4]},
              dept['id'], org['revision'], status=403)
    saved = h.command('admin', 'department.settings', {**payload, 'cover_alert_lead_hours': [3, 48]},
                      dept['id'], org['revision'])
    assert saved['previous']['cover_alert_lead_hours'] == defaults
    assert h.get('admin', '/api/me')['department']['cover_alert_lead_hours'] == [48, 3]
    assert saved['organisation']['revision'] == org['revision']
    h.command('admin', 'department.settings', {**saved['previous'], 'reason': 'Undo cover alert times'},
              dept['id'], org['revision'])
    assert h.get('admin', '/api/me')['department']['cover_alert_lead_hours'] == defaults
    with transaction(h.app.state.engine) as db:
        audit = list(db.execute(select(m.DefinitionHistory.reason, m.DefinitionHistory.snapshot).where(
            m.DefinitionHistory.kind == 'department_settings', m.DefinitionHistory.department_id == dept['id'])
            .order_by(m.DefinitionHistory.object_revision)))
    assert [(reason, snapshot['cover_alert_lead_hours']) for reason, snapshot in audit] == [
        (payload['reason'], [48, 3]), ('Undo cover alert times', defaults)]


@pytest.mark.parametrize('start,end,starts_on,ends_on', [
    ('2026-10-06T22:00:00+02:00', '2026-10-07T06:00:00+02:00', '2026-10-04', '2026-10-11'),
    ('2026-10-25T02:30:00+01:00', '2026-10-25T06:00:00+01:00', '2026-10-24', '2026-10-26'),
], ids=['overnight', 'dst-fall-back'])
def test_alerts_follow_elapsed_hours_and_deliver_once_per_lead(ready, monkeypatch, start, end, starts_on, ends_on):
    h = ready
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    enable_channels(h)
    identity(h, 'inbox-coordinator', ['coordinator'])
    subscribe(h, 'inbox-coordinator', endpoint='https://fcm.googleapis.com/second-capability')
    h.command('inbox-coordinator', 'notification.preferences.update', {'department_id': h.seed['department_id'],
        'event_overrides': {KIND: {'email': 'off', 'push': 'off'}}, 'reason': 'Keep cover alerts in Inbox'}, revision=1)
    engine = h.app.state.engine
    pub, duty = issued(h, start, end, start=starts_on, end=ends_on)
    record_absence(h, start, end)
    sent_email, sent_push = [], []
    monkeypatch.setattr(email_delivery, 'send',
                       lambda db, delivery, message, config, settings: sent_email.append(message))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (sent_push.append(args) or 201, None))
    old_ids = set()
    for hours in s.COVER_ALERT_LEAD_TIMES['default']:
        due = aware(start) - timedelta(hours=hours)
        now = due - timedelta(seconds=1)
        reopen(h, 'coordinator', 'inbox-coordinator')
        worker.dispatch_pending(engine)
        assert {row['id'] for row in cover_notes(h)} == old_ids
        now = due
        worker.dispatch_pending(engine)
        [note] = [row for row in cover_notes(h) if row['id'] not in old_ids]
        assert note['link'] == {'publication_id': pub, 'shift_id': duty, 'duty_date': start[:10]}
        assert h.get('coordinator', f'/api/notifications/{note["id"]}/destination')['notification']['link'] == note['link']
        email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
        push_delivery.dispatch_pending(engine, h.settings)
        assert f'/n/{note["id"]}' in sent_email[-1].get_body(preferencelist=('plain',)).get_content()
        with transaction(engine) as db:
            [(push_state, push_error, push_expiry)] = db.execute(
                select(m.Outbox.state, m.Outbox.last_error, m.PushDelivery.expires_at).join(
                m.PushDelivery, m.PushDelivery.outbox_id == m.Outbox.id).where(
                m.PushDelivery.source_outbox_id == note['outbox_id']))
        assert (push_state, push_error) == ('sent', None)
        assert aware(push_expiry) <= aware(start)
        old_ids.add(note['id'])
        # A new worker engine sees the same durable database and cannot recreate either channel.
        restarted = make_engine(h.settings.database_url, settings=h.settings)
        try:
            worker.dispatch_pending(restarted)
            email_delivery.dispatch_one(restarted, h.settings, h.seed['department_id'])
            push_delivery.dispatch_pending(restarted, h.settings)
        finally:
            restarted.dispose()
        assert {row['id'] for row in cover_notes(h)} == old_ids
        assert len(sent_email) == len(sent_push) == len(old_ids)
        assert len(cover_notes(h, 'inbox-coordinator')) == len(old_ids)
    reopen(h, 'approver', 'staff')
    assert not cover_notes(h, 'approver')
    assert not cover_notes(h, 'staff')


@pytest.mark.parametrize('pending', ['due', 'queued', 'retry'])
def test_unrelated_amendments_keep_cover_checks_channels_and_links(ready, monkeypatch, pending):
    h = ready
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    other_start, other_end = '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    enable_channels(h)
    typ = h.configure('assignment_types', {'name': 'Required cover', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    draft = h.shift(h.workspace(), start, end, typ=typ)['workspace']
    draft = h.shift(draft, other_start, other_end, people=[h.seed['people'][1]])['workspace']
    pub = h.publish(draft)['publication_id']
    engine = h.app.state.engine
    now = aware(start) - timedelta(hours=24)
    if pending != 'due':
        with transaction(engine, write=True) as db:
            [check] = cover_alerts.due_checks(db, now, 100)
            cover_alerts.enqueue(db, [check])
            parent = db.scalar(select(m.Outbox).where(m.Outbox.event_key == check['event_key']))
            parent.state = pending
    now += timedelta(minutes=1)
    reopen(h, 'coordinator', 'approver')
    draft = h.workspace(base=pub)
    short, other = h.detail(draft)['shifts']
    earlier_end = '2026-10-08T11:00:00+02:00'
    updated = update_duty(h, draft, other, end=earlier_end, participants=[
        {'person_id': h.seed['people'][1], 'start': other_start, 'end': earlier_end}])
    amended = h.publish(updated)['publication_id']
    absence = record_absence(h, start, end)
    worker.dispatch_pending(engine)
    [note] = cover_notes(h)
    assert note['link'] == {'publication_id': amended, 'shift_id': short['id'], 'duty_date': start[:10]}

    # The publication gate requires cover. The worker only observes the short duty before and after the amendment.
    h.command('coordinator', 'availability.retract', {'reason': 'Correct the recorded absence'},
              absence['id'], absence['revision'])
    draft = h.workspace(base=amended)
    short, other = h.detail(draft)['shifts']
    updated = update_duty(h, draft, other, end=other_end, participants=[
        {'person_id': h.seed['people'][1], 'start': other_start, 'end': other_end}])
    amended = h.publish(updated)['publication_id']
    record_absence(h, start, end)
    [current_note] = cover_notes(h)
    assert current_note['id'] == note['id']
    assert current_note['link'] == {'publication_id': amended, 'shift_id': short['id'], 'duty_date': start[:10]}
    destination = h.get('coordinator', f'/api/notifications/{note["id"]}/destination')
    assert destination['notification']['link'] == current_note['link']
    sent_email, sent_push = [], []
    monkeypatch.setattr(email_delivery, 'send', lambda db, delivery, message, *args: sent_email.append(message))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (sent_push.append(args) or 201, None))
    email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
    push_delivery.dispatch_pending(engine, h.settings)
    worker.dispatch_pending(engine)
    assert [item['id'] for item in cover_notes(h)] == [note['id']]
    assert len(sent_email) == len(sent_push) == 1
    assert f'/n/{note["id"]}' in sent_email[0].get_body(preferencelist=('plain',)).get_content()


def test_cover_link_follows_live_publication_privacy(h, monkeypatch):
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    rename(h, h.seed['identities']['coordinator'], 'Synthetic regular publisher')
    test_publisher = identity(h, 'test-coordinator', ['coordinator'])
    rename(h, test_publisher, 'Synthetic publisher (test)')
    pub, _ = issued(h, start, end)
    absence = record_absence(h, start, end)
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator', 'approver')
    worker.dispatch_pending(h.app.state.engine)
    [note] = cover_notes(h)
    [test_note] = cover_notes(h, 'test-coordinator')
    h.command('coordinator', 'availability.retract', {'reason': 'Correct the recorded absence'},
              absence['id'], absence['revision'])
    draft = h.workspace(base=pub)
    draft = h.shift(draft, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00',
                    people=[h.seed['people'][1]])['workspace']
    draft = h.lifecycle(draft, 'submit')['workspace']
    draft = h.lifecycle(draft, 'approve', 'approver')['workspace']
    amended = h.lifecycle(draft, 'publish', 'test-coordinator')['publication_id']
    record_absence(h, start, end)
    set_test_people_gate(h, True)
    assert cover_notes(h)[0]['link'] == {}
    h.get('coordinator', f'/api/notifications/{note["id"]}/destination', status=404)
    permitted = h.get('test-coordinator', f'/api/notifications/{test_note["id"]}/destination')
    assert permitted['notification']['link']['publication_id'] == amended


@pytest.mark.parametrize('resolved', ['filled', 'cancelled', 'removed', 'replaced'])
def test_pending_inbox_check_drops_when_issued_duty_changes(ready, monkeypatch, resolved):
    h = ready
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    enable_channels(h)
    typ = h.configure('assignment_types', {'name': 'Required cover', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    created = h.shift(h.workspace(), start, end, typ=typ)
    duty = created['shift_id']
    draft = h.shift(created['workspace'], '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00',
                    people=[h.seed['people'][1]])['workspace']
    pub = h.publish(draft)['publication_id']
    record_absence(h, start, end)
    engine = h.app.state.engine
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator', 'approver')
    worker.dispatch_pending(engine)
    [note] = cover_notes(h)
    now = aware(start) - timedelta(hours=2)
    reopen(h, 'coordinator', 'approver')
    with transaction(engine, write=True) as db:
        [check] = cover_alerts.due_checks(db, now, 100)
        cover_alerts.enqueue(db, [check])
    now += timedelta(seconds=1)
    amendment = h.workspace(base=pub)
    clone, _ = h.detail(amendment)['shifts']
    if resolved == 'filled':
        amendment = update_duty(h, amendment, clone, participants=[
            {'person_id': h.seed['people'][1], 'start': start, 'end': end}])
    else:
        action = 'cancel' if resolved == 'cancelled' else 'remove'
        amendment = h.command('coordinator', 'shift.action', {'workspace_id': amendment['id'],
            'shift_ids': [clone['id']], 'action': action, 'reason': 'Resolve the issued duty'},
            revision=amendment['revision'])['workspace']
        if resolved == 'replaced':
            amendment = h.shift(amendment, start, end, people=[h.seed['people'][1]], typ=typ)['workspace']
    h.publish(amendment)
    checked = []
    evaluate = published_cover_alerts.short_duties

    def observe(db, workspace, duties):
        result = evaluate(db, workspace, duties)
        checked.extend((shift.id, result) for shift in duties)
        return result

    monkeypatch.setattr(published_cover_alerts, 'short_duties', observe)
    monkeypatch.setattr(email_delivery, 'send', lambda *args: pytest.fail('Sent resolved email alert'))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: pytest.fail('Sent resolved push alert'))
    worker.dispatch_pending(engine)
    assert [item['id'] for item in cover_notes(h)] == [note['id']]
    email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
    push_delivery.dispatch_pending(engine, h.settings)
    with transaction(engine) as db:
        parent = db.scalar(select(m.Outbox).where(m.Outbox.event_key == check['event_key']))
        assert parent.state == 'superseded' and parent.payload['shift_id'] == duty
        push = db.scalar(select(m.PushDelivery).where(m.PushDelivery.source_outbox_id == note['outbox_id']))
        email = db.scalar(select(m.EmailDelivery).where(m.EmailDelivery.source_outbox_id == note['outbox_id']))
        assert db.get(m.Outbox, push.outbox_id).state == 'superseded'
        assert email.sent_at is None and db.get(m.Outbox, email.outbox_id).state == 'available_in_app'
    assert checked == ([(clone['id'], set())] * 3 if resolved == 'filled' else [])
    if resolved != 'filled':
        assert not cover_notes(h)[0]['link']
        h.get('coordinator', f'/api/notifications/{note["id"]}/destination', status=404)


@pytest.mark.parametrize('amendment', [False, True], ids=['initial', 'new-duty-in-amendment'])
def test_a_duty_published_after_a_lead_boundary_skips_that_check(h, monkeypatch, amendment):
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    typ = h.configure('assignment_types', {'name': 'Required cover', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    base = None
    if amendment:
        other = h.shift(h.workspace(), '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00')
        base = h.publish(other['workspace'])['publication_id']
    now = aware(start) - timedelta(hours=23)
    reopen(h, 'coordinator', 'approver')
    created = h.shift(h.workspace(base=base), start, end, typ=typ)
    h.publish(created['workspace'])
    record_absence(h, start, end)
    engine = h.app.state.engine
    worker.dispatch_pending(engine)
    assert not cover_notes(h)
    now = aware(start) - timedelta(hours=2)
    reopen(h, 'coordinator')
    worker.dispatch_pending(engine)
    [note] = cover_notes(h)
    assert note['link']['shift_id'] == created['shift_id']


def test_cover_channels_retry_a_failed_preflight_before_provider_io(ready, monkeypatch):
    h = ready
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    enable_channels(h)
    issued(h, start, end)
    record_absence(h, start, end)
    engine = h.app.state.engine
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator')
    worker.dispatch_pending(engine)
    [note] = cover_notes(h)
    sent = []
    monkeypatch.setattr(email_delivery, 'send', lambda *args: sent.append('email'))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (sent.append('push') or 201, None))

    def unavailable(db, event):
        db.execute(text('SELECT * FROM missing_cover_test_table'))

    with monkeypatch.context() as patch:
        patch.setattr(published_cover_alerts, 'still_short', unavailable)
        email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
        push_delivery.dispatch_pending(engine, h.settings)
    assert sent == []
    with transaction(engine) as db:
        children = list(db.scalars(select(m.Outbox).where(
            m.Outbox.id.in_(select(m.EmailDelivery.outbox_id).where(m.EmailDelivery.source_outbox_id == note['outbox_id']))
            | m.Outbox.id.in_(select(m.PushDelivery.outbox_id).where(m.PushDelivery.source_outbox_id == note['outbox_id'])))))
        assert {child.kind: (child.state, child.last_error, child.attempts) for child in children} == {
            'email': ('retry', 'EMAIL_DELIVERY_ERROR', 1),
            'push': ('retry', push_delivery.COVER_CHECK_UNAVAILABLE, 1),
        }
        assert all(aware(child.next_attempt_at) > now for child in children)
        now = max(aware(child.next_attempt_at) for child in children)
    email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
    push_delivery.dispatch_pending(engine, h.settings)
    assert sent == ['email', 'push']


@pytest.mark.parametrize('stage', ['fan-out', 'claim'])
def test_cover_alert_queued_while_push_is_off_never_pushes_later(ready, monkeypatch, stage):
    h = ready
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    enable_channels(h)
    issued(h, start, end)
    record_absence(h, start, end)
    engine = h.app.state.engine
    h.command('operator', 'pwa.system.update', {'enabled': False, 'reason': 'Stop push delivery'}, revision=2)
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator', 'operator')
    worker.dispatch_pending(engine)
    [note] = cover_notes(h)
    now += timedelta(seconds=1)
    h.command('operator', 'pwa.system.update', {'enabled': True, 'reason': 'Resume push delivery'}, revision=3)
    if stage == 'claim':
        # A fan-out that missed the snapshot must still be refused when the push is claimed.
        with monkeypatch.context() as patch, transaction(engine, write=True) as db:
            patch.setattr(pwa, 'push_enabled_at_enqueue', lambda *_: True)
            assert pwa.queue_for_event(db, db.get(m.Outbox, note['outbox_id']))
    sent = []
    monkeypatch.setattr(email_delivery, 'send', lambda *args: sent.append('email'))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (sent.append('push') or 201, None))
    email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
    push_delivery.dispatch_pending(engine, h.settings)
    assert sent == ['email']
    with transaction(engine) as db:
        source = db.get(m.Outbox, note['outbox_id'])
        assert source.payload['delivery_at_enqueue'] == {'smtp': True, 'microsoft': False, 'push': False}
        pushes = list(db.execute(select(m.Outbox.state, m.PushDelivery.failure_code).join(
            m.PushDelivery, m.PushDelivery.outbox_id == m.Outbox.id).where(
            m.PushDelivery.source_outbox_id == source.id)))
    assert pushes == ([] if stage == 'fan-out' else [('superseded', 'PUSH_DISABLED_AT_ENQUEUE')])


def test_advisory_shortfall_never_alerts_and_pending_channels_recheck_live_cover(ready, monkeypatch):
    h = ready
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    enable_channels(h)
    _, duty = issued(h, start, end)
    engine = h.app.state.engine
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator')
    worker.dispatch_pending(engine)
    assert not cover_notes(h)  # One person meets the minimum, while the target calls for two.

    now = aware(start) - timedelta(hours=2)
    reopen(h, 'coordinator')
    absence = record_absence(h, start, end)
    worker.dispatch_pending(engine)
    [note] = cover_notes(h)
    assert note['link']['shift_id'] == duty
    h.command('coordinator', 'availability.retract', {'reason': 'The duty now has its original cover'},
              absence['id'], absence['revision'])
    sent = []
    monkeypatch.setattr(email_delivery, 'send', lambda *args: sent.append('email'))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: (sent.append('push') or 201, None))
    email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
    push_delivery.dispatch_pending(engine, h.settings)
    assert sent == []
    with transaction(engine) as db:
        [push] = list(db.scalars(select(m.PushDelivery).where(m.PushDelivery.source_outbox_id == note['outbox_id'])))
        [email] = list(db.scalars(select(m.EmailDelivery).where(m.EmailDelivery.source_outbox_id == note['outbox_id'])))
        assert db.get(m.Outbox, push.outbox_id).state == 'superseded'
        assert email.sent_at is None and db.get(m.Outbox, email.outbox_id).state == 'available_in_app'


def test_scoped_minimum_cover_triggers_without_a_duty_type_minimum(h, monkeypatch):
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    me = h.get('admin', '/api/me')
    dept, org = me['department'], me['organisation']
    h.command('admin', 'department.settings', {'department_name': dept['name'], 'department_revision': dept['revision'],
        'organisation_name': org['name'], 'timezone': org['timezone'], 'week_start': org['week_start'],
        'cover_alert_lead_hours': [3], 'reason': 'Alert three hours before a duty'}, dept['id'], org['revision'])
    typ = h.configure('assignment_types', {'name': 'Scoped cover', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 0}]}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 1}, {'assignment_type_id': typ})
    created = h.shift(h.workspace(), start, end, typ=typ)
    h.publish(created['workspace'])
    record_absence(h, start, end)
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator')
    worker.dispatch_pending(h.app.state.engine)
    assert not cover_notes(h)
    now = aware(start) - timedelta(hours=3)
    reopen(h, 'coordinator')
    worker.dispatch_pending(h.app.state.engine)
    [note] = cover_notes(h)
    assert note['link']['shift_id'] == created['shift_id']


def test_cover_inboxes_and_destinations_follow_department_even_across_organisations(h, monkeypatch):
    start, end = '2026-10-06T06:00:00Z', '2026-10-06T10:00:00Z'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        effective = {'department_id': other['department_id'], 'starts_on': date(2020, 1, 1)}
        category = m.Category(name='Synthetic eligible rank', **effective)
        db.add(category)
        db.flush()
        db.add(m.Membership(person_id=other['people'][0], category_id=category.id, **effective))
        db.add(m.Eligibility(person_id=other['people'][0], service_id=other['service'], **effective))
        sibling = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic sibling department')
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id
    identity(h, 'sibling-coordinator', ['coordinator'], department=sibling_id)
    h.seed['identities'].update(other['identities'])
    _, own_duty = issued(h, start, end)
    record_absence(h, start, end)
    typ = h.configure('assignment_types', {'name': 'Other required cover', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 1}]}}, role='b_admin')['record']['id']
    draft = h.command('b_coordinator', 'workspace.create', {'name': 'Other issued duties',
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['workspace']
    created = h.command('b_coordinator', 'shift.create', {'workspace_id': draft['id'], 'assignment_type_id': typ,
        'location_id': other['location'], 'service_ids': [other['service']], 'start': start, 'end': end,
        'participants': [{'person_id': other['people'][0], 'start': start, 'end': end}]}, revision=draft['revision'])
    draft = h.lifecycle(created['workspace'], 'submit', 'b_coordinator')['workspace']
    draft = h.lifecycle(draft, 'approve', 'b_approver')['workspace']
    h.lifecycle(draft, 'publish', 'b_coordinator')
    record_absence(h, start, end, person_id=other['people'][0], role='b_coordinator')
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator', 'b_coordinator')
    worker.dispatch_pending(engine)
    [own] = cover_notes(h)
    [foreign] = cover_notes(h, 'b_coordinator')
    assert (own['link']['shift_id'], foreign['link']['shift_id']) == (own_duty, created['shift_id'])
    assert not cover_notes(h, 'sibling-coordinator')
    for role, note in [('coordinator', foreign), ('b_coordinator', own), ('sibling-coordinator', own)]:
        h.get(role, f'/api/notifications/{note["id"]}/destination', status=404)


def test_worker_restart_after_provider_acceptance_does_not_replay_either_channel(ready, monkeypatch):
    h = ready
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    enable_channels(h)
    issued(h, start, end)
    record_absence(h, start, end)
    engine = h.app.state.engine
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator')
    worker.dispatch_pending(engine)
    sent = []

    def accepted_email(*args):
        sent.append('email')
        raise SystemExit('Simulate exit before recording provider acceptance')

    def fail_push_result(*args):
        raise SystemExit('Simulate exit before recording provider acceptance')

    with monkeypatch.context() as patch:
        patch.setattr(email_delivery, 'send', accepted_email)
        patch.setattr(push_delivery, 'finish', fail_push_result)
        patch.setattr(pwa_transport, 'post', lambda *args: (sent.append('push') or 201, None))
        with pytest.raises(SystemExit):
            email_delivery.dispatch_one(engine, h.settings, h.seed['department_id'])
        with pytest.raises(SystemExit):
            push_delivery.dispatch_pending(engine, h.settings)

    monkeypatch.setattr(email_delivery, 'send', lambda *args: pytest.fail('Replayed email'))
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: pytest.fail('Replayed push'))
    now += timedelta(minutes=3)
    restarted = make_engine(h.settings.database_url, settings=h.settings)
    try:
        worker.dispatch_pending(restarted)
        assert not email_delivery.dispatch_one(restarted, h.settings, h.seed['department_id'])
        assert not push_delivery.dispatch_pending(restarted, h.settings)
    finally:
        restarted.dispose()
    assert sent == ['email', 'push']
    [note] = cover_notes(h)
    with transaction(engine) as db:
        push = db.scalar(select(m.PushDelivery).where(m.PushDelivery.source_outbox_id == note['outbox_id']))
        email = db.scalar(select(m.EmailDelivery).where(m.EmailDelivery.source_outbox_id == note['outbox_id']))
        children = [(row.id, row.revision) for row in (db.get(m.Outbox, push.outbox_id), db.get(m.Outbox, email.outbox_id))]
    reopen(h, 'operator')
    for child_id, revision in children:
        h.command('operator', 'outbox.retry', {'reason': 'Check duplicate-send protection'}, child_id, revision, status=409)
