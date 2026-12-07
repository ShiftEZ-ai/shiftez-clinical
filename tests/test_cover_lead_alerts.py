"""Published cover lead times through settings, issued rotas and the worker transports."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.services import pwa_transport
from apps.worker import cover_alerts, email_delivery, main as worker, push_delivery
from packages.contracts import schemas as s
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_organisation_isolation import second_organisation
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


@pytest.mark.parametrize('resolved', ['filled', 'cancelled', 'replaced'])
def test_pending_inbox_check_drops_when_issued_duty_changes(h, monkeypatch, resolved):
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    pub, duty = issued(h, start, end)
    record_absence(h, start, end)
    engine = h.app.state.engine
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator', 'approver')
    with transaction(engine, write=True) as db:
        [check] = cover_alerts.due_checks(db, now, 100)
        cover_alerts.enqueue(db, [check])
    amendment = h.workspace(base=pub)
    [clone] = h.detail(amendment)['shifts']
    if resolved == 'filled':
        amendment = update_duty(h, amendment, clone, participants=[
            {'person_id': h.seed['people'][1], 'start': start, 'end': end}])
    else:
        action = 'cancel' if resolved == 'cancelled' else 'remove'
        amendment = h.command('coordinator', 'shift.action', {'workspace_id': amendment['id'],
            'shift_ids': [clone['id']], 'action': action, 'reason': 'Resolve the issued duty'},
            revision=amendment['revision'])['workspace']
        if resolved == 'replaced':
            amendment = h.shift(amendment, start, end, people=[h.seed['people'][1]])['workspace']
    h.publish(amendment)
    worker.dispatch_pending(engine)
    assert not cover_notes(h)
    with transaction(engine) as db:
        parent = db.scalar(select(m.Outbox).where(m.Outbox.event_key == check['event_key']))
        assert parent.state == 'superseded' and parent.payload['shift_id'] == duty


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
