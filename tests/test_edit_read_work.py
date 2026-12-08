"""The reads after a hand edit skip work their answers never use, with byte-identical answers (issue 1227).

At department scale, each read runs twice from the same stored state: once as the complete computation (the Fix list
rebuilt for review items, the stored check converted into the workspace record, and lead context's own input
manifest) and once as served. Bodies must match byte for byte for every reader role.
"""
from contextlib import contextmanager
from dataclasses import replace

import pytest
from sqlalchemy import delete, insert, select

from apps.api import main as api_main
from apps.api import models as m
from apps.api import serialization
from apps.api.db import transaction
from apps.api.main import create_app
from apps.api.services import acknowledged_gaps, leadership as lead_service, planning
from apps.api.snapshots import fingerprints
from packages.domain import input_manifest
from scripts.golden_department import load_department, seed_department
from .test_published_changes import change, issued


ROLES = ('coordinator', 'approver', 'staff')


def complete_review_items(workspace, *, current=None):
    """Review items as computed before this change: the Fix list is always rebuilt."""
    current = current if current is not None else acknowledged_gaps.rota_summary(
        workspace.validation, accepted_issues=workspace.accepted_issues or [])['fix_list']
    active = {c['id'] for c in current['causes'] if c['acknowledgement']}
    return acknowledged_gaps.adjustment_review_items(workspace) + [
        {'id': row['cause_id'], 'kind': 'acknowledged_gap', 'reason': row['reason'], 'source': row}
        for row in acknowledged_gaps.audit_rows(workspace) if row['cause_id'] in active]


def test_reads_after_edit_and_undo_match_the_complete_computation(scale_harness, monkeypatch):
    h = scale_harness()
    # About 400 seed commands in one window: the command rate limit has its own tests (test_rate_limits.py).
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, rate_commands_per_minute=10_000)
    h.app, h.clients = create_app(h.settings), {}
    zone = h.get('coordinator', '/api/me')['organisation']['timezone']
    spec = load_department('department', zone)
    receipt = seed_department(spec, h.command, h.get, h.committed)
    wid, ids = receipt['workspace']['id'], receipt['ids']
    # A live worker: the edit and its Undo defer the whole-rota check, as on a running install.
    monkeypatch.setattr(planning, 'background_checks_available', lambda db: True)
    engine = h.app.state.engine

    counts = {'fix_list': 0, 'record_check': 0, 'manifest': 0}

    def counted(key, function):
        def call(*args, **kwargs):
            counts[key] += 1
            return function(*args, **kwargs)
        return call
    monkeypatch.setattr(acknowledged_gaps, 'rota_summary', counted('fix_list', acknowledged_gaps.rota_summary))
    real_normalized = serialization.normalized_check

    def record_check(check):
        counts['record_check'] += check is not None
        return real_normalized(check)
    monkeypatch.setattr(serialization, 'normalized_check', record_check)
    monkeypatch.setattr(input_manifest, 'manifest', counted('manifest', input_manifest.manifest))

    @contextmanager
    def complete():
        """Run the earlier computation for one request."""
        with monkeypatch.context() as patch:
            patch.setattr(acknowledged_gaps, 'review_items', complete_review_items)
            patch.setattr(api_main, 'record', lambda row, exclude=(), *, replaced=(): serialization.record(row, exclude))
            patch.setattr(lead_service, 'fingerprints', lambda *args, **kwargs: {})
            yield

    P = m.WorkspaceReadProjection

    def stored():
        with transaction(engine) as db:
            return [dict(row._mapping) for row in db.execute(select(P.__table__).where(P.workspace_id == wid))]

    def restore(rows):
        with transaction(engine, write=True) as db:
            db.execute(delete(P).where(P.workspace_id == wid))
            if rows:
                db.execute(insert(P.__table__), rows)

    def both(state, call):
        """The complete and served answers from the same stored state, and the served request's work."""
        restore(state)
        with complete():
            expected = call()
        restore(state)
        counts.update(dict.fromkeys(counts, 0))
        served = call()
        if expected.status_code >= 400:
            # A refusal carries its request's own correlation id; everything else must match.
            def refusal(response):
                return response.status_code, {**response.json(), 'correlation_id': None}
            assert refusal(served) == refusal(expected)
        else:
            assert (served.status_code, served.content) == (expected.status_code, expected.content)
        return served, dict(counts)

    detail = h.detail(wid)
    rev = detail['workspace']['revision']
    series = {ids[key]: key for key in spec['series']}
    open_clinics = [row for row in detail['shifts'] if not row['participants']
                    and series.get(row.get('series_id'), '').startswith('clinic-')]
    night = next(row for row in detail['shifts'] if series.get(row.get('series_id')) == 'daily-night')
    candidates = [ids[key] for key in list(spec['people'])[:12]]

    def lead(role, shift):
        return lambda: h.client(role).post(f'/api/workspaces/{wid}/lead-context', json=lead_body(shift, candidates))

    def read(role):
        return lambda: h.client(role).get(f'/api/workspaces/{wid}')

    def check_reads(edited):
        """Every reader's whole-draft read and lead context, cold after the write and warm after the read."""
        after_write = stored()
        ordinary = next(row for row in h.detail(wid)['shifts'] if row['id'] == edited['id'])
        restore(after_write)
        _, cold = both(after_write, lead('coordinator', ordinary))
        assert cold['manifest'] == 1, 'no stored currency yet: lead context computes the fingerprint itself'
        for role in ROLES:
            response, work = both(after_write, read(role))
            if role == 'coordinator':
                assert response.status_code == 200
                assert response.json()['workspace']['validation'].get('display_pending'), 'the whole-rota check is deferred'
                assert work['fix_list'] == 0, 'no acknowledgement: review items never rebuild the Fix list'
                assert work['record_check'] == 0, 'the stored check is not converted only to be replaced'
        restore(after_write)
        h.client('coordinator').get(f'/api/workspaces/{wid}')
        after_read = stored()
        for role in ROLES:
            for shift in (ordinary, night):
                response, work = both(after_read, lead(role, shift))
                if response.status_code == 200:
                    assert work['manifest'] == 0, 'the read stored the current fingerprint; no input manifest is built'
        # Inputs that follow the clock never use stored currency.
        with monkeypatch.context() as patch:
            patch.setattr(lead_service, 'clock_projected_inputs', lambda db, workspace: True)
            _, work = both(after_read, lead('coordinator', night))
            assert work['manifest'] == 1
        restore(after_read)

    with transaction(engine) as db:
        assert not acknowledged_gaps.audit_rows(db.get(m.Workspace, wid))
    shift = open_clinics[7]
    options = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': wid, 'shift_id': shift['id'], 'expected_revision': rev}).json()
    person = next(row for row in options['candidates'] if row.get('status') == 'ok')
    saved = h.command('coordinator', 'shift.update', {
        'workspace_id': wid, 'shift_id': shift['id'], 'assignment_type_id': shift['assignment_type_id'],
        'location_id': shift['location_id'], 'service_ids': shift['service_ids'], 'start': shift['start'],
        'end': shift['end'], 'attributes': shift.get('attributes') or {}, 'participants': [{
            'person_id': person['person_id'], 'start': shift['start'], 'end': shift['end'], 'fixed': False,
            'participation': 'staff', 'overtime': False, 'supervisor_person_id': None, 'team_lead': False,
            'segments': []}]}, revision=rev, hydrate_validation=False,
        # The planner's choice (candidates.ts assignFingerprint): the assignment stamp when the rota offers one.
        expected_fingerprint=person.get('assignment_stamp') or options.get('assignment_stamp')
        or options['source_fingerprint'])
    assert saved['workspace']['revision'] == rev + 1
    check_reads(shift)
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Synthetic undo'}, target=wid,
                       revision=saved['workspace']['revision'], hydrate_validation=False)
    assert undone['workspace']['revision'] == rev + 2
    check_reads(shift)


def lead_body(shift, person_ids):
    participants = [{key: p[key] for key in ('person_id', 'start', 'end', 'fixed', 'participation', 'overtime',
                                             'supervisor_person_id', 'team_lead', 'segments') if key in p}
                    for p in shift['participants']]
    return {'shift_id': shift['id'], 'person_ids': person_ids, 'shift': {
        'assignment_type_id': shift['assignment_type_id'], 'location_id': shift['location_id'],
        'service_ids': shift['service_ids'], 'start': shift['start'], 'end': shift['end'],
        'attributes': shift.get('attributes') or {}, 'participants': participants}}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('state', ['draft', 'submitted', 'approved', 'amendment'])
def test_lead_context_with_a_stored_fingerprint_matches_the_full_computation(h, state, monkeypatch):
    """Every rota state, amendments included: the stored fingerprint is the one the full snapshot computes."""
    if state == 'amendment':
        publication, shifts = issued(h)
        w = change(h, publication, shifts[0])['workspace']
    else:
        w = h.shift(h.workspace())['workspace']
        if state in ('submitted', 'approved'):
            w = h.lifecycle(w, 'submit')['workspace']
        if state == 'approved':
            w = h.command('approver', 'workspace.approve', {'note': 'Synthetic approval'}, w['id'], w['revision'])['workspace']
    shift = h.detail(w['id'])['shifts'][0]
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        assert workspace.status == ('draft' if state == 'amendment' else state)
        assert bool(workspace.base_publication_id) == (state == 'amendment')
        # Store the revision-keyed fingerprint as the rota read does, whether or not the stored check is current.
        stored = fingerprints(db, [workspace], checks={workspace.id: {}})[workspace.id]
    P = m.WorkspaceReadProjection
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(P.value).where(P.workspace_id == w['id'], P.kind == 'fingerprint')) == stored

    built = []
    monkeypatch.setattr(input_manifest, 'manifest',
                        lambda *args, real=input_manifest.manifest, **kwargs: built.append(1) or real(*args, **kwargs))
    body = lead_body(shift, h.seed['people'][:3])
    for role in ('coordinator', 'approver'):
        def ask():
            return h.client(role).post(f"/api/workspaces/{w['id']}/lead-context", json=body)
        with monkeypatch.context() as patch:
            patch.setattr(lead_service, 'fingerprints', lambda *args, **kwargs: {})
            expected = ask()
        built.clear()
        served = ask()
        assert expected.status_code == 200, expected.text
        assert (served.status_code, served.content) == (expected.status_code, expected.content)
        assert not built, 'the stored fingerprint replaces the input manifest'
