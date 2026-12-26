"""Every write route, with a request that is valid: refused for everyone who may not make it, then accepted (Refs #109).

The command endpoint has its own sweep, one case per command kind (test_api_command_sweep_*.py)."""
import pytest

from .api_refusal_sweep import Expected, headers, older, prepared, refuse_then_accept, worlds  # noqa: F401
from .api_reviewed_roles import ADMIN, ALL, OPERATOR, roles
from .api_route_cases import ROUTES
from .api_security_support import enumerate_routes
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_api_write_and_command_sweep import WRITE_ROUTE_EXPECTATIONS

# Write routes without a valid request here, each with its reason. A route in neither list fails the first test below.
UNEXERCISED_WRITE_ROUTES = {
    ('POST', '/api/commands'): 'One case per command kind in test_api_command_sweep_*.py',
}
# What each route answers where that is not the usual refusal (see Expected).
NEIGHBOURS = ('organisation', 'sibling')
ELSEWHERE = {'own_scope': {}}  # names no stored record; the same request works in the neighbour's own department
INSTALLATION = {'installation': True}
# The world of this sweep holds two organisations, so what they share takes the operator (access.shared_settings_role).
SHARED = {**INSTALLATION, 'allowed': OPERATOR}
# People of another department are left out of the answer, as if they did not exist; the sweep checks that no name appears.
LEFT_OUT = {'neighbours': dict.fromkeys(NEIGHBOURS, (200, None)), 'single': dict.fromkeys(('people', 'leave_types'), (200, None))}
EXPECTED = {
    **dict.fromkeys((('HEAD', '/auth/session'), ('POST', '/auth/refresh'), ('POST', '/auth/logout'), ('POST', '/api/feedback'),
                     ('POST', '/api/bulk/leave-file'), ('POST', '/api/conditions/parse-date'),
                     ('POST', '/api/conditions/resolve-operand'), ('POST', '/api/conditions/resolve-operands'),
                     ('POST', '/api/time/resolve'), ('POST', '/api/score-imports'), ('PUT', '/api/system/monitor-integration')), ELSEWHERE),
    **dict.fromkeys((('PUT', '/api/admin/auth-config'), ('DELETE', '/api/admin/auth-config'), ('POST', '/api/admin/auth-config/undo'),
                     ('POST', '/api/admin/auth-config/test-connection')), SHARED),
    **dict.fromkeys((key for key in ROUTES if key[1].startswith(('/api/platform/', '/api/releases/', '/api/feature-rollouts/'))), INSTALLATION),
    ('POST', '/api/admin/branding/images'): SHARED,
    # Only these roles have a list of people to select from.
    **dict.fromkeys((('POST', '/api/bulk/resolve'), ('POST', '/api/bulk/rows')),
                    {**LEFT_OUT, 'limited': frozenset({'staff', 'operator', 'installation_admin', 'billing'})}),
    **dict.fromkeys((('POST', '/api/bulk/leave-file/check'), ('POST', '/api/people/properties'), ('POST', '/api/account-onboarding/preview'),
                     ('POST', '/api/rules/catalogue/{catalogue_id}/check'),
                     ('POST', '/api/rules/catalogue/{catalogue_id}/effect')), LEFT_OUT),
    # A preview reports what each line would do; another revision and unknown people are findings, not refusals.
    ('POST', '/api/commands/preview'): {**LEFT_OUT, 'stale': (200, None), 'limited': ALL - roles('coordinator')},
    ('POST', '/api/account/password'): {'own_scope': dict.fromkeys(NEIGHBOURS, (409, 'ACCOUNT_NOT_MANAGED'))},
    ('POST', '/api/catalogue/preview'): {'allowed': ADMIN},  # a clinic; the route also previews records other roles edit
    ('POST', '/api/schedule/export'): {'limited': frozenset({'staff'})},  # a draft; staff download published rotas
    ('POST', '/api/timeline/preview'): {'limited': frozenset({'staff', 'programme_lead'})},  # not their own rotation or programme
    # A staged change is its author's.
    ('POST', '/api/bulk/staged/{staged_id}/reopen'): {'limited': ALL},
    # The review stamp belongs to the reviewer's department, whose own preview does not know these people.
    ('POST', '/api/account-onboarding/apply'): {'neighbours': dict.fromkeys(NEIGHBOURS, (409, 'STALE_PREVIEW'))},
    # An organisation-wide switch needs an administrator who also holds the installation role there.
    ('PUT', '/api/organisation/feature-flags/{flag_key}'): {**ELSEWHERE, 'together': True,
        'role_refusal': (403, 'ORGANISATION_ADMIN_REQUIRED')},
}


def test_every_write_route_has_a_valid_request_or_a_reason(h):
    routes = {(method, path) for method, path, _ in enumerate_routes(h.app)
              if method not in {'GET', 'MOUNT', 'WS'} and (method, path) not in PUBLIC_ROUTES}
    assert not set(ROUTES) & set(UNEXERCISED_WRITE_ROUTES), 'a route with a valid request needs no reason'
    assert not routes - set(ROUTES) - set(UNEXERCISED_WRITE_ROUTES), 'add a case to api_route_cases.py, or a reason'
    assert not (set(ROUTES) | set(UNEXERCISED_WRITE_ROUTES)) - routes, 'no such write route'
    assert set(EXPECTED) <= set(ROUTES), 'an expectation without its case'


@pytest.mark.parametrize('key', sorted(ROUTES), ids=' '.join)
def test_valid_write_is_refused_for_everyone_else_then_accepted(prepared, key):
    method, template = key
    world, case = prepared(ROUTES[key], method, template)

    def send(client, value, csrf):
        body, params, data = value['body'], value['params'], value['data']
        sent = {**case.options, **({'data': data} if data else {}), **({'json': body} if body is not None else {})}
        return client.request(method, template.format_map(value['path']), params=params,
                              **{**sent, 'headers': {**headers(world, client, csrf), **sent.get('headers', {})}})

    request = {'body': case.body, 'params': case.params, 'data': case.options.get('data'), 'path': case.path}
    stale = older(request)
    spec = WRITE_ROUTE_EXPECTATIONS[key]
    refuse_then_accept(world, case.role, request, stale if stale != request else None, send, Expected(
        **{'allowed': spec.allowed, 'reads': not spec.mutates, 'csrf': spec.csrf, **EXPECTED.get(key, {})}))
