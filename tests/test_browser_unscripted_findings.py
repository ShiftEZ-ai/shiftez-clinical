"""Browser regressions for unscripted smaller findings (issue 2137):
- Duty type form groups into four steps with long explanations behind ⓘ.
- Setup progress count stays identical across Home, sidebar, Configuration nav and Setup guide.
- Rule-line picker wraps kind chips on desktop and omits repeated "Person" suffixes.
- Rules legends only show min/max/target notation symbols that are actually rendered.
- Auto-schedule toasts lift above a stacked panel rather than covering it.
- Fairness score bars label lost points with "pts" instead of bare "-100.0".
- Exports for an unlinked admin still offers a path to personal calendar subscription.
- Phone Fix list date chips open an inline session card for non-assignable findings.
- Requests wish-calendar tool shows a visible label on desktop.
- Empty Add session panel never fires 422 /api/planner/preview or 404 /lead-context.
"""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, open_config, sign_in, wait_until  # noqa: F401
from .test_browser_rule_catalogue import catalogue_rule, flag, line

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
PHONE = {'width': 390, 'height': 844}


def test_duty_type_form_groups_into_four_steps_with_help_behind_info(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', viewport=DESKTOP)
    try:
        open_config(page, 'Duty types')
        page.get_by_role('button', name='New duty type', exact=True).click()
        dialog = page.get_by_role('dialog', name='New duty type', exact=True)
        expect(dialog.locator('.stepper .step-link')).to_have_text([
            '1Basics', '2Staffing', '3Roles & counting', '4Impact check',
        ])
        expect(dialog.locator('details')).to_have_count(0)
        expect(dialog.locator('small.hint').filter(has_text='Set hours: every session')).to_have_count(0)
        expect(dialog.locator('small.hint').filter(has_text='Colours this duty on the schedule')).to_have_count(0)
        expect(dialog.get_by_role('button', name='About Session ends')).to_have_attribute(
            'data-tip', re.compile('Set hours: every session'))
        expect(dialog.get_by_role('button', name='About Colour')).to_have_attribute(
            'data-tip', re.compile('Colours this duty on the schedule'))
    finally:
        context.close()


def test_setup_count_matches_across_home_sidebar_and_configuration(browser, live_server, h):
    # Add a service without opening hours so setup is incomplete for both admin (Home + sidebar + Configuration)
    # and coordinator (sidebar + Setup guide).
    h.configure('services', {'name': 'Unscheduled clinic', 'starts_on': '2020-01-01', 'mode': 'physical', 'calendar_id': None})
    context, page = sign_in(browser, live_server, 'admin', viewport=DESKTOP)
    try:
        navigate(page, 'home')
        setup_card = page.locator('#main .setup-card h2')
        expect(setup_card).to_be_visible()
        m = re.search(r'Setup (\d+) of (\d+)', setup_card.text_content() or '')
        assert m, setup_card.text_content()
        expected = f'{m.group(1)}/{m.group(2)}'
        sidebar_badge = page.locator('#department-nav [data-route="configuration"] .nav-count')
        expect(sidebar_badge).to_have_text(expected)

        navigate(page, 'configuration/setup')
        config_nav_count = page.locator('.config-nav [data-section="setup"] .nav-count-muted')
        ring = page.locator('#main .setup-ring')
        expect(config_nav_count).to_have_text(expected)
        expect(ring).to_contain_text(expected)
        expect(sidebar_badge).to_have_text(expected)

        open_config(page, 'Locations')
        expect(config_nav_count).to_have_text(expected)
        expect(sidebar_badge).to_have_text(expected)
    finally:
        context.close()

    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'home')
        sidebar_badge = page.locator('#department-nav [data-route="configuration"] .nav-count')
        expect(sidebar_badge).to_have_text(expected)
        navigate(page, 'configuration/setup')
        expect(page.locator('.config-nav [data-section="setup"] .nav-count-muted')).to_have_text(expected)
        expect(page.locator('#main .setup-ring')).to_contain_text(expected)
        expect(sidebar_badge).to_have_text(expected)
    finally:
        context.close()


def test_rule_line_picker_wraps_chips_and_omits_repeated_person_suffix(browser, live_server, h):
    flag(h)
    catalogue_rule(h, 'duties_per_month', [line({'max': {'value': 8, 'level': 'mandatory'}}, note='Base')])
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'rules/duties_per_month')
        page.locator('.rc-new-line').click()
        picker = page.locator('.picker')
        expect(picker).to_be_visible()
        chips = picker.locator('.picker-chips')
        expect(chips).to_be_visible()
        chip_box = chips.evaluate(
            'el => ({sw: el.scrollWidth, cw: el.clientWidth, wrap: getComputedStyle(el).flexWrap})'
        )
        assert chip_box['wrap'] == 'wrap', chip_box
        assert chip_box['sw'] <= chip_box['cw'] + 1, chip_box

        # Selecting the Person chip shows each person cleanly without "· Person" or a trailing "Person" group label.
        chips.get_by_role('button', name=re.compile(r'^Person\b')).click()
        rows = picker.locator('.picker-row')
        expect(rows.first).to_be_visible()
        texts = rows.all_text_contents()
        assert texts and all('Person' not in t for t in texts), texts
        assert all('·' not in t for t in texts), texts
    finally:
        context.close()


def test_rules_legend_only_shows_symbols_actually_rendered(browser, live_server, h):
    # Remove any seeded policies and create only a restriction rule (no min, max, or target symbols at all).
    for p in h.get('coordinator', '/api/catalogues')['policies']:
        if p['status'] == 'active':
            h.command('approver', 'policy.retire', {'reason': 'Clean legend test'}, target=p['id'],
                      revision=p['revision'])
    h.policy({'kind': 'restriction', 'weekdays': [4], 'start_time': '08:00', 'end_time': '12:00'})
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'rules')
        legend = page.locator('.rl-legend')
        expect(legend).to_be_visible()
        expect(legend).not_to_contain_text('Minimum')
        expect(legend).not_to_contain_text('maximum')
        expect(legend).not_to_contain_text('target')
    finally:
        context.close()

    # Adding a min_rest rule (uses ≥ only, no ≤ or →) shows Minimum only, never ≤ maximum or → target.
    h.policy({'kind': 'min_rest', 'hours': 11})
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'rules')
        legend = page.locator('.rl-legend')
        expect(legend).to_be_visible()
        expect(legend).to_contain_text('Minimum')
        expect(legend).not_to_contain_text('maximum')
        expect(legend).not_to_contain_text('target')
    finally:
        context.close()


def test_autoschedule_toast_does_not_overlap_stacked_panel(browser, live_server, h):
    w = h.workspace('Toast overlap draft')
    h.shift(w, people=[])
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1024, 'height': 800})
    try:
        navigate(page, f'schedule?edit={w["id"]}')
        page.get_by_role('button', name='Auto-schedule', exact=True).click()
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()
        page.evaluate("""async () => {
            const {notify} = await window.importBundle('dom.js');
            notify('Draft saved.', 'success');
        }""")
        toast = page.locator('#toast-tray .toast').first
        expect(toast).to_be_visible()
        wait_until(page, lambda: page.evaluate("""() => {
            const p = document.querySelector('#auto-panel')?.getBoundingClientRect();
            const t = document.querySelector('#toast-tray')?.getBoundingClientRect();
            if (!p || !t || !p.height || !t.height) return false;
            return t.bottom <= p.top + 1 || t.top >= p.bottom - 1 || t.right <= p.left + 1 || t.left >= p.right - 1;
        }"""), 'toast overlaps stacked auto-schedule panel')
    finally:
        context.close()


def test_fairness_score_bars_label_lost_points_with_pts(browser, live_server, h):
    duty = h.configure('assignment_types', {
        'name': 'Advisory cover duty', 'starts_on': '2020-01-01',
        'definition': {'purpose': 'staffed', 'requirements': [{'from_minute': 0, 'minimum': 0, 'target': 2}]},
    })['record']
    w2 = h.workspace('Fairness score units')
    w2 = h.shift(w2, typ=duty['id'], people=[])['workspace']
    h.publish(w2)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'insights/fairness')
        bars = page.locator('.fx-score .score-bars')
        expect(bars).to_be_visible()
        text = bars.text_content() or ''
        assert not re.search(r'−\d+\.\d(?!\s*pts)', text), text
        if '−' in text:
            assert 'pts' in text, text
    finally:
        context.close()


def test_unlinked_admin_exports_shows_personal_calendar_subscription_guidance(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', viewport=DESKTOP)
    try:
        navigate(page, 'insights/exports')
        expect(page.get_by_role('heading', name='Nothing published yet', exact=True)).to_be_visible()
        sub = page.locator('#main .panel.subscription-unlinked')
        expect(sub.get_by_role('heading', name='Personal calendar subscription', exact=True)).to_be_visible()
        link_btn = sub.get_by_role('button', name='Open Access & approvals', exact=True)
        expect(link_btn).to_be_visible()
        link_btn.click()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'access')
    finally:
        context.close()


def test_phone_fix_list_date_chip_opens_session_box_for_non_assignable_finding(browser, live_server, h):
    w = h.workspace('Phone fix chip draft')
    p = h.seed['people'][0]
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[p])['workspace']
    w = h.shift(w, start='2026-10-05T09:00:00+02:00', end='2026-10-05T13:00:00+02:00', people=[p])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        navigate(page, f'schedule/issues?draft={w["id"]}')
        chip = page.locator('#main .fix-chip').first
        expect(chip).to_be_visible()
        chip.click()
        box = page.locator('#main .fix-session-box')
        expect(box).to_be_visible()
        expect(box.get_by_role('button', name='Edit session', exact=True)).to_be_visible()
        expect(box.get_by_role('button', name='Open on schedule', exact=True)).to_be_visible()
        box.get_by_role('button', name='Edit session', exact=True).click()
        expect(page.locator('.dock-panel').get_by_role('heading', name='Edit session and participants', exact=True)).to_be_visible()
    finally:
        context.close()


def test_requests_wish_calendar_has_visible_label_on_desktop(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', viewport=DESKTOP)
    try:
        navigate(page, 'requests')
        btn = page.locator('#main .request-wishes').get_by_role('button', name='Wish calendar', exact=True)
        expect(btn).to_be_visible()
        label = btn.locator('.dt-tool-label')
        expect(label).to_have_text('Wish calendar')
        box = label.bounding_box()
        assert box and box['width'] > 40 and box['height'] > 10, box
    finally:
        context.close()


def test_empty_session_panel_does_not_fire_422_preview_or_404_lead_context(browser, live_server, h):
    for svc in h.get('admin', '/api/catalogues')['services']:
        if svc['active']:
            h.command('admin', 'catalogue.update', {
                'catalogue': 'services',
                'value': {**{k: svc[k] for k in ('name', 'description', 'starts_on', 'ends_on', 'mode', 'calendar_id', 'colour', 'short_code')}, 'active': False},
                'reason': 'Empty clinic test',
            }, target=svc['id'], revision=svc['revision'])
    w = h.workspace('Empty session panel draft')
    bad_responses = []
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    page.on('response', lambda r: bad_responses.append((r.status, r.url)) if r.status >= 400 and ('/api/planner/preview' in r.url or '/lead-context' in r.url) else None)
    try:
        navigate(page, f'schedule?edit={w["id"]}')
        page.get_by_role('button', name='Add session', exact=True).first.click()
        panel = page.locator('.dock-panel')
        expect(panel.get_by_role('heading', name='Add session', exact=True)).to_be_visible()
        expect(panel.locator('.missing-setup')).to_be_visible()
        start_input = panel.get_by_label('Session start', exact=True)
        start_input.fill(f'{w["starts_on"]}T09:00')
        start_input.dispatch_event('change')
        expect(panel.locator('.notice.error')).to_have_count(0)
        assert not bad_responses, bad_responses
    finally:
        context.close()
