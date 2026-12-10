"""A Configuration section drawn twice at once: the draw the person started (opening Department settings) waits for its
lists while a live change draws the section first. The overtaken draw, once its lists land, never acts for the page on
screen: the unsaved-changes guard still asks about the form the person edits, not about the hidden form the overtaken
draw built. Real server answers, only held back or relabelled to force that order."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, expect_loaded, route_fetch, wait_held, wait_until  # noqa: F401

pytestmark = pytest.mark.browser
CATALOGUES = re.compile(r'/api/catalogues(\?|$)')
FRAMES = "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"


def test_an_overtaken_department_settings_draw_leaves_the_guard_to_the_page_shown(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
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
        navigate(page, 'rules')
        # Someone else changed access (a list the Rules page does not show): the lists are out of date, nothing redraws.
        someone_changed('access')
        # The person opens Department settings: that draw waits for the lists, read now and held.
        page.route(CATALOGUES, lambda route: held.append(route))
        page.evaluate("location.hash = 'configuration/department'")
        wait_held(page, held)
        page.unroute(CATALOGUES)
        # Someone else changed people: the live refresh reads the lists itself and draws the section first.
        someone_changed('people')
        expect_loaded(page, 'configuration/department')
        # The held read lands, overtaken: the person's draw goes on, older than the section shown.
        held.pop().continue_()
        wait_until(page, lambda: not open_reads, lambda: f'reads still open: {[r.url for r in open_reads]}')
        page.evaluate(FRAMES)
        name = page.get_by_label('Department name', exact=True)
        expect(name).to_have_count(1)
        name.fill('Fictional unsaved department')
        page.locator('#department-nav').get_by_role('button', name='People', exact=True).click()
        leave = page.get_by_role('dialog', name='Leave this page?')
        expect(leave).to_contain_text('Not saved. Your changes on this page are lost if you go to People.')
        leave.get_by_role('button', name='Keep editing', exact=True).click()
        expect(name).to_have_value('Fictional unsaved department')
        assert page.evaluate('location.hash').startswith('#configuration')
    finally:
        for route in held:
            route.continue_()
        context.close()
