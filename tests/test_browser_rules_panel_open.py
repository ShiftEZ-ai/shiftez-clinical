"""Rules in this rota opens every time it is chosen, also right after the Schedule was drawn twice at once: a redraw the
person started (a week moved) that waited for its lists while a live change drew the page first never takes the rules
panel's place on a page that is not shown. Real server answers, only held back or relabelled to force the order that
dropped the panel under load (the v0.8 journey's step 5)."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, expect_loaded, planner_tool, route_fetch, wait_held, wait_until  # noqa: F401

pytestmark = pytest.mark.browser
CATALOGUES = re.compile(r'/api/catalogues(\?|$)')
FRAMES = "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
ROUNDS = 10


def test_rules_in_this_rota_opens_after_an_overtaken_redraw(browser, live_server, h):
    w = h.shift(h.workspace('Rules panel rota'))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    # Pulses that say someone else changed one list (`changed`), activity moved on each; later pulses stay ahead.
    changed, served, offset = [], [0], [0]

    def pulse(route):
        reply = route_fetch(route)
        body = reply.json()
        if changed:
            offset[0] += 1
            body['changes'] = [{'scope': changed.pop(0), 'id': None}]
            served[0] += 1
        body['activity'] += offset[0]
        route.fulfill(response=reply, body=json.dumps(body))

    def someone_changed(scope):
        changed.append(scope)
        before = served[0]
        page.evaluate("window.dispatchEvent(new Event('online'))")  # the app asks for the pulse (app.ts onPulse)
        wait_until(page, lambda: served[0] > before, f'the {scope} pulse was never read')
        page.evaluate(FRAMES)

    # Every read the page makes, until it has none on its way (the live stream never ends: not counted).
    open_reads = set()
    page.on('request', lambda r: r.resource_type != 'eventsource' and open_reads.add(r))
    page.on('requestfinished', lambda r: open_reads.discard(r))
    page.on('requestfailed', lambda r: open_reads.discard(r))
    held = []
    try:
        page.route('**/api/pulse', pulse)
        navigate(page, f"planner/{w['id']}")
        expect_loaded(page, 'schedule')
        panel = page.get_by_role('dialog', name='Rules in this rota')
        for n in range(ROUNDS):
            # Someone else changed access (a list the Schedule does not show): the lists are out of date, nothing redraws.
            someone_changed('access')
            # The person moves a week: that redraw waits for the lists, read now and held.
            page.route(CATALOGUES, lambda route: held.append(route))
            page.get_by_role('button', name='Previous week' if n % 2 else 'Next week', exact=True).click()
            wait_held(page, held)
            page.unroute(CATALOGUES)
            # Someone else changed people: the live refresh reads the lists itself and draws the page first.
            someone_changed('people')
            expect_loaded(page, 'schedule')
            # The held read lands, overtaken: the week's redraw goes on, older than the page shown.
            held.pop().continue_()
            wait_until(page, lambda: not open_reads, lambda: f'reads still open: {[r.url for r in open_reads]}')
            page.evaluate(FRAMES)
            planner_tool(page, 'Rules in this rota')
            expect(panel).to_be_visible()
            panel.get_by_role('button', name='Close rules panel (Esc)').click()
            expect(panel).to_have_count(0)
    finally:
        for route in held:
            route.continue_()
        context.close()
