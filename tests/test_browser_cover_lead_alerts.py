"""Department cover settings and the issued duty destination through the application UI."""
from datetime import timedelta
import re

import pytest
from playwright.sync_api import expect

from apps.worker import main as worker
from packages.contracts import schemas as s
from packages.domain.time import aware
from .clock_support import freeze_clock
from .test_browser import browser, department_tab, live_server, open_config, sign_in  # noqa: F401
from .test_cover_lead_alerts import cover_notes, issued, record_absence, reopen


pytestmark = pytest.mark.browser


def test_department_cover_lead_times_validate_save_reload_and_undo(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Department settings')
        department_tab(page, 'Advanced')
        pane = page.locator('.config-pane')
        hours = pane.get_by_label('Cover alert lead times (hours)', exact=True)
        defaults = ', '.join(map(str, s.COVER_ALERT_LEAD_TIMES['default']))
        expect(hours).to_have_value(defaults)
        save = pane.get_by_role('button', name='Save settings', exact=True)
        hours.fill('3, 3')
        save.click()
        expect(hours).to_have_attribute('aria-invalid', 'true')
        expect(page.get_by_role('dialog')).to_have_count(0)
        hours.fill('3, 36')
        save.click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason', exact=True).fill('Cover lead times for this department')
        dialog.get_by_role('button', name='Save settings', exact=True).click()
        expect(hours).to_have_value('36, 3')
        page.get_by_role('button', name='Undo', exact=True).click()
        expect(hours).to_have_value(defaults)
        page.reload()
        department_tab(page, 'Advanced')
        expect(hours).to_have_value(defaults)
        assert h.get('admin', '/api/me')['department']['cover_alert_lead_hours'] == s.COVER_ALERT_LEAD_TIMES['default']
    finally:
        context.close()


def test_cover_alert_link_opens_the_published_duty_amendment_panel(browser, live_server, h, monkeypatch):
    start, end = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'
    now = aware('2026-10-03T10:00:00Z')
    freeze_clock(monkeypatch, lambda: now)
    _, duty = issued(h, start, end)
    record_absence(h, start, end)
    now = aware(start) - timedelta(hours=24)
    reopen(h, 'coordinator')
    worker.dispatch_pending(h.app.state.engine)
    [note] = cover_notes(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.clock.set_system_time(now)
        page.goto(live_server + '/n/' + note['id'])
        expect(page).to_have_url(re.compile(r'[#]schedule/week/'))
        assert note['link']['shift_id'] == duty
        panel = page.locator('aside.side-panel.dock-panel')
        expect(panel).to_be_visible()
        expect(panel.get_by_role('button', name='Add a person', exact=True)).to_be_visible()
    finally:
        context.close()
