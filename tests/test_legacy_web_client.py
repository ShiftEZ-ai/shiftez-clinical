"""Issue 2977 Stage C1: a signed-in browser request without a valid bundle header (any bundle built before the header,
Stage A and older included) writes one legacy_web_client log line, so Delivery can show such tabs drained before Stage
C2 removes the legacy cookie twins. The line holds a reason, method and route template only: no header value, person,
session, cookie or address."""
import json
from types import SimpleNamespace
import uuid

from fastapi.testclient import TestClient
import pytest
from starlette.datastructures import Headers

from apps.api.main import legacy_web_client
from packages.web_assets import bundle_directory, is_bundle_id
from .test_logging import capture

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
LINE_KEYS = {'ts', 'level', 'logger', 'message', 'reason', 'method', 'route'}
CURRENT = 'c0' * 32  # a well-formed synthetic bundle ID; the served one is read inside the tests that need it


def counted(send):
    stream, stop = capture()
    try:
        response = send()
    finally:
        stop()
    lines = [json.loads(x) for x in stream.getvalue().splitlines()]
    return response, [line for line in lines if line['message'] == 'legacy_web_client'], stream.getvalue()


@BOTH
def test_a_pre_stage_a_bundle_counts_on_reads_and_writes(h):
    staff = h.client('staff')  # signs in like a bundle built before the header: no X-Rota-Client
    read, lines, _ = counted(lambda: staff.get('/api/me'))
    assert read.status_code == 200 and lines == [{**lines[0], 'reason': 'missing', 'method': 'GET', 'route': '/api/me'}]
    write, lines, _ = counted(lambda: staff.post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
                                                 json={'kind': 'calendar_feed.create', 'payload': {}}))
    assert write.status_code == 200, write.text
    assert [(x['reason'], x['method'], x['route']) for x in lines] == [('missing', 'POST', '/api/commands')]
    session, lines, _ = counted(lambda: staff.head('/auth/session'))
    assert session.status_code == 204 and [x['route'] for x in lines] == ['/auth/session']


@BOTH
@pytest.mark.parametrize('value', ['', 'not-a-bundle', CURRENT.upper(), CURRENT + '0', CURRENT[:-1], ' ' + CURRENT,
                                   CURRENT + '\t', 'f' * 4096, '../' + CURRENT],
                         ids=['empty', 'word', 'upper', 'long', 'short', 'space', 'tab', 'oversized', 'path'])
def test_a_malformed_or_oversized_value_counts_and_is_never_logged(h, value):
    response, lines, text = counted(lambda: h.client('coordinator').get('/api/me', headers={'X-Rota-Client': value}))
    assert response.status_code == 200  # measurement only: nobody is refused
    assert [(x['reason'], x['route']) for x in lines] == [('malformed', '/api/me')]
    assert value.strip() == '' or value.strip() not in text


def test_two_values_count_as_malformed(h):
    client = h.client('coordinator')
    response, lines, _ = counted(lambda: client.get('/api/me', headers=[('X-Rota-Client', CURRENT), ('X-Rota-Client', CURRENT)]))
    assert response.status_code == 200 and [x['reason'] for x in lines] == ['malformed']


@BOTH
def test_a_current_or_other_header_bundle_is_not_counted(h):
    client = h.client('coordinator')
    for bundle in (bundle_directory().name, CURRENT):  # the served bundle, and another that already sends the header
        response, lines, _ = counted(lambda: client.get('/api/me', headers={'X-Rota-Client': bundle}))
        assert response.status_code == 200 and lines == []


def test_requests_without_a_signed_in_session_are_not_counted(h):
    anonymous = TestClient(h.app, base_url=h.settings.public_origin)
    signed_in = h.client('coordinator')
    for send in (lambda: anonymous.get('/api/me'), lambda: anonymous.get('/api/branding'), lambda: anonymous.get('/health/live'),
                 lambda: signed_in.get('/api/branding')):  # public: current bundles read it before sign-in, header-less
        _, lines, _ = counted(send)
        assert lines == []


@pytest.mark.parametrize(('dest', 'counts'), [('document', False), ('image', False), ('empty', True)])
def test_only_script_calls_count_never_pages_or_images_loaded_by_url(h, dest, counts):
    # A print report opens in a new tab and a feedback screenshot is an <img>: neither can send a header in any bundle.
    _, lines, _ = counted(lambda: h.client('coordinator').get('/api/me', headers={'Sec-Fetch-Dest': dest}))
    assert [x['reason'] for x in lines] == (['missing'] if counts else [])


def test_the_event_stream_cannot_send_headers_and_is_not_counted():
    request = SimpleNamespace(state=SimpleNamespace(database=SimpleNamespace(has_session_cookie=True), session_authenticated=True),
                              headers=Headers({}))
    assert legacy_web_client(request, '/api/events') is None
    assert legacy_web_client(request, '/api/pulse') == 'missing'
    assert legacy_web_client(request, '/assets/manifest.webmanifest') is None
    request.state.database.has_session_cookie = False  # bearer (agent) endpoints never carry the session cookie
    assert legacy_web_client(request, '/api/pulse') is None


@BOTH
def test_the_line_holds_no_personal_data_session_or_cookie(h):
    client = h.client('staff')
    response, lines, text = counted(lambda: client.get('/api/me'))
    me = response.json()
    assert len(lines) == 1 and set(lines[0]) == LINE_KEYS
    line = json.dumps(lines[0])
    secrets = [*client.cookies.values(), client.headers['x-csrf-token'], h.seed['identities']['staff'], 'staff', 'testclient',
               *(str(me[k]) for k in ('identity_id', 'person_id', 'department_id', 'display_name') if me.get(k))]
    for secret in secrets:
        assert secret not in line
    for secret in [*client.cookies.values(), client.headers['x-csrf-token']]:
        assert secret not in text


def test_the_bundle_id_is_the_served_asset_directory_name():
    served = bundle_directory().name
    assert is_bundle_id(served) and not is_bundle_id(served + '\n') and not is_bundle_id('assets')
