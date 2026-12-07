"""Read-route authorization and payload boundaries on the registered application."""
from contextlib import closing
from datetime import date, timedelta
import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, insert, select
from starlette.routing import Match, Mount, Route, WebSocketRoute

from apps.api import main, models as m
from apps.api.db import transaction
from apps.api.services.agent_oauth import AUTHORIZE, RESOURCE_METADATA, SERVER_METADATA
from packages.contracts.agent_access import AGENT_PATH
from packages.contracts import schemas as s
from packages.domain.time import local_midnight
from .conftest import TEST_PASSWORD
from .governance_support import identity
from .test_organisation_isolation import OTHER, create_sibling_department
from .test_organisation_isolation import tenants  # noqa: F401 (the populated tenant harness)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)
from .test_staff_wishes import wish


START, END = '2026-10-04', '2026-10-11'
PERIOD = {'start': START, 'end': END}
MISSING_ID = '00000000-0000-4000-8000-000000000001'
MISSING_TOKEN = 'unused-synthetic-link-with-a-valid-length'
SHELL = b'<!doctype html><title>Synthetic shell</title>'
SCRIPT = b'/* synthetic script */'

QUERY_SAMPLES = {
    '/auth/oidc/departments': {'continuation': MISSING_TOKEN},
    '/api/time/resolve': {'local': START + 'T12:00'},
    **dict.fromkeys((
        '/api/availability', '/api/calendar', '/api/schedule/days', '/api/schedule/sessions', '/api/home/rotas',
        '/api/date-sets/resolved', '/api/timeline', '/api/rotation-board', '/api/people/{person_id}/timeline',
        '/api/people/{person_id}/rotations', '/api/people/{person_id}/availability',
    ), PERIOD),
    **dict.fromkeys(('/api/events/occurrences', '/api/requests/overtime-eligibility', '/api/schedule/overlaps'),
                    {'starts_on': START, 'ends_on': END}),
    '/api/events': {'once': 'true'},
    '/api/email/microsoft/callback': {'state': MISSING_TOKEN},
    '/api/workspaces/{workspace_id}/parts': {**PERIOD, 'part': 'shifts'},
    '/api/table-views': {'table': 'people'},
    '/api/search/references': {'collection': 'people', 'kind': 'people', 'q': 'synthetic'},
    '/api/bulk/rows': {'query': json.dumps({'selection': {'collection': 'people'}, 'limit': 1})},
}

PUBLIC_SHELLS = dict.fromkeys(('/', '/n/{token}', '/invite/{token}', '/reset/{token}'), SHELL)
PUBLIC_MANIFESTS = {'/assets/manifest.webmanifest', '/api/pwa/manifest.webmanifest'}
PUBLIC_PNGS = {'/api/pwa/icons/{artifact_id}.png', '/api/pwa/apple-touch-icon.png'}


def refused(response, status, code, message=None, *, case):
    assert response.status_code == status, (case, response.status_code)
    value = response.json()
    assert set(value) == {'error', 'correlation_id'}, case
    assert set(value['error']) == {'code', 'message', 'details'}, case
    assert value['error']['code'] == code and value['error']['details'] is None, case
    if message is not None:
        assert value['error']['message'] == message, case


@pytest.mark.timeout(60)
def test_every_registered_get_has_a_public_contract_or_requires_sign_in(h, tmp_path, monkeypatch):
    # Keep the production mount and handlers in the sweep even when the test shard has no frontend build.
    assets = tmp_path / 'assets'
    assets.mkdir()
    (assets / 'sample.js').write_bytes(SCRIPT)
    (tmp_path / 'index.html').write_bytes(SHELL)
    (tmp_path / 'sw.js').write_bytes(SCRIPT)
    monkeypatch.setattr(main, 'WEB', tmp_path)
    monkeypatch.delenv('ROTA_BUILD_COMMIT', raising=False)
    app = main.create_app(h.settings, engine=h.app.state.engine)

    workspace = h.shift(h.workspace())['workspace']
    shift = h.detail(workspace)['shifts'][0]['id']
    other = h.workspace('Synthetic comparison draft')['id']
    person = h.seed['people'][0]
    samples = {
        **dict.fromkeys(('batch_id', 'consent_id', 'content_id', 'conversion_id', 'entry_id', 'event_id', 'exception_id',
                         'image_id', 'import_id', 'job_id', 'notification_id', 'occurrence_id', 'policy_id',
                         'publication_id', 'report_id', 'request_id', 'result_id', 'sequence_id', 'series_id', 'swap_id'),
                        MISSING_ID),
        'catalogue_id': 'people_per_session', 'kind': 'services', 'object_id': h.seed['services'][0],
        'operation_key': MISSING_ID, 'person_id': person, 'shift_id': shift,
        'token': MISSING_TOKEN, 'workspace_id': workspace['id'],
    }
    queries = {**QUERY_SAMPLES, '/api/workspaces/{workspace_id}/compare': {'other_id': other},
               '/api/fairness/sessions': {'person_id': person}, '/api/policies/applies': {'person_id': person},
               '/api/benchmark': {'workspace': workspace['id']}}
    public_errors = {
        '/auth/start': ('OIDC_UNCONFIGURED', 'Institutional sign-in is not available'),
        '/auth/oidc/departments': ('OIDC_UNCONFIGURED', 'Institutional sign-in is not available'),
        '/api/account-links/{token}': ('LINK_INVALID', None),
        '/api/branding/images/{image_id}': ('NOT_FOUND', 'Branding image not found'),
        '/calendar/{token}.ics': ('NOT_FOUND', 'Calendar not found'),
        **dict.fromkeys((SERVER_METADATA, RESOURCE_METADATA, RESOURCE_METADATA + AGENT_PATH, AUTHORIZE,
                         '/api/agent-consents/{consent_id}'), ('NOT_FOUND', 'Agent access is unavailable')),
    }
    contracts = {'/auth/config': s.AuthConfig, '/api/branding': s.BrandingPublic}
    mounts = {'/assets': '/assets/sample.js'}
    assert all(isinstance(route, (Mount, Route, WebSocketRoute)) for route in app.routes), 'Unclassified router'
    assert {route.path for route in app.routes if isinstance(route, Mount)} == mounts.keys()
    routes = [route for route in app.routes if isinstance(route, Mount)
              or (isinstance(route, Route) and (route.methods is None or 'GET' in route.methods))]
    registered = {route.path for route in routes}
    assert len(routes) == len(registered), 'Duplicate GET registrations can shadow a route'
    assert (queries.keys() | public_errors.keys() | contracts.keys() | mounts.keys() | PUBLIC_SHELLS.keys()
            | PUBLIC_PNGS | PUBLIC_MANIFESTS | {'/sw.js', '/health/live', '/health/ready', '/health/service',
                                              '/auth/callback'}) <= registered

    with TestClient(app, base_url=h.settings.public_origin, follow_redirects=False) as client:
        # The health contract can be checked with a warm application and without a running worker.
        for route in routes:
            template = route.path
            path = mounts[template] if isinstance(route, Mount) else template.format_map(samples)
            scope = {'type': 'http', 'method': 'GET', 'path': path, 'root_path': ''}
            assert next(r for r in routes if r.matches(scope)[0] is Match.FULL) is route, template
            response = client.get(path, params=queries.get(template))
            if template in public_errors:
                code, message = public_errors[template]
                refused(response, 404, code, message, case=template)
            elif template in contracts:
                assert response.status_code == 200 and set(response.json()) == set(contracts[template].model_fields), template
                contracts[template].model_validate(response.json())
            elif template in PUBLIC_MANIFESTS:
                assert response.status_code == 200 and response.headers['content-type'] == 'application/manifest+json'
                value = response.json()
                manifest = s.PwaManifest.model_validate(value)
                assert set(value) == set(s.PwaManifest.model_fields)
                assert manifest.id == manifest.start_url == manifest.scope == '/'
                for icon in value['icons']:
                    assert set(icon) == set(s.PwaIcon.model_fields)
                    assert icon['src'].startswith('/api/pwa/icons/') and icon['src'].endswith('.png')
                samples['artifact_id'] = manifest.icons[0].src.rsplit('/', 1)[1].removesuffix('.png')
            elif template in PUBLIC_PNGS:
                assert response.status_code == 200 and response.headers['content-type'] == 'image/png'
                assert response.content.startswith(b'\x89PNG\r\n\x1a\n')
            elif template in PUBLIC_SHELLS:
                assert response.status_code == 200 and response.content == PUBLIC_SHELLS[template], template
            elif template in {'/assets', '/sw.js'}:
                assert response.status_code == 200 and response.content == SCRIPT, template
            elif template == '/health/live':
                assert response.status_code == 200 and response.json() == {
                    'status': 'alive', 'version': main.__version__, 'release': main.__version__,
                }
                with monkeypatch.context() as build_env:
                    build_env.setenv('ROTA_BUILD_COMMIT', '0123456789abcdef')
                    build_env.setenv('ROTA_IMAGE_DIGEST', 'sha256:' + 'ab' * 32)
                    response = client.get(path)
                assert response.status_code == 200 and response.json() == {
                    'status': 'alive', 'version': main.__version__, 'release': main.__version__ + '+0123456',
                }
            elif template == '/health/ready':
                assert response.status_code == 200 and response.json() == {'status': 'ready'}
            elif template == '/health/service':
                assert response.status_code == 503 and response.json() == {'status': 'unavailable'}
            elif template == '/auth/callback':
                assert response.status_code == 303 and response.headers['location'] == '/?signin_error=expired'
                assert not response.content and 'rota_session' not in response.cookies
            else:
                refused(response, 401, 'AUTH_REQUIRED', 'Sign in to continue', case=template)


PLANNERS = {'admin', 'coordinator', 'approver', 'auditor', 'programme_lead'}
TEAM_REQUESTS = {'admin', 'coordinator', 'approver'}
LEAVE_NOTE = 'Synthetic local leave note'
OTHER_NOTE = 'Synthetic sibling leave note'
WISH_REASON = 'Synthetic competing preference evidence'


def recorded_leave(h, role, person, date, note):
    return h.command(role, 'availability.record', {
        'person_id': person, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': date + 'T00:00:00+02:00', 'end': date + 'T18:00:00+02:00', 'private_reason': note,
    })['record']


def notice(h, role, label):
    return h.configure('department_content', {'name': label, 'description': label, 'starts_on': '2020-01-01',
        'audience': {'everyone': True}, 'notify': False}, role=role)['record']


@pytest.fixture(params=['h', pytest.param('runtime', marks=pytest.mark.postgres)])
def scope_data(request):
    h = request.getfixturevalue(request.param)
    person, peer = h.seed['people'][:2]
    identity(h, 'programme_lead', ['programme_lead'], person=person)
    member_id = identity(h, 'sweep_nonmember', ['staff'], person=peer)
    nonmember = h.client('sweep_nonmember')
    assert nonmember.get('/api/me').json()['identity_id'] == member_id

    sibling = create_sibling_department(h)
    identity(h, 'sweep_sibling_coordinator', ['coordinator'], department=sibling['id'])
    identity(h, 'sweep_sibling_staff', ['staff'], person=person, department=sibling['id'])
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == member_id)).revoked = True
        db.get(m.Department, h.seed['department_id']).leave_reason_display = 'details'
        db.get(m.Department, sibling['id']).leave_reason_display = 'details'

    workspace = h.shift(h.workspace('Synthetic local rota'), people=[person])['workspace']
    publication_id = h.publish(workspace)['publication_id']
    other_workspace = h.command('sweep_sibling_coordinator', 'workspace.create', {
        'name': 'Synthetic sibling rota', 'starts_on': START, 'ends_on': END,
    })['workspace']
    draft = h.workspace('Synthetic job draft', start='2026-10-18', end='2026-10-25')
    draft = h.shift(draft, start='2026-10-18T08:00:00+02:00', end='2026-10-18T12:00:00+02:00')['workspace']
    job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': draft['id']},
                    revision=draft['revision'])['job']

    own_wish = wish(h, '2026-10-12')['wish']
    peer_wish = wish(h, '2026-10-13', role='coordinator', person=peer)['wish']
    other_wish = wish(h, '2026-10-12', role='sweep_sibling_staff')['wish']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.StaffWish, own_wish['id']).outcome_reasons = [{
            'day': '2026-10-12', 'kind': 'competing_wishes', 'message': WISH_REASON,
            'competing_wishes': [{'wish_id': peer_wish['id'], 'person_id': peer}],
        }]

    local_leave = recorded_leave(h, 'coordinator', person, '2026-10-06', LEAVE_NOTE)
    peer_leave = recorded_leave(h, 'coordinator', peer, '2026-10-07', 'Synthetic peer leave note')
    other_leave = recorded_leave(h, 'sweep_sibling_coordinator', person, '2026-10-06', OTHER_NOTE)
    local_notice = notice(h, 'coordinator', 'Synthetic local announcement')
    other_notice = notice(h, 'sweep_sibling_coordinator', 'Synthetic sibling announcement')
    return h, nonmember, sibling, workspace, other_workspace, job, publication_id, (
        own_wish, peer_wish, other_wish), (local_leave, peer_leave, other_leave), (local_notice, other_notice)


def test_availability_list_requires_a_bounded_range_and_uses_local_midnight(h):
    client = h.client('coordinator')
    first, end = date.fromisoformat(START), date.fromisoformat(END)
    zone = h.get('coordinator', '/api/me')['organisation']['timezone']
    lo, hi = local_midnight(first, zone), local_midnight(end, zone)
    hour = timedelta(hours=1)
    # Touching either endpoint is out. A record straddling either midnight is in.
    windows = ((lo - hour, lo), (lo - hour, lo + hour), (hi - hour, hi + hour), (hi, hi + hour))
    ids = [m.uid() for _ in windows]
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Availability), [
            {'id': record_id, 'department_id': h.seed['department_id'], 'person_id': h.seed['people'][0],
             'start': start, 'end': stop, 'kind': 'recorded_leave', 'recorded_by': h.seed['identities']['coordinator'],
             'private_reason': LEAVE_NOTE}
            for record_id, (start, stop) in zip(ids, windows)
        ])
    response = client.get('/api/availability', params=PERIOD)
    assert response.status_code == 200, response.text
    page = s.AvailabilityList.model_validate(response.json())
    assert [row.id for row in page.availability] == [ids[2], ids[1]]
    assert page.availability_partial is False
    assert LEAVE_NOTE not in response.text

    bound = (first + timedelta(days=s.AVAILABILITY_RANGE_MAX_DAYS)).isoformat()
    assert client.get('/api/availability', params={**PERIOD, 'end': bound}).status_code == 200
    over = (first + timedelta(days=s.AVAILABILITY_RANGE_MAX_DAYS + 1)).isoformat()
    for params in ({}, {'start': START}, {'end': END}, {'start': 'invalid', 'end': END},
                   {'start': START, 'end': START}, {'start': END, 'end': START}, {'start': START, 'end': over},
                   {'start': '0001-01-01', 'end': '0001-01-02'}):
        assert client.get('/api/availability', params=params).status_code == 422, params


@pytest.mark.postgres
def test_availability_list_query_count_is_bounded_for_a_150_person_month(pg):
    client = pg.client('coordinator')
    me = pg.get('coordinator', '/api/me')
    zone = me['organisation']['timezone']
    person_ids = [m.uid() for _ in range(150)]
    kind = pg.get('coordinator', '/api/leave-types')['leave_types'][0]['id']
    month, next_month = date(2026, 10, 1), date(2026, 11, 1)
    before = month - timedelta(days=1)
    engine = pg.app.state.engine
    with transaction(engine, write=True) as db:
        db.execute(insert(m.Person), [
            {'id': person_id, 'organisation_id': pg.seed['organisation_id'], 'display_name': f'Test staff {i}'}
            for i, person_id in enumerate(person_ids)
        ])
        db.execute(insert(m.Availability), [
            {'department_id': pg.seed['department_id'], 'person_id': person_id, 'kind': 'recorded_leave',
             'start': local_midnight(day, zone), 'end': local_midnight(day + timedelta(days=1), zone),
             'leave_type_id': kind, 'recorded_by': pg.seed['identities']['coordinator'], 'private_reason': LEAVE_NOTE}
            for day, people in ((before, person_ids[:1]), (month, person_ids))
            for person_id in people
        ])

    statements = []

    def count_sql(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement.lower())

    def read(first, end, expected):
        statements.clear()
        response = client.get('/api/availability', params={'start': first.isoformat(), 'end': end.isoformat()})
        assert response.status_code == 200, response.text
        page = s.AvailabilityList.model_validate(response.json())
        assert {row.person_id for row in page.availability} == set(expected)
        assert not page.availability_partial
        assert sum('from availability' in sql for sql in statements) == 1
        assert all('private_reason' not in sql for sql in statements if 'from availability' in sql)
        return len(statements)

    event.listen(engine, 'before_cursor_execute', count_sql)
    try:
        small = read(before, month, person_ids[:1])
        large = read(month, next_month, person_ids)
    finally:
        event.remove(engine, 'before_cursor_execute', count_sql)
    assert large <= small + 1, (small, large)


@pytest.mark.timeout(90)
def test_read_families_respect_role_and_department(scope_data):
    h, nonmember, sibling, workspace, other_workspace, job, publication_id, wishes, leaves, notices = scope_data
    own_wish, peer_wish, other_wish = (row['id'] for row in wishes)
    own_leave, peer_leave, other_leave = (row['id'] for row in leaves)
    local_notice, other_notice = notices
    person, peer = h.seed['people'][:2]
    wish_path = '/api/wishes'
    request_path = '/api/requests/all'
    leave_path = f'/api/people/{person}/availability'
    workspace_path = f'/api/workspaces/{workspace["id"]}'
    other_workspace_path = f'/api/workspaces/{other_workspace["id"]}'
    job_path = f'/api/jobs/{job["id"]}'
    publication_path = f'/api/publications/{publication_id}'

    # A live session with its only binding revoked must reach the no-membership boundary.
    protected = {wish_path: {}, request_path: {'id': own_leave}, leave_path: PERIOD, workspace_path: {},
                 job_path: {}, publication_path: {}, '/api/availability': PERIOD, '/api/content': {},
                 '/api/events': {'once': 'true'}}
    for path, params in protected.items():
        refused(nonmember.get(path, params=params), 403, 'FORBIDDEN', 'No active access binding for this department',
                case=path)

    # Same person in both departments. The second identity proves the sibling records exist and are readable there.
    sibling_staff = 'sweep_sibling_staff'
    sibling_planner = 'sweep_sibling_coordinator'
    me = h.get(sibling_staff, '/api/me')
    assert me['department']['id'] == sibling['id'] and me['organisation']['id'] == h.seed['organisation_id']
    assert [item['id'] for item in h.get(sibling_staff, wish_path)['wishes']] == [other_wish]
    sibling_leave = h.get(sibling_planner, f'{request_path}?id={other_leave}')
    assert sibling_leave['item']['id'] == other_leave and sibling_leave['item']['private_reason'] == OTHER_NOTE
    assert h.get(sibling_planner, other_workspace_path)['workspace']['id'] == other_workspace['id']
    assert [item['id'] for item in h.get(sibling_staff, '/api/content')['items']] == [other_notice['id']]
    for user, path in ((sibling_staff, publication_path), (sibling_planner, job_path), (sibling_planner, workspace_path)):
        refused(h.client(user).get(path), 404, 'NOT_FOUND', case=(user, path))

    feed_path = h.command('staff', 'calendar_feed.create', {})['path']
    with closing(TestClient(h.app, base_url=h.settings.public_origin)) as anonymous:
        feed = anonymous.get(feed_path)
    assert feed.status_code == 200 and feed.headers['content-type'].startswith('text/calendar')
    assert feed.headers['cache-control'] == 'private, no-cache'
    assert 'BEGIN:VEVENT' in feed.text and OTHER_NOTE not in feed.text and LEAVE_NOTE not in feed.text

    for role in s.ROLE_NAMES:
        client = h.client(role)
        me = h.get(role, '/api/me')
        assert role in me['roles'] and me['department']['id'] == h.seed['department_id']
        case = (role, wish_path)
        response = client.get(wish_path)
        if role not in PLANNERS | {'staff'}:
            refused(response, 403, 'FORBIDDEN', case=case)
        else:
            assert response.status_code == 200, case
            rows = {row['id']: row for row in response.json()['wishes']}
            assert set(rows) == ({own_wish} if role == 'staff' else {own_wish, peer_wish}), case
            [reason] = rows[own_wish]['outcome_reasons']
            if role == 'staff':
                assert reason == {'day': '2026-10-12', 'kind': 'competing_wishes',
                                  'message': "A colleague's higher-priority preference was honoured."}
                assert peer_wish not in response.text and peer not in response.text and WISH_REASON not in response.text
                refused(client.get(wish_path, params={'person_id': peer}), 403, 'FORBIDDEN', case=case)
            else:
                assert reason['competing_wishes'] == [{'wish_id': peer_wish, 'person_id': peer}]
                assert reason['message'] == WISH_REASON
            assert other_wish not in response.text, case

        response = client.get(request_path, params={'id': own_leave})
        case = (role, request_path)
        if role in TEAM_REQUESTS | {'staff'}:
            assert response.status_code == 200, case
            item = response.json()['item']
            assert item['id'] == own_leave and item['person_id'] == person, case
            if role == 'staff':
                assert 'private_reason' not in item and LEAVE_NOTE not in response.text
                refused(client.get(request_path, params={'id': peer_leave}), 404, 'NOT_FOUND', case=case)
            else:
                assert item['private_reason'] == LEAVE_NOTE
                assert h.get(role, f'{request_path}?id={peer_leave}')['item']['id'] == peer_leave
            refused(client.get(request_path, params={'id': other_leave}), 404, 'NOT_FOUND', case=case)
            wish_item = h.get(role, f'{request_path}?id={own_wish}')['item']
            assert wish_item['id'] == own_wish and wish_item['outcome_reasons'] == [reason], case
            if role == 'staff':
                refused(client.get(request_path, params={'id': peer_wish}), 404, 'NOT_FOUND', case=case)
        else:
            status, code = (404, 'NOT_FOUND') if role in {'auditor', 'programme_lead'} else (403, 'FORBIDDEN')
            refused(response, status, code, case=case)
            refused(client.get(request_path, params={'id': other_leave}), status, code, case=case)

        response = client.get(leave_path, params=PERIOD)
        case = (role, leave_path)
        if role in TEAM_REQUESTS | {'staff'}:
            assert response.status_code == 200, case
            [item] = response.json()['availability']
            assert item['id'] == own_leave and item['person_id'] == person and item['leave_type_name'] == 'Annual', case
            assert 'private_reason' not in item and other_leave not in response.text and OTHER_NOTE not in response.text
            if role == 'staff':
                assert 'note' not in item and LEAVE_NOTE not in response.text
            else:
                assert item['note'] == LEAVE_NOTE
        else:
            refused(response, 403, 'FORBIDDEN', case=case)

        response = client.get('/api/availability', params=PERIOD)
        case = (role, '/api/availability')
        if role in TEAM_REQUESTS | {'staff'}:
            assert response.status_code == 200, case
            body = response.json()
            assert s.AvailabilityList.model_validate(body).availability_partial is False
            rows = body['availability']
            assert {row['id'] for row in rows} == ({own_leave} if role == 'staff' else {own_leave, peer_leave}), case
            assert all('private_reason' not in row for row in rows), case
            assert LEAVE_NOTE not in response.text and OTHER_NOTE not in response.text, case
        else:
            refused(response, 403, 'FORBIDDEN', case=case)

        for path, allowed, section, record_id in (
            (workspace_path, PLANNERS, 'workspace', workspace['id']),
            (job_path, {'admin', 'coordinator'}, 'job', job['id']),
            (publication_path, {'admin', 'coordinator', 'approver', 'auditor', 'staff'}, 'publication', publication_id),
        ):
            response = client.get(path)
            if role in allowed:
                assert response.status_code == 200 and response.json()[section]['id'] == record_id, (role, path)
            else:
                refused(response, 403, 'FORBIDDEN', case=(role, path))
        status, code = (404, 'NOT_FOUND') if role in PLANNERS else (403, 'FORBIDDEN')
        refused(client.get(other_workspace_path), status, code, case=(role, other_workspace_path))

        content = client.get('/api/content')
        assert content.status_code == 200 and [row['id'] for row in content.json()['items']] == [local_notice['id']], role
        assert other_notice['description'] not in content.text

        response = client.get('/api/events', params={'once': 'true'})
        assert response.status_code == 200 and response.headers['content-type'].startswith('text/event-stream'), role
        [payload] = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        assert payload['department_id'] == h.seed['department_id'] and role in payload['roles']
        assert sibling['id'] not in response.text and OTHER_NOTE not in response.text


def saved_view_default(db, department_id, owner_id, scope, label):
    view = m.TableView(department_id=department_id, owner_id=owner_id, table_key='people',
                       name=f'synthetic {label} view', definition={}, scope=scope)
    db.add(view)
    db.flush()
    db.add(m.TableViewDefault(department_id=department_id, table_key=view.table_key, view_id=view.id,
                              owner_id=owner_id if scope == 'personal' else None))
    return view.id


def inbox_item(db, department_id, recipient_id, label):
    outbox = m.Outbox(department_id=department_id, event_key=m.uid(), kind='request', payload={})
    db.add(outbox)
    db.flush()
    item = m.Notification(outbox_id=outbox.id, identity_id=recipient_id,
                          title=f'synthetic {label} inbox item', message='synthetic inbox message')
    db.add(item)
    db.flush()
    return item.id, item.title


@pytest.mark.timeout(90)
def test_saved_views_and_inbox_respect_account_and_tenant_scope(tenants):
    h, owner, other, sibling = tenants
    staff = h.client('staff')
    local_id = h.seed['department_id']
    accounts = h.seed['identities']
    staff_id, coordinator_id = accounts['staff'], accounts['coordinator']
    departments = (
        ('local', local_id, staff_id, coordinator_id),
        ('sibling', sibling['id'], staff_id, accounts['admin']),
        ('separate', other['department_id'], accounts[OTHER + 'staff'], accounts[OTHER + 'coordinator']),
    )
    with transaction(owner, write=True) as db:
        # Reuse the same account across departments so an account-only filter cannot pass.
        db.add(m.RoleBinding(identity_id=staff_id, department_id=sibling['id'], role='staff',
                             starts_on=date(2020, 1, 1)))
        local_binding = db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == staff_id,
                                                               m.RoleBinding.department_id == local_id)).one().id
        expected = {}
        for label, department_id, recipient_id, planner_id in departments:
            personal = saved_view_default(db, department_id, recipient_id, 'personal', label + ' personal')
            shared = saved_view_default(db, department_id, planner_id, 'department', label + ' shared')
            expected[label] = personal, shared, inbox_item(db, department_id, recipient_id, label)
        peer_view = saved_view_default(db, local_id, coordinator_id, 'personal', 'peer personal')
        _, local_shared, _ = expected['local']
        expected['peer'] = peer_view, local_shared, inbox_item(db, local_id, coordinator_id, 'peer')

    views_path, inbox_path = '/api/table-views?table=people', '/api/notifications'
    with TestClient(h.app, base_url=h.settings.public_origin) as sibling_staff:
        login = sibling_staff.post('/auth/login', headers={'origin': h.settings.public_origin},
                                   json={'username': 'staff', 'password': TEST_PASSWORD, 'department_id': sibling['id']})
        assert login.status_code == 200, login.text

        for label, client in (('local', staff), ('sibling', sibling_staff),
                              ('separate', h.client(OTHER + 'staff')), ('peer', h.client('coordinator'))):
            personal, shared, item = expected[label]
            views = client.get(views_path)
            assert views.status_code == 200, label
            value = views.json()
            assert {row['id']: row['scope'] for row in value['views']} == {
                personal: 'personal', shared: 'department'}, label
            assert value['defaults'] == {
                'personal_set': True, 'personal_view_id': personal,
                'department_set': True, 'department_view_id': shared,
                'phone_set': True, 'phone_view_id': personal,
            }, label

            inbox = client.get(inbox_path)
            assert inbox.status_code == 200, label
            value = inbox.json()
            assert [(row['id'], row['title']) for row in value['notifications']] == [item], label
            assert (value['total'], value['unread_total']) == (1, 1), label

        with transaction(owner, write=True) as db:
            db.get(m.RoleBinding, local_binding).revoked = True
        for path in (views_path, inbox_path):
            refused(staff.get(path), 403, 'FORBIDDEN', 'No active access binding for this department', case=path)
