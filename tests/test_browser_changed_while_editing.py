"""Shared changed-while-editing notice in the live browser: when another session saves settings while an admin has a
settings form open and dirty, the shared warning notice with Reload appears immediately (before Save) without dropping
unsaved edits; saving anyway still refuses STALE_REVISION without overwriting; Reload clears the notice and loads the
newer server state."""
import uuid

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE

from .test_browser import PAGE_LOAD_MS, browser, live_server, navigate, open_config, save_dialog, sign_in  # noqa: F401
from .test_browser_live_scopes import RECORD_PULSES

pytestmark = pytest.mark.browser


def send_command(page, kind, payload, target=None, revision=None):
    """Run a command from a second browser session against live_server so the live SSE stream pushes a pulse."""
    reply = page.evaluate("""async ([kind, payload, key, target, revision]) => {
        const csrf = document.cookie.split('; ').find(c => c.startsWith('rota_csrf=')).split('=')[1];
        const r = await fetch('/api/commands', {method: 'POST', headers: {'Content-Type': 'application/json',
            'X-CSRF-Token': csrf, 'Idempotency-Key': key}, body: JSON.stringify({kind, payload, target_id: target, expected_revision: revision})});
        return {status: r.status, body: await r.text()};}""", [kind, payload, str(uuid.uuid4()), target, revision])
    assert reply['status'] == 200, reply


def test_department_settings_shows_immediate_changed_notice_and_preserves_overwrite_protection(browser, live_server, h):
    other_ctx, other_page = sign_in(browser, live_server, 'admin')
    context, page = sign_in(browser, live_server, 'admin')
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        context.add_init_script(RECORD_PULSES)
        page.reload()
        expect(page.locator('#main[data-loaded-view]')).to_have_count(1, timeout=PAGE_LOAD_MS)
        open_config(page, 'Department settings')
        page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)

        pane = page.locator('.config-pane')
        dept_name = pane.get_by_label('Department name', exact=True)
        dept_name.fill('Local unsaved department name')
        expect(page.get_by_role('region', name='Unsaved changes')).to_be_visible()

        # Another session saves department settings while this form is open and dirty.
        me = h.get('admin', '/api/me')
        dept, org = me['department'], me['organisation']
        send_command(other_page, 'department.settings', {
            'department_name': 'Saved Elsewhere Department',
            'department_revision': dept['revision'],
            'organisation_name': org['name'],
            'timezone': org['timezone'],
            'week_start': org['week_start'],
            'reason': 'Updated from another session',
        }, dept['id'], org['revision'])

        # The shared notice with Reload appears immediately before clicking Save, and unsaved edits remain intact.
        notice = pane.locator('.notice.warning', has_text='Someone else changed the department settings')
        expect(notice).to_be_visible(timeout=15000)
        expect(notice).to_have_attribute('role', 'status')
        expect(notice.get_by_role('button', name='Reload', exact=True)).to_be_visible()
        expect(dept_name).to_have_value('Local unsaved department name')

        # Attempting to save against the stale revision is refused (no overwrite) and updates the same notice.
        page.get_by_role('region', name='Unsaved changes').get_by_role('button', name='Save settings', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save department settings')
        dialog.get_by_label('Reason', exact=True).fill('Attempt stale save')
        save_dialog(dialog, 'Save settings')
        expect(notice).to_be_visible()
        expect(notice).to_have_attribute('role', 'alert')
        expect(notice).to_contain_text('your changes here are not saved')
        expect(dept_name).to_have_value('Local unsaved department name')
        assert h.get('admin', '/api/me')['department']['name'] == 'Saved Elsewhere Department'

        # Clicking Reload loads the newer server state and clears the notice.
        notice.get_by_role('button', name='Reload', exact=True).click()
        expect(notice).to_have_count(0)
        expect(pane.get_by_label('Department name', exact=True)).to_have_value('Saved Elsewhere Department')
        assert errors == []
    finally:
        context.close()
        other_ctx.close()


def test_notifications_shows_immediate_changed_notice_and_reloads_fresh_state(browser, live_server, h):
    other_ctx, other_page = sign_in(browser, live_server, 'admin')
    context, page = sign_in(browser, live_server, 'admin')
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        context.add_init_script(RECORD_PULSES)
        page.reload()
        expect(page.locator('#main[data-loaded-view]')).to_have_count(1, timeout=PAGE_LOAD_MS)
        open_config(page, 'Notifications')
        page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)

        pane = page.locator('.config-pane')
        toggle = pane.get_by_role('switch', name='Alerts on phones and computers')
        initial = toggle.is_checked()
        toggle.click()
        expect(page.get_by_role('region', name='Unsaved changes')).to_be_visible()

        # Another session updates the department notification policy.
        status = h.get('admin', '/api/me/push')
        pol = status['policy']
        next_detail = 'event' if pol['lock_screen_detail'] != 'event' else 'generic'
        send_command(other_page, 'notification.policy.update', {
            'department_id': h.get('admin', '/api/me')['department']['id'],
            'push_enabled': pol['push_enabled'],
            'lock_screen_detail': next_detail,
            'event_defaults': pol['event_defaults'],
            'reason': 'Updated from another session',
        }, None, status['policy_revision'])

        # Shared notice appears immediately before Save, keeping the local toggle change until Reload.
        notice = pane.locator('.notice.warning', has_text='Someone else changed the notification settings')
        expect(notice).to_be_visible(timeout=15000)
        expect(notice).to_have_attribute('role', 'status')
        expect(toggle).to_be_checked(checked=not initial)

        # Saving anyway is refused as STALE_REVISION without overwriting the other session's lock-screen setting.
        page.get_by_role('region', name='Unsaved changes').get_by_role('button', name='Save…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save notifications')
        dialog.get_by_label('Reason', exact=True).fill('Attempt stale notification save')
        save_dialog(dialog, 'Save')
        expect(notice).to_have_attribute('role', 'alert')
        expect(notice).to_contain_text('your changes here are not saved')
        assert h.get('admin', '/api/me/push')['policy']['lock_screen_detail'] == next_detail

        # Reload fetches fresh policy state and clears the notice.
        notice.get_by_role('button', name='Reload', exact=True).click()
        expect(notice).to_have_count(0)
        expect(pane.get_by_role('switch', name='Alerts on phones and computers')).to_be_checked(checked=initial)
        expected_label = {'generic': 'Generic', 'event': 'Event', 'event_date': 'Event and date'}[next_detail]
        expect(pane.get_by_role('radio', name=expected_label, exact=True)).to_be_checked()
        assert errors == []
    finally:
        context.close()
        other_ctx.close()


def test_sign_in_settings_uses_shared_changed_notice_on_stale_revision(browser, live_server, h):
    h.client(INSTALLATION_ADMIN_ROLE)
    context, page = sign_in(browser, live_server, INSTALLATION_ADMIN_ROLE)
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        open_config(page, 'Sign-in')
        pane = page.locator('.config-pane')
        remember = pane.get_by_label('Remember me for (days)', exact=True)
        remember.fill('14')
        expect(page.get_by_role('region', name='Unsaved changes')).to_be_visible()

        # Another session saves sign-in settings first.
        other = h.client(INSTALLATION_ADMIN_ROLE).put(
            '/api/admin/auth-config',
            json={'expected_revision': 0, 'confirmed': True, 'reason': 'Elsewhere', 'remember_me_days': 45},
        )
        assert other.status_code == 200, other.text

        # Saving against the stale revision refuses overwrite and renders the shared alert notice with Reload.
        page.get_by_role('region', name='Unsaved changes').get_by_role('button', name='Save', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save sign-in settings')
        dialog.get_by_label('Reason', exact=True).fill('Attempt stale sign-in save')
        dialog.locator('.form-footer button[type=submit]').click()
        dialog.locator('.form-footer button[type=submit].armed').click()
        expect(dialog).to_be_hidden()

        notice = pane.locator('.notice.warning', has_text='Someone else changed the sign-in settings')
        expect(notice).to_be_visible()
        expect(notice).to_have_attribute('role', 'alert')
        expect(remember).to_have_value('14')
        assert h.client(INSTALLATION_ADMIN_ROLE).get('/api/admin/auth-config').json()['remember_me_days'] == 45

        notice.get_by_role('button', name='Reload', exact=True).click()
        expect(notice).to_have_count(0)
        expect(pane.get_by_label('Remember me for (days)', exact=True)).to_have_value('45')
        assert errors == []
    finally:
        context.close()
