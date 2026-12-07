"""maintenance/128: a Rules page rebuilt by a live change while its slow reads are on their way (the page follows the `workspace`
scope, so every draft change rebuilds it) joins them through api.ts keptRead: one rules-explained and one conversions
request per distinct URL. maintenance: Rules, Configuration and Insights load and resize without a console error (the one
ResizeObserver, loading.ts observeSize, runs its callbacks in the next frame), at 1440 and 390."""
import json
import re
import time

import pytest
from playwright.sync_api import expect

from .test_browser import browser, expect_loaded, live_server, navigate, route_fetch, sign_in, wait_held  # noqa: F401

FRAMES = "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
# Window error events too: Chrome reports the ResizeObserver loop as one, with no exception object.
ERRORS = "window.__errors = []; addEventListener('error', e => window.__errors.push(String(e.message)));"


def rebuild(page, marker, moved, n, seconds=30):
    """A live pulse naming a scope the page follows, until the page has read `marker` again (its rebuild started)."""
    before, deadline = len(marker), time.monotonic() + seconds
    moved[0] = n
    page.evaluate("window.dispatchEvent(new Event('online'))")
    while len(marker) <= before and time.monotonic() < deadline:
        page.evaluate(FRAMES)  # each call lets Playwright deliver its request events
    assert len(marker) > before, 'the live change never rebuilt the page'


def live_pulse(page, scope, moved):
    """Pulses that say someone else changed `scope` (activity moved by moved[0]) once moved[0] is set."""
    def pulse(route):
        reply = route_fetch(route)
        body = reply.json()
        if moved[0]:
            body.update(activity=body['activity'] + moved[0], changes=[{'scope': scope, 'id': None}])
        route.fulfill(response=reply, body=json.dumps(body))
    page.route('**/api/pulse', pulse)


def test_a_rules_page_rebuilt_during_its_load_asks_once_per_explainer_url(browser, live_server, h):
    from .test_browser_rule_catalogue import flag

    flag(h, legacy=False)
    context, page = sign_in(browser, live_server, 'coordinator')
    explainer = re.compile(r'/api/rules-explained(?:\?|$)')
    explained, conversions, catalogue, held, holding, moved = [], [], [], [], [True], [0]
    page.on('request', lambda r: (explained if explainer.search(r.url) else conversions if '/conversions' in r.url
                                  else catalogue if r.url.split('?', 1)[0].endswith('/api/rules/catalogue')
                                  else []).append(r.url))
    page.route(explainer, lambda route: held.append(route) if holding[0] else route.continue_())
    live_pulse(page, 'workspace', moved)  # someone else changed a draft: the Rules page follows that scope
    try:
        expect_loaded(page, 'home')
        # Rules cannot finish loading until the held explainer response is released.
        page.get_by_role('navigation', name='Department pages').get_by_role('button', name='Rules', exact=True).click()
        wait_held(page, held)
        assert held[0].request.method == 'GET'
        expect(page.locator('#main')).not_to_have_attribute('data-loaded-view', 'rules')
        # A rebuild while rules-explained is on its way (refreshes run one at a time: one is all that can start now).
        rebuild(page, catalogue, moved, 1)
        holding[0] = False
        for route in held:
            route.continue_()
        expect_loaded(page, 'rules')
        rules = page.locator('#main .rt')
        drawn = rules.element_handle()
        rebuild(page, catalogue, moved, 2)  # answered: a rebuild by a draft change reads it from the kept answer
        page.wait_for_function('e => !e.isConnected', arg=drawn)
        expect_loaded(page, 'rules')
        rules.wait_for()
        expect(page.locator('#main [role=alert]')).to_have_count(0)
        assert explained and len(explained) == len(set(explained)), explained
        assert len(conversions) == len(set(conversions)), conversions
    finally:
        context.close()


def test_rules_reuses_explained_data_across_filter_clears_and_source_switches(browser, live_server, h):
    """Filter clears, rule-detail returns and warm source switches reuse kept explained-rule and captured catalogue
    reads without redundant refetches, and a real rule write invalidates them for one fresh read."""
    from .test_browser import condition
    from .test_browser_rule_catalogue import flag
    from .test_browser_rule_catalogue_v2 import line, v2_rule

    flag(h, legacy=False)
    v2_rule(h, 'duty_spacing', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    v2_rule(h, 'days_in_a_row', [line({'max': {'value': 5, 'level': 'mandatory'}})])
    draft = h.workspace('Saved rules source')
    context, page = sign_in(browser, live_server, 'coordinator')
    explainer = re.compile(r'/api/rules-explained(?:\?|$)')
    explained, catalogue, errors = [], [], []
    page.on('request', lambda r: (
        explained if explainer.search(r.url)
        else catalogue if r.url.split('?', 1)[0].endswith('/api/rules/catalogue')
        else []).append(r.url))
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    captured_label = re.compile('^Saved rules source, as captured')

    def switch_source(current_button, target_option):
        page.get_by_role('button', name='View settings', exact=True).click()
        page.get_by_role('button', name=current_button, exact=isinstance(current_button, str)).click()
        t0 = time.monotonic()
        page.get_by_role('option', name=target_option, exact=isinstance(target_option, str)).click()
        return t0

    try:
        # 1. Initial Rules page load (live source).
        navigate(page, 'rules')
        expect_loaded(page, 'rules')
        main = page.locator('#main')
        expect(main.locator('li.rt-item')).to_have_count(3)
        expect(page.get_by_role('button', name='Add rule', exact=True)).to_be_visible()
        base_explained, base_catalogue = len(explained), len(catalogue)
        assert base_explained == 1, explained
        assert base_catalogue == 1, catalogue

        # 2. Apply filter and search, then clear both: zero extra explained-rule or catalogue fetches.
        main.get_by_role('button', name=re.compile('^Filter')).click()
        condition(page.locator('.dt-pop'), 'Rule state', ['On'])
        page.keyboard.press('Escape')
        search = main.get_by_role('searchbox', name='Search rules')
        search.fill('Days in a row')
        search.press('Enter')
        expect(main.locator('li.rt-item')).to_have_count(1)
        main.get_by_role('button', name='Show all', exact=True).click()
        expect(main.locator('li.rt-item')).to_have_count(3)
        main.get_by_role('button', name=re.compile('^Filter')).click()
        clear_all = page.locator('.dt-pop').get_by_role('button', name='Clear all filters')
        if clear_all.count():
            clear_all.click()
        page.keyboard.press('Escape')
        expect(main.locator('li.rt-item')).to_have_count(3)
        assert len(explained) == base_explained, explained
        assert len(catalogue) == base_catalogue, catalogue

        # 3. Navigate to a rule detail page and back to Rules: zero extra explained-rule fetches.
        main.locator('li.rt-item .rt-rule-link', has_text='Days in a row').click()
        expect(main.get_by_role('heading', name='Days in a row')).to_be_visible()
        page.get_by_role('navigation', name='Department pages').get_by_role('button', name='Rules', exact=True).click()
        expect_loaded(page, 'rules')
        expect(main.locator('li.rt-item')).to_have_count(3)
        assert len(explained) == base_explained, explained

        # 4. Cold switch Live -> Draft rota: exactly 1 new explained-rule fetch and 1 captured catalogue fetch.
        before_captured_catalogue = len(catalogue)
        switch_source('Live rules', captured_label)
        expect(page.locator('.app-footer .dt-count')).to_contain_text('Saved rules source, as captured')
        expect(main.locator('li.rt-item').first).to_be_visible()
        expect(page.get_by_role('button', name='Add rule', exact=True)).to_have_count(0)
        assert len(explained) == base_explained + 1, explained
        assert f'workspace_id={draft["id"]}' in explained[-1], explained[-1]
        assert len(catalogue) == before_captured_catalogue + 1, catalogue

        # 5. Warm switch Draft rota -> Live rules: 0 extra explained-rule or catalogue fetches.
        t0 = switch_source(captured_label, 'Live rules')
        expect(page.get_by_role('button', name='Add rule', exact=True)).to_be_visible()
        expect(page.locator('.app-footer .dt-count')).not_to_contain_text('Saved rules source, as captured')
        warm_to_live_ms = (time.monotonic() - t0) * 1000
        assert len(explained) == base_explained + 1, explained
        assert len(catalogue) == before_captured_catalogue + 1, catalogue
        assert warm_to_live_ms < 2000, f'warm switch to live took {warm_to_live_ms:.0f} ms'

        # 6. Warm switch Live rules -> same Draft rota: 0 extra explained-rule or catalogue fetches.
        t0 = switch_source('Live rules', captured_label)
        expect(page.locator('.app-footer .dt-count')).to_contain_text('Saved rules source, as captured')
        expect(main.locator('li.rt-item').first).to_be_visible()
        warm_to_draft_ms = (time.monotonic() - t0) * 1000
        assert len(explained) == base_explained + 1, explained
        assert len(catalogue) == before_captured_catalogue + 1, catalogue
        assert warm_to_draft_ms < 2000, f'warm switch to draft took {warm_to_draft_ms:.0f} ms'

        # 7. Return to Live (still 0 extra fetches), then mutate a rule and propose it: invalidates for 1 fresh fetch.
        switch_source(captured_label, 'Live rules')
        expect(page.get_by_role('button', name='Add rule', exact=True)).to_be_visible()
        assert len(explained) == base_explained + 1, explained
        assert len(catalogue) == before_captured_catalogue + 1, catalogue

        row = main.locator('li.rt-item[data-rule="days_in_a_row"]')
        row.get_by_role('switch').click()
        page.get_by_role('button', name='Propose 1 change', exact=True).click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason').fill('Verify explained cache invalidation after rule write')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(row.get_by_text('Waiting for approval', exact=True)).to_be_visible()
        assert len(explained) == base_explained + 2, explained
        assert f'workspace_id={draft["id"]}' not in explained[-1], explained[-1]
        assert not errors, errors
    finally:
        context.close()


def test_department_settings_reads_the_app_manifest_once_across_rebuilds(browser, live_server):
    """maintenance: Name and logo's installed-app preview reads the manifest through keptRead: one request for the load, none
    when a live change Configuration follows rebuilds the page (the manifest follows only settings)."""
    context, page = sign_in(browser, live_server, 'admin')
    manifest, branding, moved = [], [], [0]
    # The page's own reads only: a browser may fetch the linked manifest itself (resource type "manifest").
    page.on('request', lambda r: (manifest if '/manifest.webmanifest' in r.url and r.resource_type == 'fetch'
                                  else branding if r.url.endswith('/api/admin/branding') else []).append(r.url))
    live_pulse(page, 'catalogue', moved)
    try:
        navigate(page, 'configuration/department')
        expect_loaded(page, 'configuration/department')
        page.locator('#main .brand-installed .icon-previews').wait_for()
        assert len(manifest) == 1, manifest
        drawn = page.locator('#main .brand-installed .icon-previews').element_handle()
        rebuild(page, branding, moved, 1)
        page.wait_for_function('e => !e.isConnected', arg=drawn)  # the rebuilt page replaced the panel...
        page.locator('#main .brand-installed .icon-previews').wait_for()  # ...and drew its preview from the kept manifest
        assert len(manifest) == 1, manifest
    finally:
        context.close()


@pytest.mark.parametrize('width', [1440, 390])
@pytest.mark.parametrize('role,key', [('coordinator', 'rules'), ('admin', 'configuration'), ('coordinator', 'insights')])
def test_pages_load_and_resize_without_console_errors(browser, live_server, role, key, width):
    context, page = sign_in(browser, live_server, role, viewport={'width': width, 'height': 900 if width > 600 else 844})
    errors = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        page.evaluate(ERRORS)
        navigate(page, key)
        expect_loaded(page, key)
        page.evaluate(FRAMES)
        # A narrower and a wider window: every watched box reports again.
        page.set_viewport_size({'width': width - 80 if width > 600 else 360, 'height': 800})
        page.evaluate(FRAMES)
        page.set_viewport_size({'width': width, 'height': 900 if width > 600 else 844})
        page.evaluate(FRAMES)
        errors += page.evaluate('window.__errors')
        assert not errors, errors
    finally:
        context.close()
