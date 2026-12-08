"""Current operational absences are separate from immutable issued publication facts."""
import json
from contextlib import contextmanager
from datetime import timedelta

import pytest
from pydantic import TypeAdapter
from sqlalchemy import delete, event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import CalendarResponse, ParticipantInput, ROLE_NAMES, ScheduleWindow
from packages.domain.time import pin_clock, now, aware
from packages.domain.validation import finding_observations
from .governance_support import identity
from .test_general_requests import approve_meeting, meeting_request
from .test_rotation_leave_policy import record_away, resident


def issue(h, days=(4, 5, 6)):
    w = h.workspace('Issued duties')
    ids = []
    for day in days:
        result = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00')
        w = result['workspace']
        ids.append(result['shift_id'])
    pub = h.publish(w)['publication_id']
    return w, pub, ids


def absence(h, kind, start='2026-10-06T09:00:00+02:00', end='2026-10-06T10:00:00+02:00'):
    pid = h.seed['people'][0]
    if kind == 'pattern':
        row = h.command('staff', 'availability_pattern.propose', {'person_id': pid, 'weekdays': [1],
            'start_time': '09:00', 'end_time': '10:00', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
            'note': 'Private pattern explanation'})['pattern']
        h.command('coordinator', 'availability_pattern.decide', {'decision': 'approve', 'reason': 'Reviewed weekly absence'},
                  row['id'], row['revision'])
    elif kind == 'leave':
        row = h.command('staff', 'request.create', {'person_id': pid, 'start': start, 'end': end,
            'private_reason': 'Private leave explanation'})['record']
        h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Reviewed absence'}, row['id'], row['revision'])
    else:
        h.command('coordinator', 'availability.record', {'person_id': pid, 'kind': 'actual_absence',
            'start': start, 'end': end, 'private_reason': 'Private recorded explanation'})


def report_duty(h, pub, assignment_id, status=200):
    return h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': assignment_id, 'reason': 'Unable to attend this assignment'}, status=status)


def replace_reported_duty(h, pub, shift, *later):
    workspace = h.command('coordinator', 'workspace.create', {'name': 'Replacement rota',
        'starts_on': shift['start'][:10], 'ends_on': '2026-10-11', 'replaces_publication_id': pub})['workspace']
    new = h.shift(workspace, shift['start'], shift['end'], location=1, service=1)
    workspace = new['workspace']
    for duty in later:
        workspace = h.shift(workspace, duty['start'], duty['end'], location=1, service=1)['workspace']
    return h.publish(workspace)['publication_id'], new['shift_id']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_absence_report_follows_only_the_issued_assignment_and_its_amendments(h):
    from .test_published_changes import change
    from .test_be16_published import notify
    _, pub, (reported_id, other_id) = issue(h, (6, 7))
    original = {s['id']: s for s in h.get('coordinator', '/api/publications/'+pub)['snapshot']['shifts']}
    original_assignment = original[reported_id]['participants'][0]['id']
    window = '/api/schedule/sessions?start=2026-10-06&end=2026-10-07'
    reader = h.client('staff')
    before = reader.get(window)
    expanded = window + '&include_colleagues=true'
    before_expanded = reader.get(expanded)
    report = report_duty(h, pub, original_assignment)['record']
    after = reader.get(window, headers={'If-None-Match': before.headers['ETag']})
    assert after.status_code == 200
    own_reports = after.json()['shifts'][0]['absence_reports']
    assert own_reports[0]['assignment_id'] == original_assignment
    after_expanded = reader.get(expanded, headers={'If-None-Match': before_expanded.headers['ETag']})
    assert after_expanded.status_code == 200
    assert after_expanded.json()['shifts'][0]['absence_reports'] == own_reports
    identity(h, 'colleague_schedule_reader', ['staff'], h.seed['people'][1])
    colleague_duty, = h.get('colleague_schedule_reader', expanded)['shifts']
    assert colleague_duty['id'] == reported_id
    assert colleague_duty['absence_reports'] == []
    edited = change(h, pub, original[other_id])
    submitted = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review other duty'},
                          target=pub, revision=edited['workspace']['revision'])
    approved = h.lifecycle(submitted['workspace'], 'approve', 'approver')['workspace']
    amended = h.lifecycle(approved, 'publish')['publication_id']
    clone = next(s for s in h.get('staff', '/api/publications/'+amended)['snapshot']['shifts']
                 if s['start'] == original[reported_id]['start'])
    clone_assignment = clone['participants'][0]['id']
    assert clone_assignment != original_assignment and clone['id'] != reported_id
    assert [(r['request_id'], r['assignment_id']) for r in clone['absence_reports']] == [(report['id'], clone_assignment)]
    assert report_duty(h, amended, clone_assignment, 409)['error']['code'] == 'REQUEST_DUPLICATE'

    def replace_action(request_id, publication_id, duty_id, assignment_id):
        item, = [i for i in h.get('coordinator', '/api/home')['attention'] if i['key'] == 'absence_reported']
        entry, = item['sample']
        assert item['count'] == 1 and entry['request_id'] == request_id
        assert entry['replace_action'] == {'key': 'amend_publication', 'publication_id': publication_id,
                                           'shift_id': duty_id, 'assignment_id': assignment_id}

    for role in ('staff', 'coordinator'):
        projected, = h.get(role, window)['shifts']
        assert projected['id'] == clone['id'] and projected['absence_reports'] == clone['absence_reports']
    replace_action(report['id'], amended, clone['id'], clone_assignment)

    calendar = '/api/calendar?start=2026-10-06&end=2026-10-07'
    def calendar_duty(role):
        response = h.client(role).get(calendar)
        assert response.status_code == 200, response.text
        TypeAdapter(CalendarResponse).validate_json(response.content, strict=True, extra='forbid')
        duty, = [e for e in response.json()['events'] if e['kind'] == 'duty']
        return duty

    assert calendar_duty('staff')['own_report_status'] == 'submitted'
    assert 'own_report_status' not in calendar_duty('coordinator')
    decided = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Confirm the reported duty'},
                        report['id'], report['revision'])
    decision = decided['record']
    notice = notify(h, 'request-decision:'+report['id'], 'coordinator')
    assert notice['link']['publication_id'] == pub and notice['link']['request_id'] == report['id']
    replacement = f'/api/requests/{report["id"]}/absence-replacement'
    assert decided['replace_action'] == notice['replace_action']
    assert h.get('coordinator', replacement) == {'replace_action': notice['replace_action']}
    h.get('staff', replacement, status=403)
    h.get('approver', replacement, status=403)
    action = dict(notice['replace_action'])
    assert aware(action.pop('start')) == aware(clone['participants'][0]['start'])
    assert action == {'key': 'amend_publication', 'publication_id': amended, 'shift_id': clone['id'],
                      'assignment_id': clone_assignment}
    assert calendar_duty('staff')['own_report_status'] == 'approved'
    def reread_notice():
        return next(n for n in h.get('coordinator', '/api/notifications')['notifications'] if n['id'] == notice['id'])
    report = h.command('approver', 'request.undo', {'reason': 'Reconsider the approval'},
                       report['id'], decision['revision'])['record']
    assert not reread_notice()['replace_action']

    successor, sid = replace_reported_duty(h, amended, clone)
    assert 'own_report_status' not in calendar_duty('staff')

    def check_replacement(role, expected_reports, blocked):
        detail = h.get(role, '/api/publications/'+successor)['snapshot']['shifts']
        for rows in (detail, h.get(role, window)['shifts']):
            duty, = rows
            assert duty['id'] == sid and duty['participants'][0]['person_id'] == h.seed['people'][0]
            assert [(r['request_id'], r['assignment_id']) for r in duty['absence_reports']] == [
                (rid, duty['participants'][0]['id']) for rid in expected_reports]
            assert not duty.get('own_approved_leave_ids')
            assert any(c['code'] == 'UNAVAILABLE' for c in duty.get('double_booking_conflicts', [])) is blocked
        return duty['participants'][0]['id']

    assignment = check_replacement('staff', [], False)
    assert check_replacement('coordinator', [], False) == assignment
    assert 'absence_reported' not in {i['key'] for i in h.get('coordinator', '/api/home')['attention']}
    own = report_duty(h, successor, assignment)['record']
    for role in ('staff', 'coordinator'):
        check_replacement(role, [own['id']], False)
    replace_action(own['id'], successor, sid, assignment)
    assert report_duty(h, successor, assignment, 409)['error']['code'] == 'REQUEST_DUPLICATE'
    h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': 'Able to attend'},
              own['id'], own['revision'])
    decided = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Confirm the original absence'},
                        report['id'], report['revision'])
    assert 'replace_action' not in decided
    approved = decided['record']
    for role in ('staff', 'coordinator'):
        check_replacement(role, [], True)
    assert 'absence_reported' not in {i['key'] for i in h.get('coordinator', '/api/home')['attention']}
    assert attention(h)
    stale = reread_notice()
    assert stale['link'] == notice['link'] and not stale['replace_action']
    assert h.get('coordinator', replacement) == {'replace_action': None}
    assert 'own_report_status' not in calendar_duty('staff')
    with transaction(h.app.state.engine) as db:
        action = db.get(m.RequestRecord, report['id']).details['replace_action']
        assert (action['publication_id'], action['shift_id'], action['assignment_id']) == (pub, reported_id, original_assignment)
        assert db.get(m.Outbox, notice['outbox_id']).payload['replace_action'] == action
    h.command('approver', 'request.undo', {'reason': 'Withdraw the approval'}, report['id'], approved['revision'])
    for role in ('staff', 'coordinator'):
        check_replacement(role, [], False)
    assert not attention(h)
    assert 'absence_reported' not in {i['key'] for i in h.get('coordinator', '/api/home')['attention']}
    original_shift = next(s for s in h.get('staff', '/api/publications/'+pub)['snapshot']['shifts'] if s['id'] == reported_id)
    assert [(r['request_id'], r['assignment_id'], r['status']) for r in original_shift['absence_reports']] == [
        (report['id'], original_assignment, 'submitted')]


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('change', ['service', 'ambiguous lineage', 'reordered snapshot'])
def test_report_needs_an_unchanged_unambiguous_amendment(h, change):
    _, pub, _ = issue(h, (6,))
    issued, = h.get('staff', '/api/publications/'+pub)['snapshot']['shifts']
    report_duty(h, pub, issued['participants'][0]['id'])
    draft = h.workspace('Amend duty service', base=pub)
    clone, = h.detail(draft)['shifts']
    if change == 'service':
        draft = update_duty(h, draft, clone, service_ids=[h.seed['services'][1]])
    elif change == 'ambiguous lineage':
        extra = h.shift(draft, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')
        draft = extra['workspace']
        # Simulate ambiguous historical lineage while both assignments and their dates are valid.
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Shift, extra['shift_id']).lineage_id = issued['id']
    else:
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Shift, clone['id'])
            row.type_snapshot = dict(reversed(row.type_snapshot.items()))
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(row, 'type_snapshot')
    amended = h.publish(draft)['publication_id']
    duties = h.get('staff', '/api/publications/'+amended)['snapshot']['shifts']
    changed = next(s for s in duties if s['id'] == clone['id'])
    if change == 'reordered snapshot':
        assert [r['assignment_id'] for r in changed['absence_reports']] == [changed['participants'][0]['id']]
        assert report_duty(h, amended, changed['participants'][0]['id'], 409)['error']['code'] == 'REQUEST_DUPLICATE'
        return
    assert all(not s['absence_reports'] for s in duties)
    assert 'absence_reported' not in {i['key'] for i in h.get('coordinator', '/api/home')['attention']}
    report_duty(h, amended, changed['participants'][0]['id'])


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_legacy_shorter_reservation_uses_own_bounds_on_published_reads(h, monkeypatch):
    from apps.api.services import schedule_view

    person, peer = h.seed['people'][:2]
    identity(h, 'staff_peer', ['staff'], peer)
    workspace = h.workspace('Issued reservations')
    duties = []
    for day in (5, 6):
        created = h.shift(workspace, f'2026-10-{day:02d}T09:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00',
                          people=[person, peer])
        workspace = created['workspace']
        duties.append(created['shift_id'])
    pub = h.publish(workspace)['publication_id']
    staff = '/api/schedule/sessions?start=2026-10-05&end=2026-10-07'
    publication = '/api/publications/'+pub
    # Supply the legacy reservation to the real overlap reader without changing the issued rows or snapshot.
    overlap_flags = schedule_view.session_overlap_flags

    def legacy_reservation(db, actor, shifts, zone, **kwargs):
        def shorten(row):
            if row['id'] not in duties:
                return row
            participants = []
            for assignment in row['participants']:
                if assignment['person_id'] == person:
                    assert aware(assignment['start']) == aware(row['start'])
                    assert aware(assignment['end']) == aware(row['end'])
                    start = (aware(row['start']) + timedelta(hours=1)).isoformat()
                    assignment = {**assignment, 'start': start, 'segments': []}
                participants.append(assignment)
            return {**row, 'participants': participants}

        return overlap_flags(db, actor, [shorten(row) for row in shifts], zone, **kwargs)

    monkeypatch.setattr(schedule_view, 'session_overlap_flags', legacy_reservation)

    # Both overlap the enclosing session. Only the second overlaps this person's actual reservation.
    absence(h, 'leave', '2026-10-05T09:00:00+02:00', '2026-10-05T10:00:00+02:00')
    absence(h, 'leave', '2026-10-06T09:00:00+02:00', '2026-10-06T10:30:00+02:00')
    for role, expected in (('staff', [duties[1]]), ('staff_peer', []), ('coordinator', [duties[1]])):
        window = h.client(role).get(staff)
        assert window.status_code == 200, window.text
        TypeAdapter(ScheduleWindow).validate_json(window.content, strict=True, extra='forbid')
        projections = window.json()['shifts'], h.get(role, publication)['snapshot']['shifts']
        for shifts in projections:
            assert [s['id'] for s in shifts] == duties
            assert all(any(p['person_id'] == (peer if role == 'staff_peer' else person) for p in s['participants'])
                       for s in shifts)
            assertions = [(s['id'], c['person_id']) for s in shifts for c in s.get('double_booking_conflicts', [])
                          if c['code'] == 'UNAVAILABLE']
            assert assertions == [(sid, person) for sid in expected]
            assert [s['id'] for s in shifts if s.get('own_approved_leave_ids')] == (
                expected if role == 'staff' else [])


def approved_leave_and_reclassified_meeting(h):
    _, pub, duties = issue(h, days=(4, 5, 6))
    meeting = approve_meeting(h, meeting_request(h))
    window = '/api/availability?start=2026-10-04&end=2026-10-07'
    protected, = h.get('staff', window)['availability']
    away = h.command('coordinator', 'availability.update', {'kind': 'recorded_leave', 'reason': 'Reclassify the entry'},
                     protected['id'], protected['revision'])['record']
    assert away['id'] == protected['id'] and away['request_id'] == meeting['id'] and meeting['kind'] == 'meeting'
    absence(h, 'leave', '2026-10-05T09:00:00+02:00', '2026-10-05T10:00:00+02:00')
    _, rotation, _ = resident(h, 'needs_approval', create=False)
    h.configure('rotations', {**rotation, 'starts_on': '2026-10-06', 'ends_on': '2026-10-07'})
    routed = record_away(h, start='2026-10-06T09:00:00+02:00', end='2026-10-06T10:00:00+02:00')
    assert routed['approval_required']
    request = routed['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Reviewed rotation leave'},
              request['id'], request['revision'])
    approved = sorted((r for r in h.get('staff', window)['availability'] if r['id'] != away['id']),
                      key=lambda r: r['start'])
    assert [r['kind'] for r in approved] == ['approved_leave', 'recorded_leave']
    return pub, duties, away, approved


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_published_approval_follows_the_viewers_current_leave_decision(request, database):
    h = request.getfixturevalue(database)
    pub, (meeting, edited, unchanged), away, (leave, positive) = approved_leave_and_reclassified_meeting(h)
    for role, grants, person in (('own-lead', ['programme_lead', 'staff'], 0),
                                 ('peer-lead', ['programme_lead', 'staff'], 1),
                                 ('lead-only', ['programme_lead'], 0),
                                 ('linked-coordinator', ['coordinator', 'staff'], 0)):
        identity(h, role, grants, h.seed['people'][person])

    def projected(role):
        shifts = h.get(role, '/api/schedule/sessions?start=2026-10-04&end=2026-10-07')['shifts']
        return {s['id']: s.get('own_approved_leave_ids', []) for s in shifts}

    initial = {meeting: [], edited: [leave['id']], unchanged: [positive['id']]}
    assert projected('staff') == projected('own-lead') == initial
    for role in ('peer-lead', 'lead-only', 'linked-coordinator'):
        assert projected(role) == dict.fromkeys(initial, [])
    issued = h.get('coordinator', f'/api/publications/{pub}')['original_validation']
    changes = [{'end': '2026-10-05T11:00:00+02:00'},
               {'end': leave['end'], 'leave_type_id': h.configure('leave_types', {
                   'name': 'Synthetic second leave type', 'short_code': 'SCND'})['record']['id']},
               {'kind': 'external_commitment'}]
    revision = leave['revision']
    for change in changes:
        row = h.command('coordinator', 'availability.update', {**change, 'reason': 'Update the blocking record'},
                        leave['id'], revision)['record']
        assert row['id'] == leave['id'] and row['request_id'] == leave['request_id'] and row['counts_as_unavailable']
        revision = row['revision']
        assert projected('staff') == {meeting: [], edited: [], unchanged: [positive['id']]}
    snapshot = h.get('staff', f'/api/publications/{pub}')['snapshot']
    for sid, blocking in ((meeting, away), (edited, leave), (unchanged, positive)):
        duty = next(s for s in snapshot['shifts'] if s['id'] == sid)
        assert [c['availability_id'] for c in duty['double_booking_conflicts'] if c['code'] == 'UNAVAILABLE'] == [blocking['id']]
        assert duty.get('own_approved_leave_ids', []) == ([positive['id']] if sid == unchanged else [])
    assert h.get('coordinator', f'/api/publications/{pub}')['original_validation'] == issued


def frozen(h, pub):
    with transaction(h.app.state.engine) as db:
        p = db.get(m.Publication, pub)
        shifts = list(db.scalars(select(m.Shift).where(m.Shift.workspace_id == p.workspace_id)))
        from apps.api.snapshots import shift_records
        from apps.api.serialization import record
        evidence = [record(row) for model in (m.Approval, m.ReviewDecision)
                    for row in db.scalars(select(model).where(model.workspace_id == p.workspace_id).order_by(model.id))]
        return json.dumps([p.snapshot, p.validation, p.fingerprint, shift_records(db, shifts),
                           record(db.get(m.Workspace, p.workspace_id)), evidence], sort_keys=True)


def attention(h, role='coordinator'):
    return [i for i in h.get(role, '/api/home')['attention'] if i['key'] == 'published_absence_conflicts']


def warning_action(h, pub, shift_id):
    """Every public consumer must carry the same canonical destination for the issued fact."""
    home = next(row['action'] for item in attention(h) for row in item['sample'] if row['shift_id'] == shift_id)
    for path in ('/api/publications/' + pub,
                 '/api/schedule/sessions?start=2026-10-04&end=2026-10-11',
                 '/api/schedule/days?start=2026-10-04&end=2026-10-11'):
        body = h.get('coordinator', path)
        summary = (body['operational'] if 'operational' in body else
                   next(row['operational'] for row in body['sources'] if row['id'] == pub))
        assert next(row['action'] for row in summary['warnings'] if row['shift_id'] == shift_id) == home
    return home


def update_duty(h, workspace, row, **changes):
    payload = {key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
    payload.update(workspace_id=workspace['id'], shift_id=row['id'],
        participants=[{key: value for key, value in p.items() if key in ParticipantInput.model_fields}
                      for p in row['participants']], override_reason='Synthetic demand edit during known absence')
    return h.command('coordinator', 'shift.update', {**payload, **changes}, revision=workspace['revision'])['workspace']


def two_person_duty_amendment(h, *, end='2026-10-04T12:00:00+02:00'):
    typ = h.configure('assignment_types', {'name': 'Two cover places', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']
    draft = h.shift(h.workspace(), end=end, typ=typ, people=h.seed['people'][:2])['workspace']
    pub = h.publish(draft)['publication_id']
    amendment = h.workspace('Leave cover amendment', base=pub)
    return pub, h.lifecycle(amendment, 'validate')['workspace']


@pytest.mark.parametrize('submitted', [False, True], ids=['draft', 'review'])
def test_new_leave_checks_unchanged_amendment_duty_and_clears_after_cover(h, submitted, monkeypatch):
    from apps.api import snapshots
    from apps.api.services import planning

    pub, amendment = two_person_duty_amendment(h)
    if submitted:
        amendment = h.lifecycle(amendment, 'submit')['workspace']
    person, colleague, replacement = h.seed['people'][:3]
    [duty] = h.detail(amendment)['shifts']
    url = f"/api/workspaces/{amendment['id']}"
    before = frozen(h, pub)
    absence(h, 'leave', start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00')

    role = 'approver' if submitted else 'coordinator'
    rebuilt, checked = [], []
    build, revalidate = snapshots._domain_snapshot, planning.revalidate

    def counted_build(db, workspace, *args, **kwargs):
        rebuilt.append(workspace.id)
        return build(db, workspace, *args, **kwargs)

    def counted_check(db, workspace, *args, **kwargs):
        checked.append(workspace.id)
        return revalidate(db, workspace, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(snapshots, '_domain_snapshot', counted_build)
        patch.setattr(planning, 'revalidate', counted_check)
        view = h.get(role, url + ('/review' if submitted else ''))
    assert rebuilt == checked == [amendment['id']]
    validation = view['workspace']['validation']
    assert view['change_diff']['sessions'] == []
    assert not view['workspace']['validation_current']
    assert validation['scope'] == 'published_changes' and not validation['valid']
    assert view['health']['fresh'] and not view['health']['valid']
    assert view['health']['summary']['places_open'] == 1
    window = h.get(role, url + '/parts?part=validation&start=2026-10-04&end=2026-10-05')
    for findings in (validation['findings'], window['items']):
        findings = [f for f in finding_observations({'findings': findings})
                    if f['shift_id'] == duty['id'] and f['severity'] == 'error']
        assert ('UNAVAILABLE', person) in {(f['code'], f['person_id']) for f in findings}
        assert 'COVERAGE_GAP' in {f['code'] for f in findings}
    assert [(row['places_filled'], row['places_needed']) for row in window['coverage']] == [(1, 2)]
    compact = h.get(role, url + '?view=compact')
    assert not compact['workspace']['validation_current']
    assert compact['health']['fresh'] and not compact['workspace']['validation']['valid']
    fix = h.get(role, url + '/fix-list')
    assert fix['summary']['places_filled'] == 1 and fix['summary']['places_total'] == 2
    must = [cause for cause in fix['causes'] if cause['level'] == 'must']
    assert {'UNAVAILABLE', 'COVERAGE_GAP'} <= {finding['code'] for cause in must for finding in cause['evidence']}
    assert all(not cause['acknowledgeable'] for cause in must)
    assert attention(h)[0]['count'] == 1

    if submitted:
        assert h.lifecycle(amendment, 'approve', 'approver', status=409)['error']['code'] == 'STALE_INPUTS'
        amendment = h.lifecycle(amendment, 'reopen')['workspace']
    else:
        [home] = [row for row in h.get('coordinator', '/api/home')['attention']
                  if row.get('rota_id') == amendment['id'] and row['key'] in {'unchecked', 'blocking'}]
        assert home['key'] == 'unchecked' and home['checked'] is False
        amendment = h.lifecycle(amendment, 'validate')['workspace']
        home = next(row for row in h.get('coordinator', '/api/home')['attention']
                    if row['key'] == 'blocking' and row['rota_id'] == amendment['id'])
        assert home['fix_list']['summary']['places_filled'] == 1
        assert h.lifecycle(amendment, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'

    update_duty(h, amendment, duty, participants=[
        {'person_id': pid, 'start': duty['start'], 'end': duty['end']} for pid in (colleague, replacement)])
    fix = h.get('coordinator', url + '/fix-list')
    assert fix['summary']['must'] == 0
    assert fix['summary']['places_filled'] == fix['summary']['places_total'] == 2
    assert frozen(h, pub) == before


@pytest.mark.parametrize('submitted', [False, True], ids=['draft', 'review'])
def test_partial_leave_checks_unchanged_amendment_duty(h, submitted):
    leave_start, duty_end = '2026-10-04T12:00:00+02:00', '2026-10-04T16:00:00+02:00'
    _, amendment = two_person_duty_amendment(h, end=duty_end)
    if submitted:
        amendment = h.lifecycle(amendment, 'submit')['workspace']
    [duty] = h.detail(amendment)['shifts']
    role = 'approver' if submitted else 'coordinator'
    url = f"/api/workspaces/{amendment['id']}"
    assert h.get(role, url + '/fix-list')['summary']['places_open'] == 0
    absence(h, 'leave', start=leave_start, end=duty_end)

    view = h.get(role, url + ('/review' if submitted else ''))
    assert view['change_diff']['sessions'] == []
    assert view['health']['fresh'] and view['health']['summary']['places_open'] == 1
    window = h.get(role, url + '/parts?part=validation&start=2026-10-04&end=2026-10-05')
    for rows in (view['workspace']['validation']['findings'], window['items']):
        findings = [f for f in finding_observations({'findings': rows})
                    if f['shift_id'] == duty['id'] and f['severity'] == 'error']
        for code, person in (('UNAVAILABLE', h.seed['people'][0]), ('COVERAGE_GAP', None)):
            assert {(aware(f['start']), aware(f['end'])) for f in findings
                    if f['code'] == code and f.get('person_id') == person} == {(aware(leave_start), aware(duty_end))}
    fix = h.get(role, url + '/fix-list')
    assert fix['summary']['places_open'] == 1
    assert fix['summary']['places_filled'] == 1 and fix['summary']['places_total'] == 2
    must = [cause for cause in fix['causes'] if cause['level'] == 'must']
    assert {'UNAVAILABLE', 'COVERAGE_GAP'} <= {finding['code'] for cause in must for finding in cause['evidence']}


def test_amendment_keeps_an_issued_person_warning_on_another_duty(h):
    from .test_overtime_extra_cover import extra_type

    person = h.seed['people'][0]
    typ = extra_type(h)['id']
    h.policy({'kind': 'allocation_overtime'}, {'person_id': person}, severity='advisory')
    rota = h.shift(h.workspace())['workspace']
    rota = h.shift(rota, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', typ=typ)['workspace']
    pub = h.publish(rota)['publication_id']
    issued = h.get('coordinator', f'/api/publications/{pub}')['original_validation']
    assert any(f['code'] == 'EXTRA_COVER_NOT_OVERTIME' and f['person_id'] == person for f in issued['findings'])

    amendment = h.workspace(base=pub)
    absence(h, 'leave', start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00')
    detail = h.detail(amendment)
    other = next(s for s in detail['shifts'] if s['assignment_type_id'] == typ)
    assert detail['change_diff']['sessions'] == []
    assert any(f['code'] == 'EXTRA_COVER_NOT_OVERTIME' and f['person_id'] == person
               and f['shift_id'] == other['id'] for f in detail['workspace']['validation']['findings'])


def test_away_rotation_rechecks_cover_on_an_unchanged_published_duty(h):
    from .test_residency import rotation_value, setup_residency

    _, _, cohort, types, people, _ = setup_residency(h)
    pub, amendment = two_person_duty_amendment(h)
    before = frozen(h, pub)
    rotation = rotation_value(people[0], cohort, types[0], start='2026-10-04', end='2026-10-05')
    h.configure('rotations', {**rotation, 'department_available': False}, role='coordinator')

    detail = h.detail(amendment)
    check = detail['workspace']['validation']
    assert detail['change_diff']['sessions'] == []
    assert not check['valid']
    assert {(f['code'], f['person_id']) for f in finding_observations(check) if f['severity'] == 'error'} >= {
        ('EXTERNAL_ROTATION', people[0]), ('COVERAGE_GAP', None)}
    assert [(row['places_filled'], row['places_needed']) for row in check['coverage']] == [(1, 2)]
    assert frozen(h, pub) == before


def test_approved_protected_time_rechecks_cover_on_an_unchanged_published_duty(h):
    from uuid import uuid4
    from .test_scheduling_facts_api import decide

    pub, amendment = two_person_duty_amendment(h)
    person = h.seed['people'][0]
    proposed = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': person,
        'line': {'id': str(uuid4()), 'weekdays': [6], 'start_time': '08:00', 'end_time': '12:00',
                 'starts_on': '2026-10-04', 'ends_on': '2026-10-05',
                 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Protect teaching time',
    })['fact']
    decide(h, proposed)

    detail = h.detail(amendment)
    check = detail['workspace']['validation']
    assert detail['change_diff']['sessions'] == []
    assert not check['valid']
    assert {(f['code'], f['person_id']) for f in finding_observations(check) if f['severity'] == 'error'} >= {
        ('RESTRICTION', person), ('COVERAGE_GAP', None)}
    assert [(row['places_filled'], row['places_needed']) for row in check['coverage']] == [(1, 2)]
    assert h.get('coordinator', f'/api/publications/{pub}')['original_validation']['valid']


@pytest.mark.parametrize('source', ['calendar_fact', 'catalogue_conversion', 'person_conversion', 'catalogue_policy'])
def test_current_protection_checks_an_unchanged_amendment_duty_after_capture(h, source):
    from .test_resources_calendars import update
    from .test_rule_catalogue_api import approve, line, propose
    from .test_rule_catalogue_v2_api import proposed
    from .test_scheduling_facts_api import decide

    person = h.seed['people'][0]
    rank = h.configure('categories', {'name': 'Synthetic protection rank',
        'starts_on': '2026-10-05' if source == 'calendar_fact' else '2026-01-01'})['record']
    conditions = [{'field': 'category_ids', 'values': [rank['id']]}]
    if source == 'person_conversion':
        conditions.append({'field': 'person_ids', 'values': [person]})
    rule_line = line(who={'conditions': conditions},
        weekdays=[6], start_time='08:00', end_time='12:00',
        numbers={'apply': {'value': None, 'level': 'mandatory'}})
    if source != 'calendar_fact':
        approve(h, propose(h, 'protected_time', [rule_line])['record'])
    pub, amendment = two_person_duty_amendment(h)
    amendment = h.lifecycle(h.lifecycle(amendment, 'submit')['workspace'], 'approve', 'approver')['workspace']

    if source == 'calendar_fact':
        fact = h.command('coordinator', 'calendar.protection.propose', {
            'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': person,
            'line': rule_line, 'reason': 'Protect time for the current rank',
        })['fact']
        decide(h, fact)
        update(h, 'categories', rank, starts_on='2026-10-04')
    elif source.endswith('conversion'):
        conversion = proposed(h)
        h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
                  conversion['id'], conversion['revision'])
    unaffected = h.detail(amendment)
    assert unaffected['workspace']['validation']['valid']
    h.command('coordinator', 'membership.create', {'person_id': person,
        'category_id': rank['id'], 'starts_on': '2026-10-04'})

    detail = h.detail(amendment)
    assert detail['change_diff']['sessions'] == []
    [duty] = detail['shifts']
    expected = {('RESTRICTION', person, duty['id']), ('COVERAGE_GAP', None, duty['id'])}
    check = detail['workspace']['validation']
    assert {(f['code'], f['person_id'], f['shift_id']) for f in finding_observations(check)
            if f['severity'] == 'error'} >= expected
    refused = h.lifecycle(amendment, 'publish', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED'
    assert {(f['code'], f['person_id'], f['shift_id']) for f in finding_observations(refused['details'])
            if f['severity'] == 'error'} >= expected
    assert h.get('coordinator', f'/api/publications/{pub}')['original_validation']['valid']


def assert_qualification_loss_and_replacement(h, pub, amendment, code):
    person, colleague, replacement = h.seed['people'][:3]
    url = f"/api/workspaces/{amendment['id']}"
    issued = frozen(h, pub)

    review = h.get('approver', url + '/review')
    assert h.lifecycle(amendment, 'approve', 'approver', status=409)['error']['code'] == 'STALE_INPUTS'
    amendment = h.lifecycle(amendment, 'reopen')['workspace']
    draft = h.detail(amendment)
    [duty] = draft['shifts']
    for view in (review, draft):
        assert view['change_diff']['sessions'] == []
        assert view['health']['fresh'] and not view['health']['valid']
        assert view['health']['summary']['places_open'] == 1
        validation = view['workspace']['validation']
        assert validation['scope'] == 'published_changes' and not validation['valid']
        errors = {(f['code'], f['person_id']) for f in finding_observations(validation)
                  if f['shift_id'] == duty['id'] and f['severity'] == 'error'}
        assert {(code, person), ('COVERAGE_GAP', None)} <= errors
        assert [(row['places_filled'], row['places_needed']) for row in validation['coverage']] == [(1, 2)]
    fix = h.get('coordinator', url + '/fix-list')
    assert (fix['summary']['places_filled'], fix['summary']['places_total']) == (1, 2)
    must = [cause for cause in fix['causes'] if cause['level'] == 'must']
    assert {code, 'COVERAGE_GAP'} <= {finding['code'] for cause in must for finding in cause['evidence']}
    assert all(not cause['acknowledgeable'] for cause in must)
    [home] = [row for row in h.get('coordinator', '/api/home')['attention']
              if row.get('rota_id') == amendment['id'] and row['key'] in {'unchecked', 'blocking'}]
    assert home['key'] == 'unchecked' and home['checked'] is False
    amendment = h.lifecycle(amendment, 'validate')['workspace']
    home = next(row for row in h.get('coordinator', '/api/home')['attention']
                if row['key'] == 'blocking' and row['rota_id'] == amendment['id'])
    assert home['fix_list']['summary']['places_filled'] == 1
    assert h.lifecycle(amendment, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'

    amendment = update_duty(h, amendment, duty, participants=[
        {'person_id': pid, 'start': duty['start'], 'end': duty['end']} for pid in (colleague, replacement)])
    fix = h.get('coordinator', url + '/fix-list')
    assert fix['summary']['must'] == 0
    assert fix['summary']['places_filled'] == fix['summary']['places_total'] == 2
    assert frozen(h, pub) == issued
    successor = h.publish(amendment)['publication_id']
    published = h.get('coordinator', f'/api/publications/{successor}')['original_validation']
    assert published['valid']
    assert [(row['places_filled'], row['places_needed']) for row in published['coverage']] == [(2, 2)]


def test_membership_end_rechecks_cover_on_unchanged_published_duty(h):
    pub, amendment = two_person_duty_amendment(h)
    amendment = h.lifecycle(amendment, 'submit')['workspace']
    with transaction(h.app.state.engine) as db:
        membership = db.scalar(select(m.Membership).where(
            m.Membership.department_id == h.seed['department_id'], m.Membership.person_id == h.seed['people'][0]))
        target, revision = membership.id, membership.revision
    h.command('admin', 'membership.end', {'ends_on': '2026-10-04', 'reason': 'Membership ends before the duty'},
              target, revision)

    assert_qualification_loss_and_replacement(h, pub, amendment, 'NOT_ELIGIBLE')


def test_service_eligibility_end_rechecks_cover_on_unchanged_published_duty(h):
    pub, amendment = two_person_duty_amendment(h)
    amendment = h.lifecycle(amendment, 'submit')['workspace']
    with transaction(h.app.state.engine) as db:
        eligibility = db.scalar(select(m.Eligibility).where(m.Eligibility.department_id == h.seed['department_id'],
            m.Eligibility.person_id == h.seed['people'][0], m.Eligibility.service_id == h.seed['services'][0]))
        target, revision = eligibility.id, eligibility.revision
    h.command('credentialer', 'eligibility.end', {'ends_on': '2026-10-04', 'reason': 'Authorisation ends before the duty'},
              target, revision)

    assert_qualification_loss_and_replacement(h, pub, amendment, 'NOT_ELIGIBLE')


def test_person_tag_restriction_rechecks_cover_on_unchanged_published_duty(h):
    tag = h.configure('tags', {'name': 'Restricted cover', 'labels': ['people']})['record']
    h.policy({'kind': 'restriction'}, {'tags': [tag['name']]})
    pub, amendment = two_person_duty_amendment(h)
    amendment = h.lifecycle(amendment, 'submit')['workspace']
    h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': h.seed['people'][0]}],
        'reason': 'Apply the cover restriction'}, tag['id'], tag['revision'])

    assert_qualification_loss_and_replacement(h, pub, amendment, 'RESTRICTION')


def _role_amendment(h, role):
    person, colleague = h.seed['people'][:2]
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    skill = h.seed['capability' if role == 'seat' else 'supervisor_capability']
    people = [person]
    if role == 'lead':
        from .test_team_lead import lead_type

        typ = lead_type(h)
        people = [{'person_id': person, 'start': start, 'end': end, 'team_lead': True}, colleague]
    else:
        definition = {'requirements': [{'minimum': 1}]}
        if role == 'seat':
            definition['requirements'][0]['capabilities'] = [{'capability_id': skill, 'minimum': 1}]
        else:
            rank = h.seed['trainee_category']
            h.command('coordinator', 'membership.create', {'person_id': colleague, 'category_id': rank,
                'starts_on': '2020-01-01'})
            definition['requirements'][0]['minimum'] = 2
            definition['supervision'] = {'trainee_category_ids': [rank], 'capability_id': skill,
                                         'trainees_per_supervisor': 1, 'require_pairing': True}
            people = [{'person_id': person, 'start': start, 'end': end, 'participation': 'supervisor'},
                      {'person_id': colleague, 'start': start, 'end': end, 'participation': 'trainee',
                       'supervisor_person_id': person}]
        typ = h.configure('assignment_types', {'name': 'Dated cover qualification', 'starts_on': '2026-10-01',
                                               'definition': definition})['record']['id']
    draft = h.shift(h.workspace(), typ=typ if role == 'seat' else None)['workspace']
    draft = h.shift(draft, start, end, typ=typ, people=people)['workspace']
    pub = h.publish(draft)['publication_id']
    return pub, h.workspace(base=pub), _capability_grant(h, person, skill)


def _capability_grant(h, person, capability):
    with transaction(h.app.state.engine) as db:
        grant = db.scalar(select(m.CapabilityGrant).where(m.CapabilityGrant.department_id == h.seed['department_id'],
            m.CapabilityGrant.person_id == person, m.CapabilityGrant.capability_id == capability))
        return grant.id, grant.revision


def _remove_cover_grant(h, grant, *, revoke=False):
    return h.command('credentialer', 'grant.revoke' if revoke else 'grant.update_dates',
                     {'ends_on': '2026-10-06', 'reason': 'Retire synthetic cover qualification'}, *grant)


def _person_cover_amendment(h):
    from .test_rule_catalogue_api import approve, line, propose

    rule = 'people_per_session'
    who = {'conditions': [{'field': 'person_ids', 'values': h.seed['people'][:2]}]}
    scoped = line(who=who, starts_on='2026-10-06',
                  numbers={'min': {'value': 1, 'level': 'mandatory'}})
    live = approve(h, propose(h, rule, [scoped])['record'])
    draft = h.shift(h.workspace())['workspace']
    draft = h.shift(draft, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')['workspace']
    pub = h.publish(draft)['publication_id']
    stronger = {**scoped, 'numbers': {'min': {'value': 2, 'level': 'mandatory'}}}
    return h.workspace(base=pub), lambda: approve(h, propose(h, rule, [stronger],
        policy_id=live['id'], revision=live['revision'])['record'])


def _assert_role_service_scope(h, amendment, code):
    from apps.api.services import planning, published_changes
    from apps.api.snapshots import domain_snapshot
    from packages.domain.validation import finding_observations

    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, amendment['id'])
        data = domain_snapshot(db, workspace)
        earlier, affected = sorted((d for d in data['shifts'] if d.get('workspace_id') == workspace.id),
                                   key=lambda d: d['start'])
        assert published_changes.validation_scope(db, workspace, data)
        assert data['_published_session_checks'] == {affected['id']}
        assert earlier['id'] not in data['_published_session_checks']
        result = planning.revalidate(db, workspace, store=False)
        assert result['retained_checks']['session_count'] == 1
        assert not result['valid']
        assert any(f['shift_id'] == affected['id'] and f['code'] == code and f['severity'] == 'error'
                   for f in finding_observations(result))


def _assert_role_on_amendment_and_review(h, amendment, change, code):
    from packages.domain.validation import finding_observations

    submitted = h.lifecycle(amendment, 'submit')['workspace']
    change()
    url = f"/api/workspaces/{submitted['id']}"
    review = h.get('approver', url + '/review')
    assert h.lifecycle(submitted, 'approve', 'approver', status=409)['error']['code'] == 'STALE_INPUTS'
    draft = h.lifecycle(submitted, 'reopen')['workspace']
    detail = h.detail(draft)
    _, affected = sorted(detail['shifts'], key=lambda sh: sh['start'])
    for view in (review, detail):
        assert view['change_diff']['sessions'] == []
        validation = view['workspace']['validation']
        assert validation['scope'] == 'published_changes' and not validation['valid']
        errors = [f for f in finding_observations(validation) if f['code'] == code and f['severity'] == 'error']
        assert {f['shift_id'] for f in errors} == {affected['id']}
    fix = h.get('coordinator', url + '/fix-list')
    assert any(f['code'] == code for cause in fix['causes'] if cause['level'] == 'must' for f in cause['evidence'])
    assert h.lifecycle(draft, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'


def test_amendment_scope_rechecks_dated_skill_seat_loss(h):
    _, amendment, grant = _role_amendment(h, 'seat')
    _remove_cover_grant(h, grant)
    _assert_role_service_scope(h, amendment, 'CAPABILITY_GAP')


def test_amendment_scope_rechecks_supervision_loss(h):
    _, amendment, grant = _role_amendment(h, 'supervisor')
    _remove_cover_grant(h, grant, revoke=True)
    _assert_role_service_scope(h, amendment, 'SUPERVISION_GAP')


def test_amendment_scope_rechecks_named_lead_loss(h):
    _, amendment, grant = _role_amendment(h, 'lead')
    _remove_cover_grant(h, grant, revoke=True)
    _assert_role_service_scope(h, amendment, 'LEAD_GAP')


def test_amendment_scope_rechecks_changed_person_cover_line(h):
    amendment, change = _person_cover_amendment(h)
    change()
    _assert_role_service_scope(h, amendment, 'SCOPED_COVERAGE_GAP')


def test_amendment_and_review_show_a_lost_skill_seat(h):
    _, amendment, grant = _role_amendment(h, 'seat')
    _assert_role_on_amendment_and_review(h, amendment, lambda: _remove_cover_grant(h, grant), 'CAPABILITY_GAP')


def test_amendment_and_review_show_lost_supervision(h):
    _, amendment, grant = _role_amendment(h, 'supervisor')
    _assert_role_on_amendment_and_review(h, amendment, lambda: _remove_cover_grant(h, grant, revoke=True),
                                        'SUPERVISION_GAP')


def test_amendment_and_review_show_a_lost_named_lead(h):
    _, amendment, grant = _role_amendment(h, 'lead')
    _assert_role_on_amendment_and_review(h, amendment, lambda: _remove_cover_grant(h, grant, revoke=True), 'LEAD_GAP')


def test_amendment_and_review_show_a_changed_person_cover_line(h):
    amendment, change = _person_cover_amendment(h)
    _assert_role_on_amendment_and_review(h, amendment, change, 'SCOPED_COVERAGE_GAP')


@pytest.mark.parametrize('case', ['tag', 'skill_gain', 'skill_loss', 'same_group'])
def test_ordered_lead_group_changes_recheck_published_duties(h, case):
    from .test_rule_catalogue_api import approve, line, person, propose

    lead, colleague = h.seed['people'][:2]
    if case == 'tag':
        tag = h.configure('tags', {'name': 'Priority lead group', 'labels': ['people']})['record']
        condition = {'field': 'tags', 'values': [tag['name']]}
    else:
        skill = h.configure('capabilities', {'name': 'Priority lead skill', 'starts_on': '2026-10-01'})['record']
        grant = h.command('credentialer', 'grant.create', {
            'person_id': colleague, 'capability_id': skill['id'],
            'starts_on': '2026-10-07' if case == 'skill_gain' else '2026-10-01',
            'evidence': 'Synthetic lead skill evidence',
        })['record']
        condition = {'field': 'capability_ids', 'values': [skill['id']]}
    group = {'conditions': [condition]}
    order = {
        'tag': [group, person(lead), person(colleague)],
        'skill_gain': [group, person(lead)],
        'skill_loss': [person(lead), group],
        'same_group': [person(lead), person(colleague), group],
    }[case]
    approve(h, propose(h, 'team_leads', [line(starts_on='2026-10-06',
        numbers={'min': {'value': 1, 'level': 'mandatory'}},
        settings={'team_lead_requirement': {'selection_order': order}})])['record'])

    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    draft = h.shift(h.workspace())['workspace']
    issued = h.shift(draft, start, end,
                     people=[{'person_id': lead, 'start': start, 'end': end, 'team_lead': True}, colleague])
    publication = h.publish(issued['workspace'])['publication_id']
    amendment = h.workspace(base=publication)
    duty = next(row for row in h.detail(amendment)['shifts'] if aware(row['start']) == aware(start))

    if case == 'tag':
        h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': colleague}],
            'reason': 'Apply the priority lead tag'}, tag['id'], tag['revision'])
    else:
        if case == 'skill_gain':
            impact = h.command('credentialer', 'grant.update_dates', {
                'starts_on': '2026-10-06', 'reason': 'Extend synthetic lead skill dates',
            }, grant['id'], grant['revision'])['published_impact']
        else:
            impact = _remove_cover_grant(h, (grant['id'], grant['revision']), revoke=True)['published_impact']
        expected_hits = [] if case == 'same_group' else [(publication, issued['shift_id'], colleague)]
        assert impact['count'] == len(expected_hits)
        assert [(row['publication_id'], row['shift_id'], row['person_id'])
                for row in impact['sessions']] == expected_hits

    validation = h.lifecycle(amendment, 'validate')['validation']
    assert validation['scope'] == 'published_changes'
    assert validation['retained_checks']['session_count'] == (2 if case == 'same_group' else 1)
    displaced = case in {'tag', 'skill_gain'}
    assert validation['valid'] == (not displaced)
    findings = {(f['shift_id'], f['person_id']) for f in finding_observations(validation)
                if f['code'] == 'LEAD_NOT_QUALIFIED' and f['severity'] == 'error'}
    assert findings == ({(duty['id'], lead)} if displaced else set())


def _publish_grant_lead_duty(h, lead, colleague, skills, *, ordered=True):
    from .test_rule_catalogue_api import approve, line, person, propose

    group = {'conditions': [*person(colleague)['conditions'], {'field': 'capability_ids', 'op': 'all', 'values': skills}]}
    settings = {'selection_order': [group, person(lead)]} if ordered else {}
    approve(h, propose(h, 'team_leads', [line(starts_on='2026-10-06',
        numbers={'min': {'value': 1, 'level': 'mandatory'}},
        settings={'team_lead_requirement': settings})])['record'])
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    draft = h.shift(h.workspace())['workspace']
    issued = h.shift(draft, start, end,
                     people=[{'person_id': lead, 'start': start, 'end': end, 'team_lead': True}, colleague])
    return h.publish(issued['workspace'])['publication_id'], issued['shift_id'], start


def _lead_skills(h, names):
    return [h.configure('capabilities', {'name': name, 'starts_on': '2026-10-01'})['record']['id'] for name in names]


def _revoked_lead_grant(h, payload):
    grant = h.command('credentialer', 'grant.create', payload)['record']
    return h.command('credentialer', 'grant.revoke', {'ends_on': None, 'reason': 'Withdraw skill evidence'},
                     grant['id'], grant['revision'])['record']


@contextmanager
def _grant_duty_reads(h):
    reads = []

    def sql(_connection, _cursor, statement, *_):
        if 'FROM shifts JOIN assignments' in statement:
            reads.append(statement)

    engine = h.app.state.engine
    event.listen(engine, 'before_cursor_execute', sql)
    try:
        yield reads
    finally:
        event.remove(engine, 'before_cursor_execute', sql)


@pytest.mark.parametrize('action', ['create', 'restore', 'bulk_create'])
def test_grant_activation_reports_displaced_published_lead_and_notifies_coordinators(h, action):
    from .test_be16_published import notify

    lead, colleague = h.seed['people'][:2]
    names = ['Priority lead skill', 'Second lead skill'] if action == 'bulk_create' else ['Priority lead skill']
    skills = _lead_skills(h, names)
    dates = {'starts_on': '2026-10-01', 'evidence': 'Synthetic lead skill evidence'}
    payload = {**dates, 'person_id': colleague, 'capability_id': skills[0]}
    if action == 'restore':
        revoked = _revoked_lead_grant(h, payload)
    publication, shift_id, start = _publish_grant_lead_duty(h, lead, colleague, skills)
    amendment = h.workspace(base=publication)
    duty = next(row for row in h.detail(amendment)['shifts'] if aware(row['start']) == aware(start))

    if action == 'restore':
        result = h.command('credentialer', 'grant.restore', {
            'starts_on': dates['starts_on'], 'ends_on': None, 'reason': 'Reinstate reviewed skill evidence',
        }, revoked['id'], revoked['revision'])
    elif action == 'bulk_create':
        bulk_payload = {**dates, 'person_ids': [colleague, lead], 'capability_ids': skills,
                        'reason': 'Grant both priority skills'}
        h.client('credentialer')
        with _grant_duty_reads(h) as reads:
            result = h.command('credentialer', 'grant.bulk_create', bulk_payload)
        assert len(result['created']) == len(skills) * 2
        assert len(reads) == 1
        repeated = h.command('credentialer', 'grant.bulk_create', bulk_payload)
        assert repeated['created'] == [] and 'published_impact' not in repeated
    else:
        result = h.command('credentialer', 'grant.create', payload)

    impact = result['published_impact']
    assert impact['count'] == 1
    assert [(row['publication_id'], row['shift_id'], row['person_id']) for row in impact['sessions']] == [
        (publication, shift_id, colleague)]
    grant = result['created'][0] if action == 'bulk_create' else result['record']
    with transaction(h.app.state.engine) as db:
        notices = list(db.scalars(select(m.Outbox).where(m.Outbox.kind == 'credential_impact')))
        assert [notice.payload['person_id'] for notice in notices] == [colleague]
    notice = notify(h, f"credential-impact:{grant['id']}:{grant['revision']}", 'coordinator')
    assert notice['published_impact'] == impact
    validation = h.lifecycle(amendment, 'validate')['validation']
    assert not validation['valid']
    assert {(f['shift_id'], f['person_id']) for f in finding_observations(validation)
            if f['code'] == 'LEAD_NOT_QUALIFIED' and f['severity'] == 'error'} == {(duty['id'], lead)}


@pytest.mark.parametrize('ordered', [True, False])
@pytest.mark.parametrize('kind', ['grant.create', 'grant.restore'])
def test_bulk_apply_grants_share_published_impact_reads_and_see_prior_items(h, monkeypatch, kind, ordered):
    from apps.api import snapshots

    lead, colleague = h.seed['people'][:2]
    skills = _lead_skills(h, ['Priority lead skill', 'Second lead skill'])
    dates = {'starts_on': '2026-10-01', 'ends_on': None}
    payloads = [{**dates, 'person_id': colleague, 'capability_id': skill, 'evidence': 'Synthetic lead skill evidence'}
                for skill in skills]
    if kind == 'grant.restore':
        revoked = [_revoked_lead_grant(h, payload) for payload in payloads]
        items = [{'target_id': grant['id'], 'expected_revision': grant['revision'], 'payload': dates} for grant in revoked]
    else:
        items = [{'payload': payload} for payload in payloads]
    publication, shift_id, _ = _publish_grant_lead_duty(h, lead, colleague, skills, ordered=ordered)
    h.client('credentialer')
    reads = {'scheduling_rule_inputs': 0, 'snapshot_inputs': 0, 'domain_snapshot': 0}

    def count(name):
        read = getattr(snapshots, name)

        def counted(*args, **kwargs):
            reads[name] += 1
            return read(*args, **kwargs)

        monkeypatch.setattr(snapshots, name, counted)

    for name in ('scheduling_rule_inputs', 'snapshot_inputs', 'domain_snapshot'):
        count(name)

    with _grant_duty_reads(h) as duty_reads:
        result = h.command('credentialer', 'bulk.apply',
                           {'item_kind': kind, 'items': items, 'reason': 'Record both priority skills'})
    assert result['counts']['changed'] == 2
    first, second = [item['results'][0]['published_impact'] for item in result['items']]
    assert first == {'count': 0, 'sessions': []}
    assert second['count'] == int(ordered)
    if ordered:
        assert [(row['publication_id'], row['shift_id'], row['person_id']) for row in second['sessions']] == [
            (publication, shift_id, colleague)]
    else:
        assert second['sessions'] == []
    assert len(duty_reads) == int(ordered)
    assert reads == {'scheduling_rule_inputs': 1, 'snapshot_inputs': int(ordered),
                     'domain_snapshot': int(ordered)}


def test_bulk_grant_impact_refreshes_after_clinic_eligibility_ends(h):
    lead, colleague = h.seed['people'][:2]
    skills = _lead_skills(h, ['Priority lead skill', 'Second lead skill'])
    _publish_grant_lead_duty(h, lead, colleague, skills)
    with transaction(h.app.state.engine) as db:
        eligibility = db.scalar(select(m.Eligibility).where(
            m.Eligibility.person_id == colleague, m.Eligibility.service_id == h.seed['services'][0]))
        end_eligibility = {'item_kind': 'eligibility.end', 'target_id': eligibility.id,
                           'expected_revision': eligibility.revision, 'payload': {'ends_on': '2026-10-06'}}
    first, second = [{'item_kind': 'grant.create', 'payload': {'starts_on': '2026-10-01', 'person_id': colleague,
                      'capability_id': skill, 'evidence': 'Synthetic lead skill evidence'}} for skill in skills]
    result = h.command('credentialer', 'bulk.apply',
                       {'items': [first, end_eligibility, second], 'reason': 'Update both skills and clinic permission'})
    assert result['counts']['changed'] == 3
    impacts = [item['results'][0]['published_impact'] for item in result['items']]
    assert [impact['count'] for impact in impacts] == [0, 1, 0]


def test_grant_revoke_returns_published_impact_for_duties_that_used_it(h):
    from .test_be16_published import notify

    pub, _, grant = _role_amendment(h, 'supervisor')
    issued = h.get('coordinator', f'/api/publications/{pub}')
    affected = max(issued['snapshot']['shifts'], key=lambda sh: sh['start'])
    result = _remove_cover_grant(h, grant, revoke=True)
    impact = result['published_impact']
    assert impact['count'] == 1
    [duty] = impact['sessions']
    assert duty['publication_id'] == pub and duty['shift_id'] == affected['id']
    assert duty['person_id'] == h.seed['people'][0]
    assert duty['type'] == affected['type_snapshot']['name']
    notice = notify(h, f'credential-impact:{grant[0]}:{result["record"]["revision"]}', 'coordinator')
    assert notice['published_impact'] == impact


@pytest.fixture
def cover_rule_amendment(h):
    from .test_rule_catalogue_api import approve, line, propose

    def amendment(case):
        a, b = h.seed['people'][:2]
        start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
        draft = h.shift(h.workspace())['workspace']
        people, typ = [a], None
        if case == 'condition_trigger':
            trigger_tag = h.configure('tags', {'name': 'Companion trigger', 'labels': ['people']})['record']
            h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': a}],
                      'reason': 'Identify the companion cover trigger'}, trigger_tag['id'], trigger_tag['revision'])
        if case == 'empty':
            typ = h.configure('assignment_types', {'name': 'Optional cover', 'starts_on': '2026-10-01',
                'definition': {'requirements': [{'minimum': 0}]}})['record']['id']
            people = []
        draft = h.shift(draft, start, end, people=people, typ=typ)['workspace']
        pub = h.publish(draft)['publication_id']
        if case in {'absent', 'empty'}:
            rule = 'people_per_session'
            scoped = line(starts_on='2026-10-06', numbers={'min': {'value': 1, 'level': 'mandatory'}},
                          who={'conditions': [{'field': 'person_ids', 'values': [b]}]})
        else:
            rule = 'companion_cover'
            trigger = ({'when_person_ids': [a]} if case == 'named_trigger' else
                       {'when_conditions': {'conditions': [{'field': 'tags', 'values': [trigger_tag['name']]}]}})
            scoped = line(starts_on='2026-10-06', numbers={'min': {'value': 2, 'level': 'mandatory'}},
                          settings={'minimum_cover': trigger})
        return h.workspace(base=pub), lambda: approve(h, propose(h, rule, [scoped])['record'])

    return amendment


@pytest.mark.parametrize('case', ['absent', 'empty', 'named_trigger', 'condition_trigger'])
def test_amendment_scope_reaches_rule_where_without_requiring_who_on_duty(h, cover_rule_amendment, case):
    amendment, change = cover_rule_amendment(case)
    change()
    _assert_role_service_scope(h, amendment, 'SCOPED_COVERAGE_GAP')


@pytest.mark.parametrize('case', ['absent', 'empty', 'named_trigger', 'condition_trigger'])
def test_amendment_api_reaches_rule_where_without_requiring_who_on_duty(h, cover_rule_amendment, case):
    amendment, change = cover_rule_amendment(case)
    _assert_role_on_amendment_and_review(h, amendment, change, 'SCOPED_COVERAGE_GAP')


@pytest.fixture
def qualification_fact_amendment(h):
    from .test_rule_catalogue_api import approve, line, propose
    from .test_team_lead import lead_type

    def retire(kind, ident):
        record = next(row for row in h.get('admin', '/api/catalogues')[kind] if row['id'] == ident)
        return h.configure(kind, {'name': record['name'], 'starts_on': record['starts_on'], 'ends_on': '2026-10-06'},
                           ident, record['revision'])

    def amendment(case):
        if case == 'skill_definition':
            _, draft, _ = _role_amendment(h, 'seat')
            return draft, lambda: retire('capabilities', h.seed['capability']), 'CAPABILITY_GAP'

        start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
        person, colleague = h.seed['people'][:2]
        lead = {'person_id': person, 'start': start, 'end': end, 'team_lead': True}
        typ = None
        if case == 'rank_definition':
            rank = h.configure('categories', {'name': 'Additional lead rank', 'starts_on': '2026-10-01'})['record']['id']
            h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': rank,
                                                            'starts_on': '2026-10-01'})
            typ = lead_type(h, lead={'minimum': 1, 'maximum': 1, 'capability_ids': [], 'category_ids': [rank]})
            change = lambda: retire('categories', rank)
            code = 'LEAD_GAP'
        elif case in {'lead_tag', 'person_tag'}:
            name = 'Lead cover group'
            if case == 'lead_tag':
                tag = h.configure('tags', {'name': name, 'labels': ['people']})['record']
                target = {'kind': 'people', 'id': person}
                tag = h.command('admin', 'tag.members', {'add': [target], 'reason': 'Record qualified lead group'},
                                tag['id'], tag['revision'])['record']
                change = lambda: h.command('admin', 'tag.members', {
                    'remove': [target], 'reason': 'Remove lead group membership'}, tag['id'], tag['revision'])
            else:
                row = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == person)
                row = h.configure('people', {'display_name': row['display_name'], 'tags': [name]},
                                  person, row['revision'])['record']
                change = lambda: h.configure('people', {'display_name': row['display_name'], 'tags': []},
                                             person, row['revision'])
            approve(h, propose(h, 'team_leads', [line(starts_on='2026-10-06',
                numbers={'min': {'value': 1, 'level': 'mandatory'}},
                who={'conditions': [{'field': 'tags', 'values': [name]}]})])['record'])
            code = 'LEAD_GAP'
        else:
            rank = h.seed['trainee_category']
            typ = h.configure('assignment_types', {'name': 'Dated supervision', 'starts_on': '2026-10-01',
                'definition': {'requirements': [{'minimum': 1}], 'supervision': {'trainee_category_ids': [rank],
                    'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
                    'require_pairing': True}}})['record']['id']
            # This colleague becomes a trainee by rank alone, with no one else on the duty.
            change = lambda: h.command('coordinator', 'membership.create', {'person_id': colleague, 'category_id': rank,
                                                                            'starts_on': '2026-10-06'})
            code = 'SUPERVISION_GAP'
        draft = h.shift(h.workspace())['workspace']
        people = [colleague] if case == 'trainee_rank' else [lead, colleague]
        draft = h.shift(draft, start, end, typ=typ, people=people)['workspace']
        pub = h.publish(draft)['publication_id']
        return h.workspace(base=pub), change, code

    return amendment


@pytest.mark.parametrize('case', ['skill_definition', 'rank_definition', 'lead_tag', 'person_tag', 'trainee_rank'])
def test_amendment_scope_reaches_changed_cover_facts(h, qualification_fact_amendment, case):
    amendment, change, code = qualification_fact_amendment(case)
    change()
    _assert_role_service_scope(h, amendment, code)


@pytest.mark.parametrize('case', ['skill_definition', 'rank_definition', 'lead_tag', 'person_tag', 'trainee_rank'])
def test_amendment_api_reaches_changed_cover_facts(h, qualification_fact_amendment, case):
    amendment, change, code = qualification_fact_amendment(case)
    _assert_role_on_amendment_and_review(h, amendment, change, code)


def test_amendment_compares_the_skill_definition_used_at_issue(h):
    from .test_resources_calendars import update

    skill = next(row for row in h.get('admin', '/api/catalogues')['capabilities']
                 if row['id'] == h.seed['capability'])
    skill = update(h, 'capabilities', skill, ends_on='2026-10-06')
    typ = h.configure('assignment_types', {'name': 'Dated cover qualification', 'starts_on': '2026-10-01',
        'definition': {'requirements': [{'minimum': 1, 'capabilities': [
            {'capability_id': skill['id'], 'minimum': 1}]}]}})['record']['id']
    draft = h.shift(h.workspace())['workspace']
    skill = update(h, 'capabilities', skill, ends_on=None)
    draft = h.shift(draft, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00',
                    typ=typ, people=[h.seed['people'][0]])['workspace']
    pub = h.publish(draft)['publication_id']
    with transaction(h.app.state.engine) as db:
        cover = db.get(m.Publication, pub).snapshot['fairness_qualification']['cover']
        assert cover['capabilities'][skill['id']]['ends_on'] == '2026-10-06'
        assert cover['authority']['_duty_capabilities'][skill['id']]['ends_on'] is None
    amendment = h.workspace(base=pub)
    update(h, 'capabilities', skill, ends_on='2026-10-06')

    _assert_role_service_scope(h, amendment, 'CAPABILITY_GAP')


def test_amendment_rechecks_unchanged_rule_with_changed_current_rank(h):
    from .test_resources_calendars import update
    from .test_rule_catalogue_api import approve, line, propose

    person = h.seed['people'][0]
    rank = h.configure('categories', {'name': 'Dated minimum cover rank', 'starts_on': '2026-10-05'})['record']
    h.command('coordinator', 'membership.create', {'person_id': person,
        'category_id': rank['id'], 'starts_on': '2026-10-04'})
    approve(h, propose(h, 'people_per_session', [line(starts_on='2026-10-06',
        who={'conditions': [{'field': 'category_ids', 'values': [rank['id']]}]},
        numbers={'min': {'value': 1, 'level': 'mandatory'}})])['record'])
    draft = h.shift(h.workspace())['workspace']
    rank = update(h, 'categories', rank, starts_on='2026-10-04')
    draft = h.shift(draft, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00',
                    people=[person])['workspace']
    pub = h.publish(draft)['publication_id']
    amendment = h.workspace(base=pub)
    update(h, 'categories', rank, starts_on='2026-10-07')

    _assert_role_service_scope(h, amendment, 'SCOPED_COVERAGE_GAP')


@pytest.mark.parametrize('role,expected', [('seat', 2), ('supervisor', 1), ('lead', 1)])
def test_old_publication_rechecks_role_duties_without_frozen_qualifications(h, role, expected, monkeypatch):
    from apps.api.services import planning, published_changes
    from apps.api.snapshots import domain_snapshot

    build_snapshot = planning.publication_snapshot

    def legacy_snapshot(*args, **kwargs):
        snapshot = build_snapshot(*args, **kwargs)
        return {key: value for key, value in snapshot.items()
                if key not in {'fairness_qualification', 'input_revision'}}

    monkeypatch.setattr(planning, 'publication_snapshot', legacy_snapshot)
    _, amendment, _ = _role_amendment(h, role)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, amendment['id'])
        data = domain_snapshot(db, workspace)
        assert published_changes.validation_scope(db, workspace, data)
        duties = sorted((sh for sh in data['shifts'] if sh['workspace_id'] == workspace.id), key=lambda sh: sh['start'])
        assert data['_published_session_checks'] == {sh['id'] for sh in duties[-expected:]}


@pytest.mark.parametrize('role,revoke', [('seat', False), ('lead', True)])
def test_grant_loss_returns_affected_skill_seat_and_lead_duties(h, role, revoke):
    from .test_be16_published import notify

    pub, _, grant = _role_amendment(h, role)
    issued = h.get('coordinator', f'/api/publications/{pub}')
    affected = max(issued['snapshot']['shifts'], key=lambda sh: sh['start'])
    result = _remove_cover_grant(h, grant, revoke=revoke)
    impact = result['published_impact']
    assert impact['count'] == 1
    [duty] = impact['sessions']
    assert duty['publication_id'] == pub and duty['shift_id'] == affected['id']
    assert duty['person_id'] == h.seed['people'][0]
    assert notify(h, f'credential-impact:{grant[0]}:{result["record"]["revision"]}', 'coordinator')['published_impact'] == impact


def test_staffing_suggestions_share_issued_evidence_between_candidates(h, monkeypatch):
    from apps.api.services import published_changes
    from .test_staffing_suggestions import ask

    _, amendment, grant = _role_amendment(h, 'seat')
    shift = min(h.detail(amendment)['shifts'], key=lambda duty: duty['start'])
    _remove_cover_grant(h, grant)
    original = published_changes._issued_cover_context
    receipts = []

    def capture(*args, **kwargs):
        value = original(*args, **kwargs)
        receipts.append(value)
        return value

    monkeypatch.setattr(published_changes, '_issued_cover_context', capture)
    result = ask(h, amendment, shift)
    assert result['evaluated_count'] >= 2
    assert all(not candidate['whole_candidate_valid'] for candidate in result['candidates'])
    assert len(receipts) == 1 and receipts[0] is not None


def test_amendment_check_version_expires_only_amendment_evidence(h, monkeypatch):
    from apps.api.services import published_changes
    from apps.api.services.rota_summary import current_check
    from apps.api.services.workspace_reads import stored_checks
    from apps.api.snapshots import cheap_fingerprints

    _, amendment = two_person_duty_amendment(h)
    rota = h.workspace(start='2026-10-11', end='2026-10-18')
    rota = h.shift(rota, '2026-10-11T08:00:00+02:00', '2026-10-11T12:00:00+02:00')['workspace']
    h.lifecycle(rota, 'validate')
    h.lifecycle(amendment, 'validate')
    with transaction(h.app.state.engine) as db:
        ordinary, changed = (db.get(m.Workspace, row['id']) for row in (rota, amendment))
        workspaces = [ordinary, changed]
        checks = stored_checks(db, workspaces)
        assert set(cheap_fingerprints(db, workspaces, checks=checks)) == {ordinary.id, changed.id}
        assert current_check(db, ordinary) and current_check(db, changed)

        monkeypatch.setattr(published_changes, 'PUBLISHED_CHECK_VERSION', published_changes.PUBLISHED_CHECK_VERSION + 1)
        assert set(cheap_fingerprints(db, workspaces, checks=checks)) == {ordinary.id}
        assert current_check(db, ordinary) and not current_check(db, changed)


def test_amendment_rechecks_when_a_change_list_takes_ownership(h):
    _, publication_id, [shift_id] = issue(h, days=(4,))
    amendment = h.workspace(base=publication_id)
    before = h.detail(amendment)
    assert before['workspace']['validation_current']
    assert before['workspace']['validation']['scope'] == 'published_changes'

    h.command('coordinator', 'publication.change', {'kind': 'cancel', 'shift_id': shift_id,
        'reason': 'Cancel the issued session'}, target=publication_id)

    after = h.detail(amendment)
    assert after['current_fingerprint'] == before['current_fingerprint']
    assert not after['workspace']['validation_current']
    assert after['workspace']['validation'].get('scope') != 'published_changes'


@pytest.mark.parametrize('kind', ['leave', 'pattern', 'recorded'])
def test_publish_then_approved_absence_has_one_current_task_and_frozen_evidence(h, kind):
    w, pub, ids = issue(h)
    before = frozen(h, pub)
    assert attention(h) == []
    absence(h, kind)
    # Actual API reproduction: canonical grid already sees this overlap before Home is fixed.
    grid = h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    affected = [s for s in grid['shifts'] if any(c['code'] == 'UNAVAILABLE' for c in s.get('double_booking_conflicts', []))]
    assert [s['id'] for s in affected] == [ids[2]]
    assert frozen(h, pub) == before
    items = attention(h)
    assert len(items) == 1, {'home': items, 'grid_absent': [s['id'] for s in affected]}
    item = items[0]
    assert item['count'] == 1 and len(item['sample']) == 1
    fact = item['sample'][0]
    assert fact['publication_id'] == pub and fact['shift_id'] == ids[2]
    assert aware(fact['start']) == aware('2026-10-06T07:00:00Z') and aware(fact['end']) == aware('2026-10-06T08:00:00Z')
    assert fact['action'] == item['action']
    assert fact['action'] == {'key': 'amend_publication', 'publication_id': pub, 'workspace_id': w['id'],
        'amendment_workspace_id': None, 'amendment_shift_id': None, 'amendment_shift_state': 'not_created',
        'shift_id': ids[2], 'date': '2026-10-06'}
    current = grid['sources'][0]['operational']
    assert current['conflicting_assignments'] == current['affected_sessions'] == 1
    issued = h.get('coordinator', '/api/publications/' + pub)
    assert issued['operational']['conflicting_assignments'] == 1
    assert frozen(h, pub) == before


def test_duplicate_absences_and_open_amendment_are_one_task(h):
    w, pub, ids = issue(h)
    before = frozen(h, pub)
    absence(h, 'leave')
    absence(h, 'recorded')
    amendment = h.workspace('Repair issued duties', base=pub)
    item, = attention(h)
    assert item['count'] == 1 and len(item['sample']) == 1
    assert item['action']['amendment_workspace_id'] == amendment['id']
    clone = next(row for row in h.detail(amendment)['shifts'] if aware(row['start']).day == 6)
    action = warning_action(h, pub, ids[2])
    assert action['shift_id'] == ids[2] != clone['id']
    assert action['amendment_shift_state'] == 'matched' and action['amendment_shift_id'] == clone['id']
    assert not [i for i in h.get('coordinator', '/api/home')['attention'] if i['key'] == 'leave_conflicts']
    assert frozen(h, pub) == before


def test_schedule_source_warnings_reuse_the_visible_duty_overlap_evaluation(h, monkeypatch):
    from apps.api.services import schedule_view
    _, _, ids = issue(h)
    absence(h, 'recorded')
    original = schedule_view.session_overlap_flags
    evaluated = []

    def flags(*args, **kwargs):
        result = original(*args, **kwargs)
        evaluated.append(result)
        return result

    monkeypatch.setattr(schedule_view, 'session_overlap_flags', flags)
    client = h.client('coordinator')
    url = '/api/schedule/sessions?start=2026-10-04&end=2026-10-11'
    response = client.get(url)
    assert response.status_code == 200
    assert len(evaluated) == 1  # One canonical absence evaluation, shared by duties and their source warning.
    body = response.json()
    flagged_ids = {s['id'] for s in evaluated[0] if any(c['code'] == 'UNAVAILABLE'
                   for c in s.get('double_booking_conflicts', []))}
    warnings = body['sources'][0]['operational']['warnings']
    assert flagged_ids == {r['shift_id'] for r in warnings} == {ids[2]}
    evaluated.clear()
    assert client.get(url, headers={'if-none-match': response.headers['etag']}).status_code == 304
    assert len(evaluated) == 1


def test_all_roles_only_receive_authorized_warnings_and_actions(h):
    _, pub, _ = issue(h)
    absence(h, 'leave')
    for role in ROLE_NAMES:
        user = 'operational-' + role
        identity(h, user, [role], person=h.seed['people'][0] if role == 'staff' else None)
        items = attention(h, user)
        # SW3-C-01 / SW3-B-06: cover is the coordinators' job; staff and reviewers read the facts on Schedule and
        # the publication, and Home's Needs you lists only what they can act on.
        team = role in ('admin', 'coordinator')
        assert bool(items) == team, role
        if items:
            item, = items
            assert bool(item['action']) == (role in ('admin', 'coordinator'))
            assert 'Private' not in json.dumps(item)
            assert {r['person_id'] for r in item['sample']} == {h.seed['people'][0]}
    identity(h, 'other-staff', ['staff'], person=h.seed['people'][1])
    assert attention(h, 'other-staff') == []
    mine = h.get('staff', '/api/publications/' + pub)
    assert mine['original_validation'] == {'valid_at_publication': True}
    assert mine['operational']['conflicting_assignments'] == 1
    assert all(r['person_id'] == h.seed['people'][0] and r['action'] is None for r in mine['operational']['warnings'])


def test_only_effective_future_heads_count(h):
    w, pub, ids = issue(h)
    amendment = h.workspace('New issued head', base=pub)
    new = h.publish(amendment)['publication_id']
    absence(h, 'leave')
    assert {r['publication_id'] for i in attention(h) for r in i['sample']} == {new}
    assert h.get('coordinator', '/api/publications/' + pub)['operational']['conflicting_assignments'] == 0
    previous = now()
    try:
        pin_clock('2026-10-12T06:00:00+00:00')
        h.clients.pop('coordinator').close()  # The clock jump also expires the old test session.
        assert attention(h) == []
    finally:
        pin_clock(previous)


def test_partial_presence_and_endpoint_touching_are_exact(h):
    w = h.workspace()
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    # Two people meet cover while the first has a planned off-cover interval.
    parts = [{'person_id': h.seed['people'][0], 'start': start, 'end': end,
              'segments': [{'start': start, 'end': '2026-10-06T09:00:00+02:00'},
                           {'start': '2026-10-06T11:00:00+02:00', 'end': end}]},
             {'person_id': h.seed['people'][1], 'start': start, 'end': end}]
    w = h.shift(w, start, end, people=parts)['workspace']
    pub = h.publish(w)['publication_id']
    absence(h, 'recorded', '2026-10-06T09:00:00+02:00', '2026-10-06T11:00:00+02:00')
    assert attention(h) == []
    absence(h, 'recorded', '2026-10-06T10:30:00+02:00', '2026-10-06T11:30:00+02:00')
    item, = attention(h)
    assert item['count'] == 1
    assert aware(item['sample'][0]['start']) == aware('2026-10-06T09:00:00Z')
    assert aware(item['sample'][0]['end']) == aware('2026-10-06T09:30:00Z')


def test_replacement_window_and_cancelled_duties_do_not_alert(h):
    from .test_schedule_overlaps import published_rota, replacement
    old = published_rota(h)
    new = h.publish(replacement(h, old))['publication_id']
    before = frozen(h, old)
    absence(h, 'recorded', '2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00')
    assert attention(h) == []  # Old Oct 9 duty belongs to the replaced partition.
    assert frozen(h, old) == before
    w = h.workspace('Cancelled issued duty', '2026-10-18', '2026-10-25')
    created = h.shift(w, '2026-10-19T08:00:00+02:00', '2026-10-19T12:00:00+02:00')
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [created['shift_id']],
        'action': 'cancel', 'reason': 'Cancelled synthetic clinic'}, revision=created['workspace']['revision'])['workspace']
    h.publish(w)
    absence(h, 'recorded', '2026-10-19T09:00:00+02:00', '2026-10-19T10:00:00+02:00')
    assert attention(h) == []


def test_home_pages_samples_and_source_tags_track_current_absence(h):
    from apps.api.auth import authenticate
    from apps.api.services import published_operational
    w, pub, ids = issue(h)
    client = h.client('coordinator')
    days = '/api/schedule/days?start=2026-10-04&end=2026-10-11'
    first = client.get(days)
    absence(h, 'recorded', '2026-10-04T09:00:00+02:00', '2026-10-06T10:00:00+02:00')
    second = client.get(days, headers={'if-none-match': first.headers['etag']})
    assert second.status_code == 200
    assert second.json()['sources'][0]['operational']['conflicting_assignments'] == 3
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies['rota_session'])
        paged = published_operational.home_attention(db, actor, page_size=1)
        normal = published_operational.home_attention(db, actor)
    assert paged == normal and paged['count'] == 3 and len(paged['sample']) == 2
    assert client.get(days, headers={'if-none-match': second.headers['etag']}).status_code == 304


@pytest.mark.parametrize('initially_absent', [False, True])
def test_current_warning_respects_issued_closure_and_retraction(h, initially_absent):
    from .test_series_overlap_api import candidate, reviewed, absence as series_absence
    from .test_series_reconciliation import materialise
    if initially_absent:
        row = series_absence(h, day='2026-10-05')
    value = candidate(h, 'Issued closure truth')
    value['definition']['close_when_all_usual_unavailable'] = True
    series = reviewed(h, value)
    w = materialise(h, series)
    if initially_absent:
        shift_id = h.detail(w)['shifts'][0]['id']
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [shift_id],
            'action': 'cancel', 'reason': 'Explicit coordinator closure'}, revision=w['revision'])['workspace']
    pub = h.publish(w)['publication_id']
    before = frozen(h, pub)
    if initially_absent:
        h.command('coordinator', 'availability.retract', {'reason': 'Recorded absence ended'}, row['id'], row['revision'])
    else:
        row = series_absence(h, day='2026-10-05')
    assert bool(attention(h)) is not initially_absent
    assert frozen(h, pub) == before
    if not initially_absent:
        h.command('coordinator', 'availability.retract', {'reason': 'Recorded absence ended'}, row['id'], row['revision'])
        assert attention(h) == []


def test_amendment_target_ignores_changed_roster_and_keeps_issued_approval(h):
    _, pub, ids = issue(h, (6,))
    before = frozen(h, pub)
    absence(h, 'recorded')
    amendment = h.workspace('Repair roster', base=pub)
    clone, = h.detail(amendment)['shifts']
    update_duty(h, amendment, clone, participants=[{'person_id': h.seed['people'][1],
        'start': clone['start'], 'end': clone['end']}])
    action = warning_action(h, pub, ids[0])
    assert action['amendment_shift_state'] == 'matched' and action['amendment_shift_id'] == clone['id']
    assert frozen(h, pub) == before


@pytest.mark.parametrize('side', ['source', 'destination', 'both'])
def test_duplicate_demands_are_ambiguous_beyond_home_page_and_person_filter(h, side):
    w = h.workspace('Duplicated issued demand')
    created = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')
    w, original = created['workspace'], created['shift_id']
    if side in ('source', 'both'):
        # The duplicate has no absent person, so Home never includes it in its warning sample.
        w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00',
                    people=[h.seed['people'][1]])['workspace']
    pub = h.publish(w)['publication_id']
    before = frozen(h, pub)
    absence(h, 'recorded')
    amendment = h.workspace('Ambiguous cloned demand', base=pub)
    if side == 'source':
        # One destination still cannot establish which original duplicate it represents.
        clone = next(row for row in h.detail(amendment)['shifts']
                     if row['participants'][0]['person_id'] == h.seed['people'][1])
        amendment = h.command('coordinator', 'shift.action', {'workspace_id': amendment['id'],
            'shift_ids': [clone['id']], 'action': 'remove', 'reason': 'Synthetic duplicate removal'},
            revision=amendment['revision'])['workspace']
    elif side == 'destination':
        amendment = h.shift(amendment, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00',
                            people=[])['workspace']
    action = warning_action(h, pub, original)
    assert action['amendment_shift_state'] == 'ambiguous' and action['amendment_shift_id'] is None
    from apps.api.auth import authenticate
    from apps.api.services.published_operational import home_attention
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, h.client('coordinator').cookies['rota_session'])
        assert home_attention(db, actor, page_size=1)['action'] == action
    assert frozen(h, pub) == before


@pytest.mark.parametrize('change', ['remove', 'cancel', 'retime', 'location', 'services', 'attributes', 'type_definition'])
def test_changed_or_missing_amendment_demand_has_no_invented_target_and_refreshes_tags(h, change):
    _, pub, ids = issue(h, (6,))
    before = frozen(h, pub)
    absence(h, 'recorded')
    amendment = h.workspace('Changed cloned demand', base=pub)
    clone, = h.detail(amendment)['shifts']
    client = h.client('coordinator')
    paths = ['/api/schedule/days?start=2026-10-04&end=2026-10-11',
             '/api/schedule/sessions?start=2026-10-04&end=2026-10-11']
    prior = [client.get(path) for path in paths]
    assert warning_action(h, pub, ids[0])['amendment_shift_state'] == 'matched'
    if change in ('remove', 'cancel'):
        h.command('coordinator', 'shift.action', {'workspace_id': amendment['id'], 'shift_ids': [clone['id']],
            'action': change, 'reason': 'Synthetic amendment change'}, revision=amendment['revision'])
    elif change == 'retime':
        start, end = (aware(clone[k]) + timedelta(hours=1) for k in ('start', 'end'))
        update_duty(h, amendment, clone, start=start.isoformat(), end=end.isoformat(), participants=[{
            'person_id': h.seed['people'][0], 'start': start.isoformat(), 'end': end.isoformat()}])
    elif change == 'location':
        update_duty(h, amendment, clone, location_id=h.seed['locations'][1])
    elif change == 'services':
        update_duty(h, amendment, clone, service_ids=[h.seed['services'][1]])
    else:
        # Canonical stored demand fixtures for fields needing separately governed catalogue setup.
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Shift, clone['id'])
            if change == 'attributes':
                row.attributes = {'synthetic_demand': 'changed'}
            else:
                row.type_snapshot = {**row.type_snapshot, 'name': 'Changed demand definition'}
            # Raw fixture writes bypass command stamps; discard disposable read projections.
            db.execute(delete(m.WorkspaceReadProjection))
    action = warning_action(h, pub, ids[0])
    assert action['amendment_workspace_id'] == amendment['id'] and action['shift_id'] == ids[0]
    assert action['amendment_shift_state'] == 'changed_or_missing' and action['amendment_shift_id'] is None
    for path, old in zip(paths, prior):
        response = client.get(path, headers={'if-none-match': old.headers['etag']})
        assert response.status_code == 200 and response.headers['etag'] != old.headers['etag']
        old_op = next(row['operational'] for row in old.json()['sources'] if row['id'] == pub)
        new_op = next(row['operational'] for row in response.json()['sources'] if row['id'] == pub)
        assert old_op['fingerprint'] != new_op['fingerprint']
    assert frozen(h, pub) == before


@pytest.mark.parametrize('unusable', ['archived', 'published', 'superseded', 'other_department', 'other_base'])
def test_only_exact_current_live_amendment_is_an_action_destination(h, unusable):
    _, pub, ids = issue(h, (6,))
    absence(h, 'recorded')
    decoy = h.workspace('Unavailable amendment', base=pub)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, decoy['id'])
        if unusable == 'archived':
            row.archived_at = now()
        elif unusable in ('published', 'superseded'):
            row.status = unusable
        elif unusable == 'other_department':
            dept = m.Department(organisation_id=h.seed['organisation_id'], name='Other synthetic department')
            db.add(dept)
            db.flush()
            row.department_id = dept.id
        else:
            row.base_publication_id = None
    action = warning_action(h, pub, ids[0])
    assert action['amendment_workspace_id'] is None
    assert action['amendment_shift_id'] is None and action['amendment_shift_state'] == 'not_created'
    current = h.workspace('Actual current amendment', base=pub)
    clone, = h.detail(current)['shifts']
    action = warning_action(h, pub, ids[0])
    assert action['amendment_workspace_id'] == current['id']
    assert action['amendment_shift_id'] == clone['id'] and action['amendment_shift_state'] == 'matched'


def test_matching_is_scoped_per_publication_and_noncoordinators_do_not_read_amendment_demand(h, monkeypatch):
    from apps.api.services import published_operational
    _, pub, ids = issue(h, (6,))
    other = h.workspace('Next issued period', '2026-10-11', '2026-10-18')
    other = h.shift(other, '2026-10-13T08:00:00+02:00', '2026-10-13T12:00:00+02:00')['workspace']
    other_pub = h.publish(other)['publication_id']
    amendment = h.workspace('Matching current base', base=pub)
    h.workspace('Other publication amendment', '2026-10-11', '2026-10-18', base=other_pub)
    absence(h, 'recorded')
    clone, = h.detail(amendment)['shifts']
    assert warning_action(h, pub, ids[0])['amendment_shift_id'] == clone['id']
    # Staff and reviewers retain facts without action or amendment-session disclosure/work.
    def forbidden(*args, **kwargs):
        raise AssertionError('No amendment demand read for a viewer without coordinator permission')
    monkeypatch.setattr(published_operational, 'shift_records', forbidden)
    for role in ('staff', 'approver', 'auditor'):
        assert attention(h, role) == []  # SW3-B-06: nothing they can act on, so no Needs you item at all


@pytest.mark.parametrize('status', ['draft', 'submitted', 'approved'])
def test_current_amendment_selection_preserves_oldest_live_owner(h, status):
    _, pub, ids = issue(h, (6,))
    absence(h, 'recorded')
    chosen = h.workspace('Selected live amendment', base=pub)
    later = h.workspace('Later live amendment', base=pub)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, chosen['id']).status = status
        db.get(m.Workspace, chosen['id']).created_at = now()
        db.get(m.Workspace, later['id']).created_at = now() + timedelta(seconds=1)
    clone, = h.detail(chosen)['shifts']
    action = warning_action(h, pub, ids[0])
    assert action['amendment_workspace_id'] == chosen['id']
    assert action['amendment_shift_id'] == clone['id'] and action['amendment_shift_state'] == 'matched'


def test_amendment_matching_batches_sql_and_visits_each_relevant_demand_once(h, monkeypatch):
    from apps.api import snapshots
    from apps.api.services import published_operational
    _, pub, _ = issue(h, (4, 5, 6, 7, 8, 9, 10))
    amendment = h.workspace('Batch matching', base=pub)
    engine = h.app.state.engine
    with transaction(engine) as db:
        publication = db.get(m.Publication, pub)
        rows = [{**row, 'publication_id': pub} for row in snapshots.workspace_shifts(db, publication.workspace_id)]
        key = snapshots.session_key
        visited, sql = [], []
        def demand(row):
            visited.append(row['id'])
            return key(row)
        def statement(conn, cursor, text, parameters, *args):
            sql.append((text, parameters))
        monkeypatch.setattr(snapshots, 'session_key', demand)
        event.listen(engine, 'before_cursor_execute', statement)
        measurements = []
        try:
            for size in (1, len(rows)):
                visited.clear()
                sql.clear()
                result = published_operational.amendment_targets(db, {pub: publication}, {pub: amendment['id']}, rows[:size])
                assert len(result) == size and all(state == 'matched' for target, state in result.values())
                measurements.append({'issued_demands': size, 'demand_key_calls': len(visited), 'sql_statements': len(sql)})
                assert len(visited) == 2 * size
                assert not any('assignments' in text or 'publications' in text or 'snapshot' in text.replace('type_snapshot', '') for text, _ in sql)
                assert all(text.lstrip().upper().startswith('SELECT') for text, _ in sql)
        finally:
            event.remove(engine, 'before_cursor_execute', statement)
        assert measurements[0]['sql_statements'] == measurements[1]['sql_statements'] == 2
        print('Amendment deterministic work: ' + json.dumps(measurements))
        if engine.dialect.name == 'sqlite':
            plan = list(db.connection().exec_driver_sql('EXPLAIN QUERY PLAN ' + sql[0][0], sql[0][1]))
            assert not any('SCAN shifts' in row[-1] for row in plan)
            print('Amendment demand query plan: ' + json.dumps([row[-1] for row in plan]))


def test_shared_mapping_keeps_score_baseline_duplicate_and_inactive_semantics():
    from apps.api.snapshots import mapped_score_baseline
    old = {'id': 'issued', 'assignment_type_id': 'type', 'type_revision': 1, 'type_snapshot': {},
        'location_id': 'place', 'attributes': {}, 'cancelled': False, 'service_ids': [],
        'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
        'participants': [{'person_id': 'person', 'team_lead': True, 'overtime': False}]}
    clone = {**old, 'id': 'clone', 'participants': []}
    duplicate = {**old, 'id': 'duplicate'}
    details = {}
    assert mapped_score_baseline([clone], [old, duplicate], details) is None
    assert details == {'state': 'unavailable', 'matched_sessions': 0, 'unmatched_sessions': 0, 'ambiguous_sessions': 2}
    assert mapped_score_baseline([], [old, duplicate], details) is None
    assert details == {'state': 'unavailable', 'matched_sessions': 0, 'unmatched_sessions': 2, 'ambiguous_sessions': 0}
    assert mapped_score_baseline([clone], [old, {**duplicate, 'closed': True}], details) == {('clone', 'person'): (True, False)}
    assert details == {'state': 'available', 'matched_sessions': 1, 'unmatched_sessions': 0, 'ambiguous_sessions': 0}
    assert mapped_score_baseline([{**clone, 'cancelled': True}], [old], details) is None
    assert details['unmatched_sessions'] == 1 and details['ambiguous_sessions'] == 0
    assert mapped_score_baseline([clone], None, details) is None


def test_publication_cover_clips_absences_and_keeps_only_rules_the_comparison_reads():
    from datetime import date
    from apps.api.snapshots import COVER_CATALOGUE_KEYS, _publication_cover
    from packages.domain.validation import restricted_intervals

    start, end = aware('2026-10-04T01:00:00Z'), aware('2026-10-04T03:00:00Z')
    shift = {'id': 'duty', 'start': start, 'end': end, 'type_snapshot': {'definition': {}},
             'location_id': 'place', 'assignment_type_id': 'type', 'service_ids': [],
             'participants': [{'person_id': 'person', 'start': start, 'end': end}]}
    restriction = {'id': 'restriction', 'department_id': 'department', 'status': 'active',
                   'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {
                       'kind': 'restriction', 'weekdays': [5], 'start_time': '22:00', 'end_time': '04:00',
                       'leave_buffer_days': 2}}}
    rest = {**restriction, 'id': 'rest', 'definition': {'scope': {}, 'rule': {'kind': 'minimum_rest'}}}
    other_duty = {**restriction, 'id': 'other-duty', 'definition': {
        **restriction['definition'], 'scope': {'assignment_type_id': 'other-type'}}}
    other_department = {**restriction, 'id': 'other-department', 'department_id': 'other-department'}
    data = {**{key: {} for key in COVER_CATALOGUE_KEYS}, 'memberships': [], 'grants': [], 'rotations': [],
            'programme_memberships': [], 'exceptions': [], 'organisation': {'timezone': 'UTC'},
            'people': {'person': {'id': 'person', 'active': True}}, 'shifts': [shift],
            '_active_policies': [restriction, rest, other_duty, other_department],
            'availability': [{'id': ident, 'person_id': 'person', 'kind': kind, 'start': a, 'end': b}
                for ident, kind, a, b in (
                    ('overnight-buffer', 'approved_leave', '2026-10-01T10:00:00Z', '2026-10-01T11:00:00Z'),
                    ('forward-buffer', 'recorded_leave', '2026-10-12T10:00:00Z', '2026-10-12T11:00:00Z'),
                    ('outside-buffer', 'recorded_leave', '2026-09-28T10:00:00Z', '2026-09-28T11:00:00Z'),
                    ('outside-rota', 'actual_absence', '2026-10-02T10:00:00Z', '2026-10-02T11:00:00Z'),
                    ('clipped', 'actual_absence', '2026-09-29T11:00:00Z', '2026-10-04T00:30:00Z'))]}

    cover = _publication_cover(data, 'department', [shift], {'person'}, date(2026, 10, 4), date(2026, 10, 11), 'UTC')
    assert [p['id'] for p in cover['policies']] == ['restriction']
    assert cover['availability'] == [
        {'id': 'overnight-buffer', 'person_id': 'person', 'leave_buffer': True,
         'start': aware('2026-10-01T10:00:00Z'), 'end': aware('2026-10-01T11:00:00Z')},
        {'id': 'forward-buffer', 'person_id': 'person', 'leave_buffer': True,
         'start': aware('2026-10-12T10:00:00Z'), 'end': aware('2026-10-12T11:00:00Z')},
        {'id': 'clipped', 'person_id': 'person', 'leave_buffer': False,
         'start': aware('2026-10-04T00:00:00Z'), 'end': aware('2026-10-04T00:30:00Z')},
    ]
    assert restricted_intervals({**data, **cover}, cover['policies'][0], start, end, 'person') == [(start, end)]


def test_published_cover_line_compares_json_and_typed_instants_identically():
    from apps.api.services.published_changes import _changed_cover_lines
    from packages.domain.serialization import json_value

    stamp = aware('2026-10-04T08:00:00+02:00')
    policy = {'department_id': 'department', '_protected_interval': {'start': stamp},
              'definition': {'scope': {'conditions': [{'instant': stamp}]},
                             'severity': 'mandatory', 'rule': {'kind': 'restriction'}}}
    current, issued = {'policies': [policy]}, {'policies': [json_value(policy)]}
    assert _changed_cover_lines(current, issued, 'department') == []

    different = {**policy, '_protected_interval': {'start': stamp + timedelta(hours=1)}}
    assert len(_changed_cover_lines({'policies': [different]}, issued, 'department')) == 2


def test_amendment_rechecks_unchanged_duties_when_frozen_cover_is_incomplete(h, monkeypatch):
    from apps.api.services import planning
    from apps.api.services.published_changes import validation_scope
    from apps.api.snapshots import domain_snapshot

    build_snapshot = planning.publication_snapshot

    def incomplete_snapshot(*args, **kwargs):
        snapshot = build_snapshot(*args, **kwargs)
        del snapshot['fairness_qualification']['cover']['availability']
        snapshot['availability_revision'] = None
        return snapshot

    monkeypatch.setattr(planning, 'publication_snapshot', incomplete_snapshot)
    _, pub, _ = issue(h, days=(4, 6))
    amendment = h.workspace(base=pub)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, amendment['id'])
        data = domain_snapshot(db, workspace)
        assert validation_scope(db, workspace, data)
        assert data['_published_session_checks'] == {sh['id'] for sh in data['shifts'] if sh['workspace_id'] == workspace.id}


def test_published_cover_compares_only_rules_reaching_duties_on_each_side():
    from apps.api.services.published_changes import _changed_cover_lines

    duty = {'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z', 'location_id': 'room',
            'assignment_type_id': 'type', 'service_ids': ['clinic']}
    later = {**duty, 'start': '2026-10-06T08:00:00Z', 'end': '2026-10-06T12:00:00Z', 'service_ids': ['other']}

    def policy(ident, scope, **dates):
        return {'id': ident, 'department_id': 'department', 'status': 'active', **dates,
                'definition': {'scope': scope, 'rule': {'kind': 'minimum_cover', 'minimum': 1}}}

    moved = policy('newly-reached', {'location_id': 'new-parent', 'person_ids': ['unassigned']})
    removed = policy('no-longer-reached', {'location_id': 'old-parent'})
    wrong_duty = policy('different-clinic', {'service_id': 'unrelated'})
    wrong_date = policy('wrong-date-for-clinic', {'service_id': 'clinic'}, starts_on='2026-10-06')
    previous = {'organisation': {'timezone': 'UTC'}, 'locations': {'room': {'parent_id': 'old-parent'}},
                'policies': [moved, removed, wrong_duty]}
    current = {**previous, 'locations': {'room': {'parent_id': 'new-parent'}},
               'policies': [moved, removed, wrong_date]}

    lines = _changed_cover_lines(current, previous, 'department', shifts=[duty, later])

    assert [(context is current, row['id']) for context, row in lines] == [
        (False, 'no-longer-reached'), (True, 'newly-reached')]


def test_publication_cover_clips_commitments_and_exception_dates_at_overnight_edge():
    from datetime import date
    from apps.api.snapshots import COVER_CATALOGUE_KEYS, _publication_cover
    from packages.domain.validation import exception_for, qualified_supervisor

    person = {'person_id': 'person', 'participation': 'supervisor',
              'start': '2026-10-10T22:00:00Z', 'end': '2026-10-11T02:00:00Z'}
    duty = {'id': 'duty', 'start': person['start'], 'end': person['end'],
            'type_snapshot': {'definition': {}}, 'participants': [person]}

    def commitment(ident, start, end):
        return {**duty, 'id': ident, 'start': start, 'end': end,
                'participants': [{**person, 'start': start, 'end': end}]}

    def exception(ident, start, end, **fields):
        return {'id': ident, 'policy_id': 'rule', 'policy_revision': 1, 'status': 'approved',
                'department_id': 'department', 'person_id': 'person', 'starts_on': start, 'ends_on': end, **fields}

    data = {**{key: {} for key in COVER_CATALOGUE_KEYS}, 'memberships': [], 'grants': [], 'rotations': [],
            'programme_memberships': [], 'availability': [], '_active_policies': [],
            'organisation': {'timezone': 'UTC'}, 'people': {'person': {'id': 'person', 'active': True}},
            'shifts': [duty,
                commitment('before', '2026-10-03T22:00:00Z', '2026-10-04T00:00:00Z'),
                commitment('crosses-start', '2026-10-03T22:00:00Z', '2026-10-04T02:00:00Z'),
                commitment('crosses-end', '2026-10-11T01:00:00Z', '2026-10-11T05:00:00Z'),
                commitment('after', '2026-10-11T02:00:00Z', '2026-10-11T05:00:00Z')],
            'exceptions': [exception('before', '2026-10-01', '2026-10-04'),
                           exception('crosses-start', '2026-10-01', '2026-10-05'),
                           exception('crosses-end', '2026-10-11', '2026-10-14'),
                           exception('after', '2026-10-12', '2026-10-14'),
                           exception('other-department', '2026-10-11', '2026-10-12', department_id='other'),
                           exception('other-person', '2026-10-11', '2026-10-12', person_id='other'),
                           exception('proposed', '2026-10-11', '2026-10-12', status='proposed')]}
    cover = _publication_cover(data, 'department', [duty], {'person'}, date(2026, 10, 4), date(2026, 10, 11), 'UTC')

    assert cover['commitments']['person'] == [
        ('duty', aware(duty['start']), aware(duty['end'])),
        ('crosses-start', aware('2026-10-04T00:00:00Z'), aware('2026-10-04T02:00:00Z')),
        ('crosses-end', aware('2026-10-11T01:00:00Z'), aware(duty['end'])),
    ]
    assert [(row['id'], row['starts_on'], row['ends_on']) for row in cover['exceptions']] == [
        ('crosses-start', '2026-10-04', '2026-10-05'), ('crosses-end', '2026-10-11', '2026-10-12')]
    start, end = aware('2026-10-11T01:00:00Z'), aware(duty['end'])
    issued = {**data, **cover, '_supervision_commitments': cover['commitments']}
    rule = {'id': 'rule', 'revision': 1, 'definition': {'exception_allowed': True, 'rule': {'kind': 'max_duties'}}}
    for context in (data, issued):
        assert qualified_supervisor(context, duty, person, aware(duty['start']), start, definition={})
        assert not qualified_supervisor(context, duty, person, start, end, definition={})
        assert exception_for(context, rule, 'person', start, end)['id'] == 'crosses-end'


def test_publication_cover_reads_legacy_duty_without_a_type_definition():
    from datetime import date
    from apps.api.snapshots import COVER_CATALOGUE_KEYS, _publication_cover

    duty = {'id': 'duty', 'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z',
            'type_snapshot': {}, 'participants': []}
    data = {**{key: {} for key in COVER_CATALOGUE_KEYS}, 'memberships': [], 'grants': [], 'rotations': [],
            'programme_memberships': [], 'availability': [], 'exceptions': [], '_active_policies': [],
            'organisation': {'timezone': 'UTC'}, 'people': {}, 'shifts': [duty]}

    cover = _publication_cover(data, 'department', [duty], set(), date(2026, 10, 4), date(2026, 10, 11), 'UTC')

    assert all(not cover[key] for key in COVER_CATALOGUE_KEYS)
