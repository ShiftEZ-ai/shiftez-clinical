"""The remembered catalogue never hides a change: any edit shows on the next read."""
from collections import OrderedDict
import pytest
from datetime import date, timedelta
from inspect import getclosurevars
from types import SimpleNamespace

from packages.contracts.schemas import ROLE_NAMES
from packages.contracts import schemas as s
from packages.domain.time import local_midnight
from apps.api.errors import Problem
from apps.api.services import rule_catalogue
from apps.api.settings import Settings
from tests.governance_support import identity
from .clock_support import freeze_clock


def _clear_catalogue_list_cache(app):
    endpoint = next(route.endpoint for route in app.routes if getattr(route, 'path', None) == '/api/catalogues')
    for cell in endpoint.__closure__ or ():
        if isinstance(cell.cell_contents, OrderedDict):
            cell.cell_contents.clear()


def _conditional_catalogue_queries(h, tag):
    from sqlalchemy import event
    statements = []
    listener = lambda _connection, _cursor, statement, _parameters, _context, _executemany: statements.append(statement)
    event.listen(h.app.state.engine, 'before_cursor_execute', listener)
    try:
        response = h.client('coordinator').get('/api/catalogues', headers={'If-None-Match': tag})
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', listener)
    return response, statements


def test_conditional_catalogue_etag_reads_creator_stamp_without_building_lists(h, monkeypatch):
    freeze_clock(monkeypatch)
    client = h.client('coordinator')
    first = client.get('/api/catalogues')
    tag = first.headers['etag']
    warm, warm_sql = _conditional_catalogue_queries(h, tag)
    _clear_catalogue_list_cache(h.app)
    cold, cold_sql = _conditional_catalogue_queries(h, tag)
    assert warm.status_code == cold.status_code == 304
    assert len(warm_sql) == len(cold_sql) == 6
    assert sum('SELECT DISTINCT policy_exceptions.created_by' in sql for sql in warm_sql) == 1
    assert sum('SELECT DISTINCT policy_exceptions.created_by' in sql for sql in cold_sql) == 1


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_conditional_catalogue_counts_track_active_announcements(h, monkeypatch):
    freeze_clock(monkeypatch)
    value = {'name': 'Synthetic announcement', 'kind': 'announcement', 'starts_on': '2020-01-01', 'active': True}
    notice = h.configure('department_content', value, role='coordinator')['record']
    client = h.client('coordinator')
    path = '/api/catalogues?include=department_content&counts_only=true'
    first = client.get(path)
    assert first.status_code == 200
    assert first.json()['counts'] == {'department_content': 1}
    headers = {'If-None-Match': first.headers['etag']}
    unchanged = client.get(path, headers=headers)
    assert unchanged.status_code == 304 and not unchanged.content

    h.configure('department_content', {**value, 'active': False}, notice['id'], notice['revision'], role='coordinator')
    expected = {'counts': {'department_content': 0}, 'rules_in_force': first.json()['rules_in_force']}
    assert client.get(path).json() == expected
    changed = client.get(path, headers=headers)
    assert changed.status_code == 200
    assert changed.json() == expected
    assert changed.headers['etag'] != first.headers['etag']
    assert changed.headers['cache-control'] == unchanged.headers['cache-control'] == 'private, no-cache'
    current = client.get(path, headers={'If-None-Match': changed.headers['etag']})
    assert current.status_code == 304 and not current.content


def test_non_rotation_catalogues_keep_the_2000_row_bound(h):
    from datetime import date
    from apps.api import models as m
    from apps.api.db import transaction
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Service(department_id=h.seed['department_id'], name=f'Synthetic service {i}',
                            starts_on=date(2020, 1, 1)) for i in range(2001))
    assert h.get('coordinator', '/api/catalogues', status=409)['error']['code'] == 'CATALOGUE_LIMIT'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_content_catalogue_invalidates_at_the_list_boundary_and_after_deletion(h):
    from apps.api import models as m
    from apps.api.db import transaction

    value = {'name': 'Synthetic overflow link', 'kind': 'link', 'url': 'https://example.org/resource',
             'starts_on': '2020-01-01'}
    with transaction(h.app.state.engine, write=True) as db:
        # Legacy content with tied revisions and no command history must still contribute to currency.
        rows = [m.DepartmentContent(department_id=h.seed['department_id'], name=f'Synthetic link {i}',
                    kind='link', url=value['url'], starts_on=date(2020, 1, 1)) for i in range(2000)]
        db.add_all(rows)
        db.flush()
        removed = rows[0].id
    client = h.client('coordinator')
    path = '/api/catalogues?include=department_content'
    first = client.get(path)
    assert first.status_code == 200 and len(first.json()['department_content']) == 2000
    overflow = h.configure('department_content', value)['record']
    response = client.get(path, headers={'If-None-Match': first.headers['etag']})
    assert response.status_code == 409 and response.json()['error']['code'] == 'CATALOGUE_LIMIT'
    assert h.command('admin', 'catalogue.undo_create', {'catalogue': 'department_content',
        'reason': 'Undo synthetic link creation'}, overflow['id'], overflow['revision'])['removed'] == 1
    assert client.get(path, headers={'If-None-Match': first.headers['etag']}).status_code == 304

    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.get(m.DepartmentContent, removed))
    replacement = h.configure('department_content', value)['record']
    response = client.get(path, headers={'If-None-Match': first.headers['etag']})
    assert response.status_code == 200
    ids = {row['id'] for row in response.json()['department_content']}
    assert len(ids) == 2000 and removed not in ids and replacement['id'] in ids


def test_content_catalogue_does_not_label_an_older_fragment_with_a_new_etag(h, monkeypatch):
    from .test_announcement_receipts import notice

    row = notice(h)
    client = h.client('coordinator')
    path = '/api/catalogues?include=department_content'
    first = client.get(path)
    endpoint = next(route.endpoint for route in h.app.routes if getattr(route, 'path', None) == '/api/catalogues')
    cache_state = getclosurevars(endpoint).nonlocals
    key, = (key for key in cache_state['list_cache'] if key[-1] == 'department_content')
    h.configure('department_content', {'name': 'Synthetic new heading', 'starts_on': '2020-01-01'},
                row['id'], row['revision'], role='coordinator')
    with monkeypatch.context() as rebuild:
        rebuild.setitem(cache_state['list_building'], key, SimpleNamespace(wait=lambda timeout: False))
        waiting = client.get(path, headers={'If-None-Match': first.headers['etag']})
    assert waiting.status_code == 503 and waiting.json()['error']['code'] == 'CATALOGUE_BUSY'
    current = client.get(path, headers={'If-None-Match': first.headers['etag']})
    assert current.status_code == 200
    assert current.json()['department_content'][0]['name'] == 'Synthetic new heading'


@pytest.mark.postgres
def test_concurrent_content_create_and_undo_do_not_poison_catalogue_cache(pg):
    from sqlalchemy import event

    client = pg.client('coordinator')
    path = '/api/catalogues?include=department_content'
    engine = pg.app.state.engine
    created = []

    def create_after_stamp(_connection, _cursor, statement, *_):
        if not created and 'sha256' in statement and 'announcement_receipts' in statement:
            created.append(None)
            created[0] = pg.configure('department_content', {'name': 'Synthetic transient link', 'kind': 'link',
                'url': 'https://example.org/resource', 'starts_on': '2020-01-01'})['record']

    event.listen(engine, 'after_cursor_execute', create_after_stamp)
    try:
        concurrent = client.get(path)
    finally:
        event.remove(engine, 'after_cursor_execute', create_after_stamp)
    assert created and concurrent.status_code == 503
    row = created[0]
    pg.command('admin', 'catalogue.undo_create', {'catalogue': 'department_content',
               'reason': 'Undo synthetic link'}, row['id'], row['revision'])
    assert client.get(path).json()['department_content'] == []


@pytest.mark.postgres
def test_content_catalogue_handles_deletion_between_version_and_receipt_reads(pg):
    from sqlalchemy import event
    from apps.api import models as m
    from apps.api.db import transaction

    link = pg.configure('department_content', {'name': 'Synthetic removable link', 'kind': 'link',
        'url': 'https://example.org/resource', 'starts_on': '2020-01-01'})['record']
    client = pg.client('coordinator')
    path = '/api/catalogues?include=department_content'
    before = client.get(path)
    assert before.status_code == 200
    engine = pg.app.state.engine
    deleted = []

    def remove_before_receipts(_connection, _cursor, statement, *_):
        if not deleted and 'department_content.id IN (' in statement:
            deleted.append(link['id'])
            with transaction(engine, write=True) as db:
                db.delete(db.get(m.DepartmentContent, link['id']))

    event.listen(engine, 'before_cursor_execute', remove_before_receipts)
    try:
        response = client.get(path)
    finally:
        event.remove(engine, 'before_cursor_execute', remove_before_receipts)
    assert deleted and response.status_code == 200 and response.json()['department_content'] == []
    current = client.get(path, headers={'If-None-Match': before.headers['etag']})
    assert current.status_code == 200 and current.json()['department_content'] == []


def test_edits_show_immediately_and_unchanged_reads_are_not_resent(h):
    client = h.client('coordinator')
    path = '/api/catalogues?people_scope=department'
    first = client.get(path)
    tag = first.headers['etag']
    assert client.get(path, headers={'If-None-Match': tag}).status_code == 304
    person = h.configure('people', {'display_name': 'Cache Newcomer'})['record']
    after = client.get(path, headers={'If-None-Match': tag})
    assert after.status_code == 200 and any(p['id'] == person['id'] for p in after.json()['people'])
    h.command('coordinator', 'catalogue.bulk_update', {'catalogue': 'people', 'items': [{'id': person['id'], 'revision': person['revision']}], 'set': {'display_name': 'Cache Renamed'}, 'reason': 'Rename'})
    names = {p['id']: p['display_name'] for p in client.get(path).json()['people']}
    assert names[person['id']] == 'Cache Renamed'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_programme_membership_labels_stay_private_when_access_expires_during_a_cache_rebuild(h, monkeypatch):
    from apps.api import models as m
    from apps.api.db import transaction

    with transaction(h.app.state.engine) as db:
        timezone = db.get(m.Organisation, h.seed['organisation_id']).timezone
    moment = local_midnight(date(2026, 10, 4), timezone) - timedelta(minutes=1)
    freeze_clock(monkeypatch, lambda: moment)
    programme = h.configure('programmes', {'name': 'Synthetic programme', 'starts_on': '2026-01-01'})['record']
    lead = h.seed['people'][0]
    label = 'Synthetic trainee without a rank'
    trainee = h.configure('people', {'display_name': label})['record']
    for person, ends_on in ((lead, '2026-10-04'), (trainee['id'], '2027-01-01')):
        h.configure('programme_memberships', {'person_id': person, 'programme_id': programme['id'],
                    'starts_on': '2026-10-01', 'ends_on': ends_on})
    identity(h, 'expiring_programme_lead', ['programme_lead'], person=lead)
    client = h.client('expiring_programme_lead')
    path = '/api/catalogues?include=programme_memberships'
    allowed = client.get(path)
    assert allowed.status_code == 200
    assert {row['person_id']: row['person_name'] for row in allowed.json()['programme_memberships']}[trainee['id']] == label

    endpoint = next(route.endpoint for route in h.app.routes if getattr(route, 'path', None) == '/api/catalogues')
    cache_state = getclosurevars(endpoint).nonlocals
    key, = (key for key in cache_state['list_cache'] if key[-1] == 'programme_memberships')
    moment += timedelta(minutes=2)  # Cross the department's midnight without a write or a role change.
    with monkeypatch.context() as rebuild:
        rebuild.setitem(cache_state['list_building'], key, SimpleNamespace(wait=lambda timeout: False))
        first = client.get(path, headers={'If-None-Match': allowed.headers['etag']})
    assert first.status_code == 503
    assert first.json()['error']['code'] == 'CATALOGUE_BUSY'
    assert label not in first.text
    assert h.get('expiring_programme_lead', path)['programme_memberships'] == []


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('counts_only', [False, True], ids=['lists', 'counts'])
@pytest.mark.parametrize('owner_first', [True, False], ids=['owner-warms', 'other-warms'])
def test_private_workspace_policies_never_cross_catalogue_readers(h, counts_only, owner_first):
    from apps.api import models as m
    from apps.api.db import transaction

    owner, other = 'g9_owner (test)', 'g9_other (test)'
    for reader in (owner, other):
        identity(h, reader, ['coordinator'])
    private = h.command(owner, 'workspace.create', {
        'name': 'Private policy draft (test)', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    policy = h.command(owner, 'policy.create', {
        'name': 'Private policy (test)', 'owner': 'Synthetic owner (test)', 'source': 'Privacy regression',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'minimum_cover', 'minimum': 1}}})['record']
    # Existing workspace-linked policies remain readable; new sandbox rules use adjustments instead.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy['id'])
        row.definition = {**row.definition, 'workspace_id': private['id']}
    assert policy['id'] not in {row['id'] for row in h.get(other, '/api/policies?status=proposed')['policies']}

    endpoint = next(route.endpoint for route in h.app.routes if getattr(route, 'path', None) == '/api/catalogues')
    cache = next(cell.cell_contents for cell in endpoint.__closure__ or ()
                 if isinstance(cell.cell_contents, OrderedDict))
    path = '/api/catalogues?include=policies' + ('&counts_only=true' if counts_only else '')
    readers = (owner, other) if owner_first else (other, owner)
    responses = {readers[0]: h.client(readers[0]).get(path)}
    shared = dict(cache)
    responses[readers[1]] = h.client(readers[1]).get(path)
    assert all(response.status_code == 200 for response in responses.values())
    own, peer = responses[owner], responses[other]
    if counts_only:
        assert own.json()['counts']['policies'] == peer.json()['counts']['policies'] + 1
        assert own.json()['rules_in_force'] == peer.json()['rules_in_force']
    else:
        assert policy['id'] not in {row['id'] for row in peer.json()['policies']}
        assert policy['id'] in {row['id'] for row in own.json()['policies']}
        assert own.json()['_versions']['policies'] != peer.json()['_versions']['policies']
        delta = h.get(other, path + '&known=' + own.json()['_versions']['policies'])
        assert delta['policies'] == peer.json()['policies']
    assert own.headers['etag'] != peer.headers['etag']
    for reader, response in responses.items():
        assert h.client(reader).get(path).json() == response.json()
        assert h.client(reader).get(path, headers={'If-None-Match': response.headers['etag']}).status_code == 304
        other_tag = responses[other if reader == owner else owner].headers['etag']
        assert h.client(reader).get(path, headers={'If-None-Match': other_tag}).status_code == 200
    assert cache == shared
    assert len([key for key in cache if key[-1] == 'policies']) == 1
    assert policy['id'] not in str(cache)


def test_boot_catalogues_hydrate_identical_full_records_and_keep_separate_etags(h):
    client = h.client('coordinator')
    full = client.get('/api/catalogues')
    boot = client.get('/api/catalogues?boot=true')
    assert boot.status_code == 200
    compact = boot.json()
    assert {'people', 'categories', 'services', 'assignment_types', 'tags'} <= compact.keys()
    assert not {'memberships', 'eligibilities', 'grants', 'policies', 'exceptions', 'tag_members',
                'programme_memberships', 'rotations', 'mentorships', 'programme_calendar_entries',
                'recurring_series', 'operating_calendars', 'resource_pools', 'department_content', 'closures'} & compact.keys()
    assert set(compact['_versions']) == compact.keys() - {'_versions'}
    assert all(compact[key] == full.json()[key] for key in compact if key != '_versions')
    known = ','.join(compact['_versions'].values())
    delta = client.get('/api/catalogues?known=' + known).json()
    assert not (compact.keys() - {'_versions'}) & delta.keys()
    assert {**compact, **delta} == full.json()
    assert client.get('/api/catalogues?boot=true', headers={'If-None-Match': boot.headers['etag']}).status_code == 304
    assert client.get('/api/catalogues', headers={'If-None-Match': boot.headers['etag']}).status_code == 200
    assert client.get('/api/catalogues?boot=true', headers={'If-None-Match': full.headers['etag']}).status_code == 200
    assert client.get('/api/catalogues?boot=true&known=' + known).json() == {'_versions': compact['_versions']}


@pytest.mark.parametrize('role', ROLE_NAMES)
def test_boot_and_hydrated_catalogues_keep_permissions(h, role):
    if role == 'programme_lead':
        identity(h, role, [role])
    permitted = role not in {'staff', 'operator', 'installation_admin'}
    for path in ('/api/catalogues?boot=true', '/api/catalogues?known='):
        result = h.get(role, path, status=200 if permitted else 403)
        if permitted:
            assert result['people']
            if role == 'programme_lead':
                assert result['programmes'] == []  # An unlinked director leads no programme.


def test_boot_catalogues_keep_live_edits(h):
    path = '/api/catalogues?boot=true&people_scope=department'
    initial = h.get('admin', path)
    person = h.configure('people', {'display_name': 'Boot newcomer'})['record']
    changed = h.get('admin', path + '&known=' + ','.join(initial['_versions'].values()))
    assert any(p['id'] == person['id'] for p in changed['people'])
    assert changed['_versions']['people'] != initial['_versions']['people']


def test_rota_detail_answers_304_until_an_edit_or_a_check(h):
    client = h.client('coordinator')
    w = h.workspace()
    path = '/api/workspaces/' + w['id']
    tag = client.get(path).headers['etag']
    assert client.get(path, headers={'If-None-Match': tag}).status_code == 304
    w = h.shift(w)['workspace']
    after = client.get(path, headers={'If-None-Match': tag})
    assert after.status_code == 200 and len(after.json()['shifts']) == 1
    tag = after.headers['etag']
    # A rota check keeps the revision but replaces the validation: the detail is sent again.
    h.lifecycle(w, 'validate')
    checked = client.get(path, headers={'If-None-Match': tag})
    assert checked.status_code == 200 and checked.json()['workspace']['validation']


def test_rule_catalogue_revalidation_stops_before_projection(h, monkeypatch):
    """Revision-only conditional reads must not rebuild the department catalogue."""
    from apps.api.services import rule_catalogue

    client = h.client('auditor')
    first = client.get('/api/rules/catalogue')
    assert first.status_code == 200 and first.headers.get('etag')
    called = []
    original = rule_catalogue._catalogue_uncached

    def fail_if_rebuilt(*args, **kwargs):
        called.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(rule_catalogue, '_catalogue_uncached', fail_if_rebuilt)
    repeat = client.get('/api/rules/catalogue', headers={'if-none-match': first.headers['etag']})
    assert repeat.status_code == 304 and repeat.content == b'' and not called


def test_rule_catalogue_projection_survives_api_process_cache_reset(h, monkeypatch):
    """A second API worker can serve the durable catalogue without rebuilding proof/reach."""
    h.workspace('Catalogue projection anchor')
    client = h.client('auditor')
    first = client.get('/api/rules/catalogue')
    assert first.status_code == 200
    rule_catalogue._catalogue_cache.clear()
    monkeypatch.setattr(rule_catalogue, '_catalogue_uncached',
                        lambda *_args, **_kwargs: pytest.fail('durable catalogue miss rebuilt the proof'))
    second = client.get('/api/rules/catalogue')
    assert second.status_code == 200 and second.json() == first.json()


def test_rule_catalogue_projection_stamp_is_bounded(h, monkeypatch):
    """The structured ETag stamp is digested before it enters varchar(64) projection storage."""
    from apps.api.services import rule_catalogue

    h.workspace('Catalogue projection anchor')
    seen = []

    def capture(_db, _actor, _kind, stamp, build, **_kwargs):
        seen.append(stamp)
        return build()

    monkeypatch.setattr(rule_catalogue, 'cached_department', capture, raising=False)
    # The API path imports the helper from the module at call time.
    monkeypatch.setattr('apps.api.services.read_projections.cached_department', capture)
    first = h.client('auditor').get('/api/rules/catalogue')
    assert first.status_code == 200
    assert seen and len(seen[0]) == 64


def test_rule_catalogue_single_flight_wait_is_bounded_without_stale_safety_data(monkeypatch):
    """A cold proof build cannot pin a request worker or serve an old rules proof."""
    waits = []
    assert Settings().catalogue_build_wait_seconds == 60

    class Pending:
        def wait(self, timeout):
            waits.append(timeout)
            return False

    actor = SimpleNamespace(department_id='department', identity_id='identity', person_id=None,
                            roles={'coordinator'}, permits=lambda *roles: 'coordinator' in roles)
    stamp = ('revision',)
    from apps.api.services.read_projections import department_audience
    audience_values = ('catalogue-shared-v1', 1, False, '2026-11-07', None, False)
    audience = department_audience(None, actor, audience_values, shared_body=True)
    key = (None, 'department', 1, False, '2026-11-07', None, False, stamp, audience)
    rule_catalogue._catalogue_cache.pop(key, None)
    monkeypatch.setattr(rule_catalogue, 'require_catalogue_read', lambda *_args: None)
    monkeypatch.setattr(rule_catalogue, '_catalogue_uncached',
                        lambda *_args, **_kwargs: pytest.fail('bounded waiter must not rebuild'))
    rule_catalogue._catalogue_building[key] = Pending()
    try:
        with pytest.raises(Problem) as error:
            rule_catalogue.catalogue(None, actor, day=date(2026, 11, 7), _stamp=stamp)
    finally:
        rule_catalogue._catalogue_building.pop(key, None)
    assert error.value.status == 503 and error.value.code == 'RULE_CATALOGUE_BUSY'
    assert waits == [Settings().catalogue_build_wait_seconds]
    assert error.value.details == {'retry_after': Settings().catalogue_build_wait_seconds}


def test_rule_catalogue_busy_exposes_retry_after(h, monkeypatch):
    """Busy proof reads tell the browser when to retry instead of looking like a dead server."""
    from apps.api.services import rule_catalogue

    def busy(*_args, **_kwargs):
        raise Problem(503, 'RULE_CATALOGUE_BUSY', 'The rule catalogue is still updating; try again',
                      {'retry_after': 7})

    monkeypatch.setattr(rule_catalogue, 'catalogue', busy)
    response = h.client('auditor').get('/api/rules/catalogue')
    assert response.status_code == 503
    assert response.headers['Retry-After'] == '7'


def test_rule_catalogue_updating_envelope_returns_202_and_preserves_null_job(h, monkeypatch):
    from apps.api.services import rule_catalogue

    updating = s.CatalogueUpdating(state='updating', projection='rule_catalogue', stamp='catalogue-stamp',
                                   job_id=None, retry_after_seconds=7)
    monkeypatch.setattr(rule_catalogue, 'catalogue', lambda *_args, **_kwargs: updating)
    response = h.client('auditor').get('/api/rules/catalogue')
    assert response.status_code == 202
    assert response.headers['Retry-After'] == '7'
    assert response.json() == updating.model_dump(mode='json')


def test_draft_detail_revalidation_stops_before_session_projection(h):
    from sqlalchemy import event

    client = h.client('coordinator')
    w = h.workspace()
    path = '/api/workspaces/' + w['id']
    first = client.get(path)
    statements = []
    listener = lambda _connection, _cursor, statement, _parameters, _context, _executemany: statements.append(statement)
    event.listen(h.app.state.engine, 'before_cursor_execute', listener)
    try:
        repeat = client.get(path, headers={'if-none-match': first.headers['etag']})
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', listener)
    assert repeat.status_code == 304 and repeat.content == b''
    assert not any('from shifts' in sql.lower() for sql in statements)


@pytest.mark.parametrize('path_factory', [
    lambda wid: '/api/workspaces',
    lambda wid: f'/api/workspaces/{wid}/fix-list?include_evidence=false',
    lambda wid: f'/api/workspaces/{wid}/parts?part=shifts&start=2026-10-04&end=2026-10-11',
    lambda wid: f'/api/jobs?workspace_id={wid}',
])
def test_department_read_revalidation_returns_before_projection(h, path_factory):
    """The other planner reads use the same cheap validator contract as detail."""
    client = h.client('coordinator')
    workspace = h.workspace()
    path = path_factory(workspace['id'])
    first = client.get(path)
    assert first.status_code == 200 and first.headers.get('etag')
    repeat = client.get(path, headers={'If-None-Match': first.headers['etag']})
    assert repeat.status_code == 304 and repeat.content == b''
