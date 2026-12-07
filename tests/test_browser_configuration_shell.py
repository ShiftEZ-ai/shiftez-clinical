"""Configuration shell (audit C-01–C-05, C-32, C-35, C-36): no section carries a tagline; what a kind is for is said once,
from one registry, in its empty state (with the one action that adds it) and on its Setup guide step; nav buttons and
the pane carry stable hooks; Names & codes has no count. Admin, 1440 light and 390 dark."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate  # noqa: F401

pytestmark = pytest.mark.browser
VIEWS = [pytest.param({'width': 1440, 'height': 900}, 'light', id='1440-light'),
         pytest.param({'width': 390, 'height': 844}, 'dark', id='390-dark')]
REGISTRY = "async () => (await window.importBundle('config_kinds.js')).CONFIG_KINDS"


def expect_coordinator_sections(page, h):
    """Match every section to the server's edit permits, keeping settings admin-only."""
    kinds = page.evaluate(REGISTRY)
    registry = h.get('coordinator', '/api/contracts')['bulk_collections']
    roles = set(h.get('coordinator', '/api/me')['roles'])
    sections = {'setup', 'scheduling_groups', 'auto_schedule'}
    for kind, spec in kinds.items():
        actions = registry.get(kind, {}).get('actions', {})
        edit = next((actions[name] for name in ('edit', 'update', 'update_dates', 'propose') if name in actions), {})
        if spec.get('group') and not spec.get('settings') and roles.intersection(edit.get('roles', [])):
            sections.add(kind)
    nav = page.get_by_role('navigation', name='Configuration sections')
    expect(nav.locator('[data-section]')).to_have_count(len(sections))
    for kind in kinds:
        expect(nav.locator(f'[data-section="{kind}"]')).to_have_count(int(kind in sections))
    return {kind: spec for kind, spec in kinds.items() if kind in sections}


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_sections_have_no_tagline_and_empty_lists_say_what_they_are_for(browser, live_server, h, view, scheme):
    context, page = sign_in(browser, live_server, 'admin', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, 'configuration/locations')
        kinds = page.evaluate(REGISTRY)
        nav = page.locator('.config-nav')
        sections = nav.locator('[data-section]').evaluate_all('bs => bs.map(b => b.dataset.section)')
        assert {'assignment_types', 'locations', 'names', 'tags', 'department', 'auto_schedule'} <= set(sections)
        expect(nav.locator('[data-section=names] .nav-count-muted')).to_have_count(0)  # not a list of records
        empties = []
        for kind in sections:
            if kind in ('setup', 'integrations'):
                continue
            nav.locator(f'[data-section="{kind}"]').click()
            pane = page.locator(f'.config-pane[data-kind="{kind}"]')
            expect(pane.locator(':scope > .section-head h2')).to_have_text(kinds[kind]['label'])
            expect(pane.locator(':scope > .section-head p.muted')).to_have_count(0)  # no tagline under any title
            state = pane.locator('.empty-state')
            if state.count():
                empties.append(kind)
                expect(state.locator('p')).to_have_text(kinds[kind]['purpose'])
                expect(state).not_to_contain_text('Nothing has been added here yet')
                create = kinds[kind].get('create') or 'New ' + kinds[kind]['singular']  # config_kinds.createLabel (maintenance)
                expect(state.get_by_role('button', name=create, exact=True)).to_be_visible()
                expect(pane.locator('.section-head').get_by_role('button', name=create, exact=True)).to_have_count(0)
        assert empties, 'the seed has at least one empty list (its empty state is what this checks)'
    finally:
        context.close()


def test_empty_tags_follow_the_same_empty_state(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        page.route('**/api/catalogues*', h.route_json('admin', '/api/catalogues', lambda body: {
            **body, 'tags': [], 'tag_members': []}))
        navigate(page, 'configuration/tags')
        purpose = page.evaluate("async () => (await window.importBundle('config_kinds.js')).purposeOf('tags')")
        pane = page.locator('.config-pane[data-kind="tags"]')
        expect(pane.locator('.empty-state p')).to_have_text(purpose)
        expect(pane.locator('.empty-state').get_by_role('button', name='New tag', exact=True)).to_be_visible()
        expect(pane.locator('.section-head').get_by_role('button', name='New tag', exact=True)).to_have_count(0)
    finally:
        context.close()


def test_setup_guide_steps_use_the_same_purpose_and_no_hero_line(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/setup')
        kinds = page.evaluate(REGISTRY)
        guide = page.locator('.config-pane[data-kind="setup"]')
        expect(guide.locator('.setup-hero p')).to_have_count(0)  # ring and title only
        expect(guide.locator('.setup-step').filter(has_text=kinds['locations']['purpose'])).to_have_count(1)
        expect(guide.locator('.setup-step').get_by_text('Shown under Notices on Home.', exact=True)).to_have_count(1)
        expect(guide).not_to_contain_text('on the overview')
    finally:
        context.close()


def test_settings_pages_share_tabs_and_weights_show_their_share(browser, live_server):
    """C-06, C-08, C-09, C-10: Department settings in tabs like Auto-schedule & scoring; a wrong value on a hidden tab
    opens that tab; the five weights sit in one row, each with its share; the group help is a 24 px target."""
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/department')
        pane = page.locator('.config-pane[data-kind=department]')
        tabs = pane.get_by_role('tablist', name='Department settings')
        expect(tabs.get_by_role('tab')).to_have_text(['General', 'Swaps', 'Announcements', 'Governance', 'Advanced'])
        expect(pane.get_by_label('Department name', exact=True)).to_be_visible()
        tabs.get_by_role('tab', name='Swaps', exact=True).click()
        pane.get_by_label('Open swap offers per person', exact=True).fill('0')  # below the minimum
        tabs.get_by_role('tab', name='General', exact=True).click()
        pane.get_by_role('button', name='Save settings', exact=True).click()
        expect(tabs.get_by_role('tab', name='Swaps', exact=True)).to_have_attribute('aria-selected', 'true')
        expect(page.get_by_role('dialog')).to_have_count(0)  # nothing is sent while a value is wrong
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/auto_schedule')
        weights = page.locator('.config-pane[data-kind=auto_schedule] .score-weights')
        boxes = weights.locator('.field').evaluate_all('fs => fs.map(f => Math.round(f.getBoundingClientRect().top))')
        assert len(boxes) == 5 and len(set(boxes)) == 1, boxes  # one row of five
        expect(weights.locator('.weight-share')).to_have_count(5)
        size = weights.locator('legend .score-help').evaluate('b => [b.offsetWidth, b.offsetHeight]')
        assert size[0] >= 24 and size[1] >= 24, size
        fill = page.get_by_label('Fill priorities', exact=True)
        assert fill.evaluate('s => s.scrollWidth <= s.clientWidth + 1')  # its value is not cut
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_configuration_nav_keeps_active_section_in_view_without_layout_shift(browser, live_server, view, scheme):
    """S-25: opening a lower Configuration section reveals [aria-current=page] inside .config-nav on desktop and phone
    without jumping the outer window or shifting the pane/heading across short and tall sections."""
    context, page = sign_in(browser, live_server, 'admin', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        for slug, kind in (('announcements', 'department_content'), ('notifications', 'notifications'), ('event-types', 'event_types')):
            navigate(page, f'configuration/{slug}')
            expect(page.locator(f'.config-pane[data-kind="{kind}"]')).to_be_visible()
            nav_state = page.evaluate("""() => {
                const nav = document.querySelector('.config-nav');
                const active = nav?.querySelector('[aria-current="page"]');
                const nr = nav.getBoundingClientRect(), ar = active.getBoundingClientRect();
                return {
                    inX: ar.left >= nr.left - 1 && ar.right <= nr.right + 1,
                    inY: ar.top >= nr.top - 1 && ar.bottom <= nr.bottom + 1,
                    winY: Math.round(window.scrollY),
                    section: active.dataset.section,
                };
            }""")
            assert nav_state['section'] == kind and nav_state['inX'] and nav_state['inY'], nav_state
            assert nav_state['winY'] == 0, nav_state

        if view['width'] >= 1024:
            boxes = {}
            for kind in ('locations', 'department', 'times_of_day', 'notifications', 'auto_schedule', 'event_types'):
                page.locator(f'.config-nav [data-section="{kind}"]').click()
                pane = page.locator(f'.config-pane[data-kind="{kind}"]')
                expect(pane.locator(':scope > .section-head h2')).to_be_visible()
                boxes[kind] = page.evaluate("""() => {
                    const nav = document.querySelector('.config-nav').getBoundingClientRect();
                    const pane = document.querySelector('.config-pane').getBoundingClientRect();
                    const h2 = document.querySelector('.config-pane > .section-head h2').getBoundingClientRect();
                    return {navLeft: Math.round(nav.left), paneLeft: Math.round(pane.left),
                            paneWidth: Math.round(pane.width), h2Top: Math.round(h2.top)};
                }""")
            for key in ('navLeft', 'paneLeft', 'paneWidth', 'h2Top'):
                values = [b[key] for b in boxes.values()]
                assert max(values) - min(values) <= 1, f'{key} shifted across sections: {boxes}'
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_help_icons_stay_inline_beside_labels_without_wrapping_underneath(browser, live_server, view, scheme):
    """S-26: contextual help buttons stay inline beside their field labels and legends instead of wrapping onto a
    separate line underneath them, on both desktop and phone."""
    context, page = sign_in(browser, live_server, 'admin', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, 'configuration/department')
        pane = page.locator('.config-pane[data-kind=department]')
        tabs = pane.get_by_role('tablist', name='Department settings')

        def check_inline_help(scope):
            bad = scope.evaluate("""root => {
                const issues = [];
                for (const btn of root.querySelectorAll('.field-head > button[data-help]')) {
                    const br = btn.getBoundingClientRect();
                    if (!br.width || !br.height) continue;
                    const label = btn.previousElementSibling;
                    const lr = label.getBoundingClientRect();
                    if (br.top >= lr.bottom - 1) issues.push({label: label.textContent.trim(), lr: lr.toJSON(), br: br.toJSON()});
                }
                for (const btn of root.querySelectorAll('legend button[data-help]')) {
                    const br = btn.getBoundingClientRect();
                    if (!br.width || !br.height) continue;
                    const tail = btn.closest('.help-tail');
                    const tr = tail ? tail.getBoundingClientRect() : btn.parentElement.getBoundingClientRect();
                    if (!tail || br.top >= tr.bottom || Math.abs((br.top + br.height / 2) - (tr.top + tr.height / 2)) > 4)
                        issues.push({legend: btn.closest('legend').textContent.trim(), tr: tr.toJSON(), br: br.toJSON()});
                }
                return issues;
            }""")
            assert not bad, bad
            assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')

        check_inline_help(pane)
        for tab in ('Swaps', 'Announcements', 'Advanced'):
            tabs.get_by_role('tab', name=tab, exact=True).click()
            check_inline_help(pane)

        navigate(page, 'configuration/auto_schedule')
        auto_pane = page.locator('.config-pane[data-kind=auto_schedule]')
        expect(auto_pane.locator('.score-weights')).to_be_visible()
        check_inline_help(auto_pane)
    finally:
        context.close()
