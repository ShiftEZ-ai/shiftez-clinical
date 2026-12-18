"""Reach-aware resubmission (issue 2470): checkpoint integrity, leave disclosure, notice provenance and delivery,
reader-first writes, reach precision, archive and erasure, verdict currency and the named explanation.

Synthetic records only. Each test switches the review explanation writers on for itself, except the reader-first
test, which proves the production default writes nothing new."""
import json
from datetime import timedelta, timezone

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import review_inputs
from apps.api.services.read_projection_warming import warm_all
from apps.api.services.review_inputs import UNKNOWN_REASON
from apps.worker.main import dispatch_pending
from packages.contracts import schemas
from .clock_support import freeze_clock
from .test_outdated_review import (MEETING_REASON, REVIEW_DAY, approve_request, approve_rota, assert_review,
                                   decide_request, record_availability, resubmit_notices, staffing_rota)

pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)],
                                     indirect=True)


def explain(monkeypatch, *, writes=True, clock=None):
    monkeypatch.setattr(schemas, 'REVIEW_EXPLANATION_WRITES', writes, raising=False)
    freeze_clock(monkeypatch, REVIEW_DAY if clock is None else (lambda: clock[0]))


def edit_checkpoint(h, w, change):
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        saved = json.loads(json.dumps(workspace.review_input_checkpoint))
        change(saved, workspace)
        workspace.review_input_checkpoint = saved


def move(h, absence, day, hours=('09', '10')):
    return h.command('coordinator', 'availability.update', {
        'start': f'2026-10-{day:02d}T{hours[0]}:00:00+03:00', 'end': f'2026-10-{day:02d}T{hours[1]}:00:00+03:00',
        'reason': 'Move the synthetic absence'}, absence['id'], absence['revision'])['record']


def snapshot(h, w):
    from apps.api.snapshots import domain_snapshot
    with transaction(h.app.state.engine) as db:
        return domain_snapshot(db, db.get(m.Workspace, w['id']))


def stale_events(h):
    with transaction(h.app.state.engine) as db:
        return list(db.scalars(select(m.Outbox).where(m.Outbox.kind == 'review_stale').order_by(m.Outbox.created_at)))


# Finding 1: a checkpoint must reproduce the submission and hold evidence for every changed key on both sides.

def test_moved_absence_without_its_prior_source_is_unknown(h, monkeypatch):
    explain(monkeypatch)
    draft = staffing_rota(h)
    absence = record_availability(h, 4, person=h.seed['people'][1])
    w = approve_rota(h, draft)

    def drop(saved, _):
        for kind in ('availability', 'rotation_leave_availability'):
            saved['sources'].pop(f"{kind}:{absence['id']}", None)
    edit_checkpoint(h, w, drop)
    move(h, absence, 9)
    assert_review(h, w, UNKNOWN_REASON)


@pytest.mark.parametrize('defect', ['person', 'interval', 'omitted input', 'missing fingerprint'])
def test_checkpoint_that_does_not_reproduce_the_submission_is_unknown(h, monkeypatch, defect):
    explain(monkeypatch)
    absence = record_availability(h, 9, person=h.seed['people'][1])
    w = approve_rota(h, h.shift(h.workspace('Tampered checkpoint'))['workspace'])
    key = 'availability:' + absence['id']

    def tamper(saved, workspace):
        facts = saved['sources'][key]['facts']
        if defect == 'person':
            facts['person_id'] = h.seed['people'][0]
        elif defect == 'interval':
            facts['start'], facts['end'] = '2026-10-10T06:00:00+00:00', '2026-10-10T07:00:00+00:00'
        elif defect == 'omitted input':
            saved['inputs'].pop(key)
        else:
            workspace.submitted_fingerprint = None
    edit_checkpoint(h, w, tamper)
    move(h, absence, 10)
    assert_review(h, w, UNKNOWN_REASON)


def test_live_availability_outside_the_row_inputs_stays_in_the_review_aggregate(h):
    from packages.domain.input_manifest import manifest
    data = snapshot(h, h.shift(h.workspace('Live aggregate'))['workspace'])
    outside = {'id': 'synthetic-outside-row', 'person_id': 'synthetic-outside-person', 'kind': 'actual_absence',
               'start': '2026-10-05T07:00:00+00:00', 'end': '2026-10-05T08:00:00+00:00',
               'counts_as_unavailable': True, 'retracted': False}

    def explained(row):
        live = {'policies': [], **(data.get('_live_safety_staleness') or {}), 'availability': [row]}
        return manifest({**data, '_live_safety_staleness': live}, include_review=True)['review_inputs'][
            'live_safety:live_safety']
    assert explained(outside) != explained({**outside, 'end': '2026-10-05T09:00:00+00:00'})


# Finding 2: reasons follow the department's leave disclosure.

def test_reason_hides_the_leave_type_and_date_when_disclosure_is_off(h, monkeypatch):
    explain(monkeypatch)
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': h.seed['people'][0]})
    w = approve_rota(h, h.shift(h.workspace('Private quota reach'))['workspace'])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).leave_reason_display = 'none'
    record_availability(h, 5, kind='recorded_leave', hours=('12', '14'))
    assert_review(h, w, 'An availability change affects a quota window.')


# Finding 3: a test-originated change never notifies real coordinators under the test-people guard.

def test_test_actor_change_does_not_notify_a_real_coordinator(h, monkeypatch):
    from .test_publish_test_people_guard import enabled, rename
    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('Test actor reach'))['workspace'])
    enabled(h, True)
    rename(h, h.seed['identities']['approver'], 'Synthetic approver (test)')
    approve_request(h, 4)
    assert_review(h, w, MEETING_REASON)
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    assert resubmit_notices(h) == []


# Finding 4: reader first. The production default writes no checkpoint, notice or pending notification setting.

def test_reader_first_default_writes_only_the_previous_formats(h, monkeypatch):
    explain(monkeypatch, writes=False)
    w = approve_rota(h, h.shift(h.workspace('Reader first'))['workspace'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, w['id']).review_input_checkpoint is None
    approve_request(h, 9)
    assert_review(h, w, UNKNOWN_REASON)
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    assert stale_events(h) == []
    preferences = h.get('coordinator', '/api/me/notification-preferences')
    assert all(event['id'] != 'review_stale' for event in preferences['events'])
    department = h.seed['department_id']
    saved = h.command('coordinator', 'notification.preferences.update', {
        'department_id': department, 'event_overrides': {'review_stale': {'push': 'off'}, 'review': {'push': 'off'}},
        'reason': 'Synthetic preference save'}, revision=preferences['revision'])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.NotificationPreferenceVersion, saved['version_id'])
        assert 'review_stale' not in row.definition['event_overrides'] and 'review' in row.definition['event_overrides']
        # A version a writer release stored is read, and a later save keeps it exactly as it was.
        stored = m.NotificationPreferenceVersion(
            department_id=row.department_id, identity_id=row.identity_id, actor_id=row.actor_id,
            reason='Synthetic writer-release preference', previous_id=row.id, revision=row.revision + 1,
            definition={**row.definition, 'event_overrides': {**row.definition['event_overrides'],
                                                               'review_stale': {'push': 'off', 'email': 'inherit'}}})
        db.add(stored)
    assert h.get('coordinator', '/api/me/notification-preferences')['revision'] == saved['revision'] + 1
    again = h.command('coordinator', 'notification.preferences.update', {
        'department_id': department, 'event_overrides': {'review': {'push': 'on'}, 'review_stale': {'push': 'on'}},
        'reason': 'Synthetic preference save'}, revision=saved['revision'] + 1)
    with transaction(h.app.state.engine) as db:
        kept = db.get(m.NotificationPreferenceVersion, again['version_id']).definition['event_overrides']
        assert kept['review_stale'] == {'push': 'off', 'email': 'inherit'} and kept['review']['push'] == 'on'
    current = h.get('admin', '/api/admin/notifications/policy')
    policy = h.command('admin', 'notification.policy.update', {
        'department_id': department, 'push_enabled': True,
        'event_defaults': {'review_stale': {'push': 'on'}, 'review': {'push': 'on'}},
        'reason': 'Synthetic policy save'}, revision=current['revision'])
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.NotificationPolicyVersion, policy['version_id']).definition['event_defaults']
        assert 'review_stale' not in stored and stored['review']['push'] == 'on'


# Finding 5: reach reuses requirement windows, rule applicability and the counted quota days, and checks every kind.

def test_absence_outside_a_requirement_window_keeps_approval(h, monkeypatch):
    explain(monkeypatch)
    typ = h.configure('assignment_types', {'name': 'First hour requirement', 'starts_on': '2020-01-01',
                                           'definition': {'requirements': [
                                               {'minimum': 1, 'maximum': 2, 'from_minute': 0, 'to_minute': 60}]}})
    w = approve_rota(h, h.shift(h.workspace('Requirement window'), typ=typ['record']['id'])['workspace'])
    # The duty runs 08:00 to 12:00 (+02:00); its requirement covers 08:00 to 09:00 only.
    record_availability(h, 4, person=h.seed['people'][1], hours=('11', '12'))
    assert h.detail(w)['current_fingerprint'] != w['submitted_fingerprint']
    assert_review(h, w, None)


def test_leave_on_an_uncounted_quota_weekday_keeps_approval(h, monkeypatch):
    explain(monkeypatch)
    h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'proration_weekdays': [0, 1, 2, 3, 4]},
             {'person_id': h.seed['people'][0]})
    w = approve_rota(h, h.shift(h.workspace('Weekday quota reach'))['workspace'])
    record_availability(h, 10, kind='recorded_leave', hours=('12', '14'))  # a Saturday
    assert h.detail(w)['current_fingerprint'] != w['submitted_fingerprint']
    assert_review(h, w, None)


def test_every_changed_row_is_checked_before_a_reach_is_named(h):
    from packages.domain.validation_scope import availability_reach
    data = snapshot(h, h.shift(h.workspace('Kinds first'))['workspace'])
    duty = data['shifts'][0]
    person = duty['participants'][0]['person_id']

    def source(ident, kind):
        return {'kind': 'availability', 'id': ident, 'facts': {
            'id': ident, 'person_id': person, 'kind': kind, 'start': duty['start'], 'end': duty['end'],
            'counts_as_unavailable': True, 'retracted': False}}
    with pytest.raises(ValueError):
        availability_reach(data, [source('reaching', 'actual_absence'), source('external', 'external_commitment')])


# Finding 6: archive and restore keep the checkpoint; erasure clears one it cannot read.

def test_archived_and_restored_review_keeps_its_checkpoint(h, monkeypatch):
    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('Archive and restore'))['workspace'])
    archived = h.lifecycle(w, 'archive')['workspace']
    restored = h.lifecycle(archived, 'restore')['workspace']
    assert restored['status'] == 'approved'
    record_availability(h, 9, person=h.seed['people'][1])
    assert h.detail(restored)['current_fingerprint'] != restored['submitted_fingerprint']
    assert_review(h, restored, None)


def test_erasure_clears_a_checkpoint_it_cannot_read(h, monkeypatch):
    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('Malformed checkpoint'))['workspace'])
    edit_checkpoint(h, w, lambda saved, _: saved.update(sources=['not a source map']))
    leaver = h.seed['people'][1]
    person = next(row for row in h.get('admin', '/api/catalogues')['people'] if row['id'] == leaver)
    person = h.configure('people', {'display_name': person['display_name'], 'active': False},
                         person['id'], person['revision'])['record']
    h.command('admin', 'person.anonymise', {'reason': 'Remove synthetic former staff details'},
              person['id'], person['revision'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, w['id']).review_input_checkpoint is None


# Finding 7: a stored verdict is bound to the checkpoint, and lists never rebuild one rota at a time.

def test_stored_verdict_follows_its_checkpoint(h, monkeypatch):
    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('Verdict binding'))['workspace'])
    record_availability(h, 9, person=h.seed['people'][1])
    assert_review(h, w, None)
    edit_checkpoint(h, w, lambda saved, _: saved.update(version=0))
    assert_review(h, w, UNKNOWN_REASON)


def test_list_reads_do_not_compare_each_review(h, monkeypatch):
    explain(monkeypatch)
    for name in ('First listed review', 'Second listed review'):
        approve_rota(h, h.shift(h.workspace(name))['workspace'])
    record_availability(h, 9, person=h.seed['people'][1])
    compared = []
    original = review_inputs._compare
    monkeypatch.setattr(review_inputs, '_compare', lambda *args: compared.append(args[1].id) or original(*args))
    h.get('coordinator', '/api/workspaces')
    assert compared == []


# Finding 8: enqueue records the delivery switches, requeue restarts the send window, every channel rechecks the
# submission, and a new stale episode is told again.

def test_notice_records_its_delivery_switches_when_queued(h, monkeypatch):
    explain(monkeypatch)
    approve_rota(h, h.shift(h.workspace('Delivery switches'))['workspace'])
    approve_request(h, 4)
    warm_all(h.app.state.engine)
    [event] = stale_events(h)
    assert set(event.payload['delivery_at_enqueue']) == {'smtp', 'microsoft', 'push'}


def test_requeued_notice_restarts_its_send_window(h, monkeypatch):
    clock = [REVIEW_DAY]
    explain(monkeypatch, clock=clock)
    approve_rota(h, h.shift(h.workspace('Requeue window'))['workspace'])
    request = approve_request(h, 4)
    warm_all(h.app.state.engine)
    undone = h.command('approver', 'request.undo', {'reason': 'Undo the test decision'}, request['id'],
                       request['revision'])['record']
    dispatch_pending(h.app.state.engine)
    clock[0] = REVIEW_DAY + timedelta(hours=3)
    decide_request(h, undone)
    warm_all(h.app.state.engine)
    [event] = stale_events(h)
    assert event.state == 'queued'
    assert event.created_at.replace(tzinfo=timezone.utc) == clock[0].astimezone(timezone.utc)


def test_external_channels_recheck_the_submission(h, monkeypatch):
    from apps.api.services import pwa
    explain(monkeypatch)
    w = approve_rota(h, h.shift(h.workspace('Channel recheck'))['workspace'])
    approve_request(h, 4)
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    [note] = resubmit_notices(h)
    with transaction(h.app.state.engine) as db:
        assert pwa.notification_reaches(db, db.get(m.Notification, note['id'])) is True
    h.lifecycle(w, 'reopen')
    with transaction(h.app.state.engine) as db:
        assert pwa.notification_reaches(db, db.get(m.Notification, note['id'])) is False


def test_a_second_stale_episode_after_a_delivered_notice_is_told_again(h, monkeypatch):
    explain(monkeypatch)
    approve_rota(h, h.shift(h.workspace('Second episode'))['workspace'])
    request = approve_request(h, 4)
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    assert len(resubmit_notices(h)) == 1
    undone = h.command('approver', 'request.undo', {'reason': 'Undo the test decision'}, request['id'],
                       request['revision'])['record']
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    assert len(resubmit_notices(h)) == 1
    decide_request(h, undone)
    warm_all(h.app.state.engine)
    dispatch_pending(h.app.state.engine)
    assert [note['message'] for note in resubmit_notices(h)] == [MEETING_REASON, MEETING_REASON]


# Finding 9: the explanation distinguishes a moved absence from one that still has an impact.

def test_moved_absence_names_the_impact_it_no_longer_has(h, monkeypatch):
    explain(monkeypatch)
    draft = staffing_rota(h)
    absence = record_availability(h, 4, person=h.seed['people'][1])
    w = approve_rota(h, draft)
    move(h, absence, 9)
    assert_review(h, w, 'Absence was moved and no longer affects a staffing rule on 4 October.')


# Finding 10 is covered in tests/test_review_verdict.py (review_inputs.py is a critical path).
