"""Browser regression tests for role-gated built-in saved view presets across Schedule, People, Requests,
Rules, Insights (Fairness and Workload), Announcements, and Audit."""
from datetime import timedelta
import re

import pytest
from playwright.sync_api import expect

from packages.domain.time import now as clock_now
from .test_browser import browser, live_server, sign_in, navigate, toolbar, save_dialog  # noqa: F401

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
PHONE = {'width': 390, 'height': 844}


def _menu_radio_labels(menu):
    return [t.strip() for t in menu.get_by_role('menuitemradio').all_inner_texts()]


def _preset_names_in_builtin_group(menu):
    group = menu.get_by_role('group', name='Built-in')
    return [n.split('\n')[0].strip() for n in group.get_by_role('menuitemradio').all_inner_texts()]


def test_builtin_presets_across_all_seven_areas_and_reset(browser, live_server, h):
    """Coordinator and admin see and apply built-in presets across all 7 areas and cleanly reset back to default."""
    today = clock_now().date()
    soon = (today + timedelta(days=5)).isoformat()
    later = (today + timedelta(days=20)).isoformat()

    # Seed published rota (for Fairness, Workload, Schedule) and announcements (active + upcoming)
    w = h.workspace('Presets rota', soon, (today + timedelta(days=12)).isoformat())
    w = h.shift(w, f'{soon}T08:00:00+02:00', f'{soon}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    h.publish(w)

    h.configure('department_content', {
        'name': 'Current notice',
        'description': 'Active today',
        'active': True,
        'starts_on': (today - timedelta(days=1)).isoformat(),
        'ends_on': (today + timedelta(days=30)).isoformat(),
        'kind': 'announcement',
    })
    h.configure('department_content', {
        'name': 'Future notice',
        'description': 'Starts soon',
        'active': True,
        'starts_on': later,
        'ends_on': (today + timedelta(days=35)).isoformat(),
        'kind': 'announcement',
    })

    # Seed a waiting leave request so Requests presets have live data
    h.command('staff', 'request.create', {
        'person_id': h.seed['people'][0],
        'start': f'{soon}T00:00:00+02:00',
        'end': f'{soon}T23:59:00+02:00',
        'private_reason': 'Personal leave',
        'kind': 'leave',
    })

    # --- Coordinator journey: Schedule, People, Requests, Rules, Insights (Fairness & Workload), Announcements ---
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        # 1. Schedule
        navigate(page, f'schedule/week/{soon}')
        bar = page.locator('.planner-toolbar')
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        for label in ('Default view', 'People by rank', 'Needs cover', 'Compact weekly wall', 'Supervision and trainees'):
            assert label in names, names
        menu.get_by_role('menuitemradio', name='Compact weekly wall', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Compact weekly wall')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')

        # 2. People (coordinator sees rank/away/supervisors presets, NEVER Needs account invite)
        navigate(page, 'people')
        bar = page.locator('#main .dt-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        for label in ('Default view', 'Active staff by rank', 'Currently away', 'Supervisors and team leads'):
            assert label in names, names
        assert 'Needs account invite' not in names, names
        menu.get_by_role('menuitemradio', name='Active staff by rank', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Active staff by rank')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')

        # 3. Requests (both status views and presets appear together cleanly)
        navigate(page, 'requests')
        bar = page.locator('#main .dt-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        for label in ('Waiting for you', 'All requests', 'Pending approval (oldest first)',
                      'Affects published duties', 'Upcoming approved leave', 'Pending swaps'):
            assert label in names, names
        menu.get_by_role('menuitemradio', name='Pending approval (oldest first)', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Pending approval (oldest first)')
        toolbar(bar, 'Saved views').get_by_role('menuitemradio', name=re.compile(r'^Waiting for you')).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Waiting for you')

        # 4. Rules (presets present and Waiting for approval is never duplicated)
        navigate(page, 'rules')
        bar = page.locator('#main .dt-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        assert names.count('Waiting for approval') == 1, names
        for label in ('Mandatory safety rules', 'Advisory and cover targets', 'Self-approved and recently changed'):
            assert label in names, names
        menu.get_by_role('menuitemradio', name=re.compile(r'^Mandatory safety rules')).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Mandatory safety rules')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).not_to_have_text('Mandatory safety rules')

        # 5a. Insights › Fairness
        navigate(page, 'insights/fairness')
        bar = page.locator('#main .fx-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        for label in ('Default view', 'Grouped by rank', 'Variance from fair share'):
            assert label in names, names
        menu.get_by_role('menuitemradio', name='Grouped by rank', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Grouped by rank')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')

        # 5b. Insights › Workload
        navigate(page, 'insights/workload')
        bar = page.locator('#main .dt-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        for label in ('Default view', 'Grouped by rank', 'Overtime and extra duties'):
            assert label in names, names
        menu.get_by_role('menuitemradio', name='Grouped by rank', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Grouped by rank')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')

        # 6. Configuration › Announcements
        navigate(page, 'configuration/announcements')
        bar = page.locator('.config-pane .dt-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        for label in ('Default view', 'Current and active', 'Scheduled and expiring'):
            assert label in names, names
        menu.get_by_role('menuitemradio', name='Current and active', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Current and active')
        expect(page.locator('.config-pane')).to_contain_text('Current notice')
        expect(page.locator('.config-pane')).not_to_contain_text('Future notice')
        toolbar(bar, 'Saved views').get_by_role('menuitemradio', name='Scheduled and expiring', exact=True).click()
        expect(page.locator('.config-pane')).to_contain_text('Future notice')
        expect(page.locator('.config-pane')).not_to_contain_text('Current notice')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')
    finally:
        context.close()

    # --- Admin journey: People Needs account invite ---
    context, page = sign_in(browser, live_server, 'admin', viewport=DESKTOP)
    try:
        navigate(page, 'people')
        bar = page.locator('#main .dt-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        assert 'Needs account invite' in names, names
        with page.expect_response(lambda r: '/api/access' in r.url and r.status == 200):
            menu.get_by_role('menuitemradio', name='Needs account invite', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Needs account invite')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')
    finally:
        context.close()

    # --- Auditor journey: System › Audit log Changes only ---
    context, page = sign_in(browser, live_server, 'auditor', viewport=DESKTOP)
    try:
        # 7. System › Audit log
        navigate(page, 'system/audit')
        bar = page.locator('#main .dt-toolbar').first
        menu = toolbar(bar, 'Saved views')
        names = _preset_names_in_builtin_group(menu)
        assert names == ['Default view', 'Changes only'], names
        with page.expect_response(lambda r: '/api/audit?' in r.url and 'action' in r.url and r.status == 200) as resp:
            menu.get_by_role('menuitemradio', name='Changes only', exact=True).click()
        assert resp.value.status == 200
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Changes only')
        expect(page.locator('.audit-feed')).not_to_contain_text('signed in on')
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')
    finally:
        context.close()


def test_role_gating_hides_unpermitted_presets(browser, live_server, h):
    """Restricted roles never see presets backed by unpermitted fields (planner-only, Needs account invite, etc.)."""
    today = clock_now().date()
    soon = (today + timedelta(days=5)).isoformat()
    w = h.workspace('Gating rota', soon, (today + timedelta(days=12)).isoformat())
    w = h.shift(w, f'{soon}T08:00:00+02:00', f'{soon}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    h.publish(w)

    # Regular staff member
    context, page = sign_in(browser, live_server, 'staff', viewport=DESKTOP)
    try:
        navigate(page, f'schedule/week/{soon}')
        bar = page.locator('.planner-toolbar')
        names = _preset_names_in_builtin_group(toolbar(bar, 'Saved views'))
        assert 'Default view' in names and 'Compact weekly wall' in names
        for forbidden in ('People by rank', 'Needs cover', 'Supervision and trainees'):
            assert forbidden not in names, names

        navigate(page, 'people')
        bar = page.locator('#main .dt-toolbar').first
        names = _preset_names_in_builtin_group(toolbar(bar, 'Saved views'))
        assert names == ['Default view'], names
        for forbidden in ('Active staff by rank', 'Currently away', 'Supervisors and team leads', 'Needs account invite', 'Where is everyone'):
            assert forbidden not in names, names
    finally:
        context.close()

    # Auditor on Requests only sees proposed person facts, never leave or swaps
    context, page = sign_in(browser, live_server, 'auditor', viewport=DESKTOP)
    try:
        navigate(page, 'requests')
        bar = page.locator('#main .dt-toolbar').first
        names = _preset_names_in_builtin_group(toolbar(bar, 'Saved views'))
        assert 'Pending approval (oldest first)' in names, names
        for forbidden in ('Affects published duties', 'Upcoming approved leave', 'Pending swaps'):
            assert forbidden not in names, names
    finally:
        context.close()


def test_presets_preserve_custom_saved_views_and_defaults(browser, live_server, h):
    """Applying a built-in preset and resetting never corrupts custom saved views or personal/department defaults."""
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'people')
        bar = page.locator('#main .dt-toolbar').first
        # Create a custom saved view and set it as personal default
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='New view…', exact=True).click()
        form = page.get_by_role('dialog', name='New view')
        form.get_by_label('View name', exact=True).fill('Custom roster')
        save_dialog(form, 'Save view')
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Custom roster')
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and (r.request.post_data_json or {}).get('kind') == 'table_view.set_default') as defaulted:
            toolbar(bar, 'Saved views').get_by_role('menuitem', name='Set as my default', exact=True).click()
        assert defaulted.value.status == 200
        expect(toolbar(bar, 'Saved views').get_by_role('menuitemradio', name='Custom roster Desktop default')).to_be_visible()

        # Switch to a built-in preset, then reset, then reload to confirm personal default stayed intact
        toolbar(bar, 'Saved views').get_by_role('menuitemradio', name='Active staff by rank', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Active staff by rank')
        # A non-first built-in preset cannot directly be set as default without saving first
        expect(toolbar(bar, 'Saved views').get_by_role('menuitem', name='Set as my default')).to_have_count(0)
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='Reset to default', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Default view')
        # Custom view is still listed and intact
        expect(toolbar(bar, 'Saved views').get_by_role('group', name='Mine').get_by_role('menuitemradio', name=re.compile(r'^Custom roster'))).to_be_visible()
        page.reload()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Custom roster')
    finally:
        context.close()


@pytest.mark.parametrize('scheme', ['light', 'dark'])
@pytest.mark.parametrize('viewport', [DESKTOP, PHONE], ids=['desktop1440', 'phone390'])
def test_presets_layout_no_overflow_on_desktop_and_phone(browser, live_server, h, scheme, viewport):
    """Selecting built-in presets on desktop (1440) and phone (390) in light and dark themes causes zero horizontal overflow."""
    today = clock_now().date()
    soon = (today + timedelta(days=5)).isoformat()
    w = h.workspace('Responsive rota', soon, (today + timedelta(days=12)).isoformat())
    w = h.shift(w, f'{soon}T08:00:00+02:00', f'{soon}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    h.publish(w)

    context, page = sign_in(browser, live_server, 'coordinator', viewport=viewport)
    try:
        page.emulate_media(color_scheme=scheme)
        # Schedule: Compact weekly wall works on both desktop and phone
        navigate(page, f'schedule/week/{soon}')
        bar = page.locator('.planner-toolbar')
        toolbar(bar, 'Saved views').get_by_role('menuitemradio', name='Compact weekly wall', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Compact weekly wall')
        expect(bar.locator('.dt-saved .dt-tool-label')).to_be_visible()
        overflow = page.evaluate('document.documentElement.scrollWidth - window.innerWidth')
        assert overflow <= 1, f'Schedule overflow {overflow}px ({scheme}, {viewport})'

        # Requests: Pending approval (oldest first) works on both desktop and phone
        navigate(page, 'requests')
        bar = page.locator('#main .dt-toolbar').first
        toolbar(bar, 'Saved views').get_by_role('menuitemradio', name='Pending approval (oldest first)', exact=True).click()
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Pending approval (oldest first)')
        expect(bar.locator('.dt-saved .dt-tool-label')).to_be_visible()
        overflow = page.evaluate('document.documentElement.scrollWidth - window.innerWidth')
        assert overflow <= 1, f'Requests overflow {overflow}px ({scheme}, {viewport})'
    finally:
        context.close()
