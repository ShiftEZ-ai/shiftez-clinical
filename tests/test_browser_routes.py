"""Addresses that name a tab or section: role-restricted routes show the consistent Restricted page refusal, turned-off
features show Not available, and nonexistent tabs say so (LIVE-10, LIVE-25, S-32)."""
import pytest
from playwright.sync_api import expect

from .governance_support import developer, identity
from .test_browser import browser, live_server, sign_in, navigate  # noqa: F401
from .test_browser_phone_scope import PHONE

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('address,said', [
    pytest.param('system/audit', 'Restricted page', id='system/audit-You can\u2019t open that tab'),  # restricted tab
    ('system/no-such-tab', 'That tab doesn’t exist'),       # a tab the page does not have
    ('configuration/no-such-section', 'That tab doesn’t exist'),
])
def test_inaccessible_tab_address_explains(browser, live_server, h, address, said):
    role = 'admin' if address.startswith('configuration') else 'coordinator'
    context, page = sign_in(browser, live_server, role)
    try:
        navigate(page, 'home')
        page.evaluate('a => location.hash = a', address)
        if said == 'Restricted page':
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
            expect(page.get_by_role('heading', name='Restricted page', exact=True)).to_be_visible()
            expect(page.locator('#main')).to_contain_text('needs another role')
            expect(page.locator('#toast-tray').get_by_text('You can’t open that tab', exact=False)).to_have_count(0)
            assert page.evaluate('location.hash') == '#' + address
        else:
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', address.split('/')[0])
            expect(page.locator('#toast-tray').get_by_text(said, exact=False)).to_be_visible()
            assert address.split('/')[1] not in page.url  # the address now names what is shown
    finally:
        context.close()


def test_role_restricted_routes_and_disabled_features_use_consistent_refusals(browser, live_server, h):
    """S-32: every role sees Restricted page for role-restricted tabs/sections (no redirects into other tabs or phone
    desktop notices), and an admin with Developer sees Not available when AI provider is off."""
    # Coordinator: restricted System tab and Configuration section show Restricted page, never redirect with a toast.
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        for address in ('system/audit', 'configuration/department'):
            page.evaluate('a => location.hash = a', address)
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
            expect(page.get_by_role('heading', name='Restricted page', exact=True)).to_be_visible()
            expect(page.locator('#toast-tray').get_by_text('You can’t open that tab', exact=False)).to_have_count(0)
    finally:
        context.close()

    # Approver on phone: restricted System tab shows Restricted page (never redirects to Bulk editor or Best on desktop).
    context, page = sign_in(browser, live_server, 'approver', PHONE, phone_notice=True)
    try:
        for address in ('system/audit', 'configuration'):
            page.evaluate('a => location.hash = a', address)
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
            expect(page.get_by_role('heading', name='Restricted page', exact=True)).to_be_visible()
            expect(page.get_by_role('heading', name='Best on a desktop', exact=True)).to_have_count(0)
    finally:
        context.close()

    # Admin holding Auditor and Developer: AI provider while score checking is off shows Not available, not a tab toast.
    dev_user = developer(h)
    identity(h, 'admin_dev_auditor', ['admin', 'auditor', 'operator'], h.seed['people'][0])
    assert dev_user  # ensures operator/developer role path exists
    context, page = sign_in(browser, live_server, 'admin_dev_auditor')
    try:
        page.evaluate('location.hash = "configuration/ai-provider"')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'unavailable')
        expect(page.get_by_role('heading', name='Not available', exact=True)).to_be_visible()
        expect(page.locator('#main')).to_contain_text('Score checking is off for this department.')
        expect(page.locator('#toast-tray').get_by_text('You can’t open that tab', exact=False)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('address', ['__proto__', 'hasOwnProperty', 'constructor', 'toString'])
@pytest.mark.parametrize('first_load', [True, False], ids=['first-load', 'hash-navigation'])
def test_object_member_address_shows_home_without_errors(browser, live_server, h, address, first_load):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        page_errors, console_errors = [], []
        page.on('pageerror', lambda error: page_errors.append(str(error)))
        page.on('console', lambda message: console_errors.append(message.text) if message.type == 'error' else None)
        if first_load:
            page.goto(live_server + '/#' + address)
        else:
            page.evaluate('address => location.hash = address', address)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        expect(page.locator('#toast-tray').get_by_text(
            'That link doesn’t open a page here, so Home is shown.', exact=True)).to_be_visible()
        expect(page).to_have_url(live_server + '/#home')
        assert page_errors == []
        assert console_errors == []
    finally:
        context.close()


@pytest.mark.parametrize('address,target', [('planner', 'schedule'), ('directory', 'people')])
@pytest.mark.parametrize('first_load', [True, False], ids=['first-load', 'hash-navigation'])
def test_function_and_string_aliases_still_open_their_page(browser, live_server, h, address, target, first_load):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page_errors, console_errors = [], []
        page.on('pageerror', lambda error: page_errors.append(str(error)))
        page.on('console', lambda message: console_errors.append(message.text) if message.type == 'error' else None)
        if first_load:
            page.goto(live_server + '/#' + address)
        else:
            page.evaluate('address => location.hash = address', address)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', target)
        assert page.evaluate('location.hash.split(/[/?]/)[0]') == '#' + target
        expect(page.locator('#toast-tray').get_by_text(
            'That link doesn’t open a page here, so Home is shown.', exact=True)).to_have_count(0)
        assert page_errors == []
        assert console_errors == []
    finally:
        context.close()
