"""The rule page offers a draft effect read and fetches it only after the person asks."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, open_rota, open_rule, route_fetch, sign_in  # noqa: F401
from .test_rule_templates import activate, propose

pytestmark = pytest.mark.browser


def test_rule_page_loads_draft_effect_on_demand_and_retries_a_failed_read(browser, live_server, h):
    rule = activate(h, propose(h, {'kind': 'max_hours', 'hours': 6, 'window': 'day'},
                              name='On-demand effect rule'))
    draft = h.workspace('On-demand draft', '2026-11-01', '2026-11-08')
    context, page = sign_in(browser, live_server, 'coordinator')
    map_calls = []
    drift_calls = []
    map_attempts = 0
    held = []

    def rule_map(route):
        nonlocal map_attempts
        map_attempts += 1
        map_calls.append(route.request.url)
        if map_attempts == 1:
            held.append(route)   # held until the loading state is seen, then aborted
            return
        response = route_fetch(route)
        route.fulfill(response=response)

    def baseline_drift(route):
        drift_calls.append(route.request.url)
        h.route_json('coordinator', f"/api/workspaces/{draft['id']}/baseline/refresh-preview",
                     lambda body: body)(route)

    try:
        page.route(re.compile(r".*/api/workspaces/" + re.escape(draft['id']) + r"/rule-map$"), rule_map)
        page.route(re.compile(r".*/api/workspaces/" + re.escape(draft['id']) + r"/baseline/refresh-preview$"), baseline_drift)
        navigate(page, 'rules')
        open_rule(page, 'On-demand effect rule')

        section = page.locator('.rl-sec').filter(has_text=f"In {draft['name']}")
        expect(section).to_be_visible()
        show = section.get_by_role('button', name=f"Show effect in {draft['name']}", exact=True)
        expect(show).to_be_visible()
        expect(show).to_have_text('Show effect')
        show.focus()
        expect(show).to_be_focused()
        assert not map_calls
        assert not drift_calls

        with page.expect_request(re.compile(r".*/api/workspaces/" + re.escape(draft['id']) + r"/rule-map$")):
            show.press('Enter')
        expect(page.get_by_text(f"Loading {draft['name']} effect…", exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name=f"In {draft['name']}", exact=True)).to_be_focused()
        held.pop().abort()
        failure = page.locator('.read-failed')
        expect(failure).to_contain_text(re.compile(rf"^Couldn’t load {re.escape(draft['name'])} effect\."))
        expect(failure).to_have_attribute('role', 'alert')
        retry = failure.get_by_role('button', name='Retry', exact=True)
        expect(retry).to_be_visible()
        assert len(map_calls) == 1

        retry.press('Enter')
        expect(page.locator('.rl-sec').filter(has_text=f"In {draft['name']}").get_by_text('No duties yet.', exact=True)).to_be_visible()
        expect(page.get_by_role('button', name='Retry', exact=True)).to_have_count(0)
        assert len(map_calls) == 2
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_rule_page_draft_offer_attaches_on_mount_and_abandoned_navigation_drops_it(browser, live_server, h):
    from .test_browser_rule_catalogue import flag
    from .test_browser_rule_catalogue_v2 import line, v2_rule

    flag(h, legacy=False)
    v2_rule(h, 'workload_limit', [line({'max': {'value': 5, 'level': 'mandatory'}}, measure='duties', period={'kind': 'calendar_week'})])
    draft = h.workspace('Mount offer draft', '2026-11-01', '2026-11-08')
    context, page = sign_in(browser, live_server, 'coordinator')
    held_detail = []
    try:
        # First open the catalogue rule page so currentDrafts() resolves on mount.
        navigate(page, 'rules/workload_limit')
        section = page.locator('.rl-sec').filter(has_text=f"In {draft['name']}")
        expect(section.get_by_role('button', name=f"Show effect in {draft['name']}", exact=True)).to_be_visible()

        # Navigate to Home, then start loading the rule page while holding its detail read; abandon before mount.
        navigate(page, 'home')
        page.route(re.compile(r".*/api/rules/catalogue/workload_limit/detail\?"), lambda route: held_detail.append(route))
        with page.expect_request(re.compile(r".*/api/rules/catalogue/workload_limit/detail\?")):
            page.evaluate("() => { location.hash = '#rules/workload_limit'; }")
        expect(page.locator('#main')).not_to_contain_text(f"In {draft['name']}")
        navigate(page, 'home')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        while held_detail:
            route = held_detail.pop()
            route.fulfill(response=route_fetch(route))
        expect(page.locator('.rl-sec').filter(has_text=f"In {draft['name']}")).to_have_count(0)

        # Navigate back to the rule page with the detail read held until released: the offer attaches cleanly on mount.
        with page.expect_request(re.compile(r".*/api/rules/catalogue/workload_limit/detail\?")):
            page.evaluate("() => { location.hash = '#rules/workload_limit'; }")
        while not held_detail:
            page.evaluate('() => 0')
        route = held_detail.pop()
        route.fulfill(response=route_fetch(route))
        expect(section.get_by_role('button', name=f"Show effect in {draft['name']}", exact=True)).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_rule_page_offers_the_open_schedule_draft_ahead_of_a_sooner_upcoming_draft_without_reading_early(browser, live_server, h):
    a = h.seed['people'][0]
    activate(h, propose(h, {'kind': 'max_hours', 'hours': 6, 'window': 'day'},
                        name='Schedule draft effect rule'))
    sooner = h.workspace('November upcoming draft', '2026-11-01', '2026-11-08')
    selected = h.workspace('December upcoming draft', '2026-12-01', '2026-12-08')
    selected = h.shift(selected, '2026-12-03T08:00:00+03:00', '2026-12-03T16:00:00+03:00', people=[a])['workspace']
    h.lifecycle(selected, 'validate')
    context, page = sign_in(browser, live_server, 'coordinator')
    effect_reads = []

    def record_effect_read(request):
        if request.url.endswith('/rule-map') or request.url.endswith('/baseline/refresh-preview'):
            effect_reads.append(request.url)

    try:
        open_rota(page, selected['id'])
        expect(page.get_by_role('button', name=f"Switch draft · {selected['name']}", exact=True)).to_be_visible()
        page.mouse.move(0, 0)
        page.on('request', record_effect_read)
        navigate(page, 'rules')
        sheet = open_rule(page, 'Schedule draft effect rule')

        section = sheet.locator('.rl-sec').filter(has=page.get_by_role('heading', name=f"In {selected['name']}", exact=True))
        expect(section).to_be_visible()
        show = section.get_by_role('button', name=f"Show effect in {selected['name']}", exact=True)
        expect(show).to_be_visible()
        expect(show).to_have_text('Show effect')
        assert not effect_reads, effect_reads

        with page.expect_request(re.compile(r".*/api/workspaces/" + re.escape(selected['id']) + r"/rule-map$")):
            show.click()
        expect(section.locator('.rl-day.short')).to_have_count(1)
        assert all(sooner['id'] not in url for url in effect_reads), effect_reads
    finally:
        page.remove_listener('request', record_effect_read)
        context.close()
