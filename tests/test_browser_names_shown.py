"""Every control on Insights and Home is named by the words it shows (WCAG 2.2 SC 2.5.3 Label in Name), so a person who
speaks to the page can say what they see: the shown words, in order, are in its accessible name. Synthetic people only."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_fairness_dashboard import group_by, october, published_month, section
from .test_browser_home import PHONE, populated
from .test_browser_home_today import changed, home
from .test_browser_new_schedule_layouts import show_new
from .test_browser_overflow import ALLOW, GUARD_SETTLED
from .test_browser_schedule import october
from .test_browser_screens_accessibility import NAMES

pytestmark = pytest.mark.browser


def named(page, root, *kinds):
    """Every control under `root` is named by its words; `kinds`: the classes this page is here to check."""
    for kind in kinds:
        expect(page.locator(f'{root} .{kind}[aria-label]:visible').first).to_be_visible()
    bad = page.evaluate(NAMES, root)
    assert not bad, '\n'.join(bad)


def test_fairness_rows_bars_and_key_are_named_by_what_they_show(browser, live_server, h):
    published_month(h)
    context, page = sign_in(browser, live_server, 'coordinator', route='insights/fairness', viewport={'width': 1440, 'height': 900})
    try:
        october(page)
        for part in ('distribution', 'people', 'trends', 'exposure'):
            section(page, part)
        named(page, '.fx-page .fx-section', 'fx-load', 'fx-drow', 'lg-act', 'fx-bar-col')
        group_by(page, 'Rank')
        expect(section(page, 'distribution').locator('.fx-grow').first).to_be_visible()
        named(page, '.fx-page .fx-section', 'fx-grow')
        # What the words leave out follows them: the unit, the share and what opens.
        row = section(page, 'distribution').get_by_role('button', name=re.compile(r'^Staff 01\(test\), 3, '))
        expect(row).to_have_accessible_name(re.compile(r': 3 duties, expected [\d.]+ \(range .*\. Show sessions$'))
        navigate(page, 'insights/exports')
        expect(page.get_by_role('button', name='Open Schedule to print this rota', exact=True)).to_be_visible()
        named(page, '#main .exports-grid')
    finally:
        context.close()


def test_a_staff_members_own_figures_are_named_by_what_they_show(browser, live_server, h):
    published_month(h)
    context, page = sign_in(browser, live_server, 'staff', route='insights/fairness', viewport={'width': 1440, 'height': 900})
    try:
        october(page)
        section(page, 'distribution')
        named(page, '.fx-page .fx-section', 'fx-own', 'fx-drow')
    finally:
        context.close()


def test_homes_day_and_weeks_are_named_by_what_they_show(browser, live_server, h):
    populated(h)

    def gap(body):
        shift = max(body['shifts'], key=lambda s: s['start'])
        shift['staffing'] = {**(shift.get('staffing') or {}), 'places_open': 1}
    with home(browser, live_server, 'coordinator', {'width': 1440, 'height': 1000}, changed(gap)) as page:
        expect(page.locator('#main .home-today .rp.open')).to_be_visible()
        named(page, '#main .home-today', 'home-block', 'rp')
        page.set_viewport_size(PHONE)
        expect(page.locator('#main .home-today-list')).to_be_visible()
        named(page, '#main .home-today', 'home-today-row')
    with home(browser, live_server, 'staff', {'width': 1440, 'height': 1000}) as page:
        expect(page.locator('#main .hw-item').first).to_be_visible()
        named(page, '#main .home-weeks', 'hw-item')


LAYOUTS = {'day': ['wl-dh'], 'coverage': ['wl-dh', 'wl-cell'], 'month': ['wl-month-week', 'wl-day-head', 'wl-line', 'wl-out'],
           'year': ['wl-yc'], 'week': ['pchip', 'iss-mark'], 'people': []}


@pytest.mark.parametrize('layout', LAYOUTS)
def test_the_new_schedule_is_named_by_what_it_shows_and_cuts_no_ring_or_width(browser, live_server, h, layout):
    """Days, week buttons, session lines, cells and people: the words on them begin their name. Beside them in the same
    picture: no ring lies outside the box that clips it, and nothing is wider than its place."""
    _, d = october(h)
    d = h.shift(d, '2026-10-13T08:00:00+02:00', '2026-10-13T12:00:00+02:00', people=[])['workspace']  # a day with something to fix
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    try:
        show_new(page, f"schedule/{layout}/2026-10-13?edit={d['id']}")
        named(page, '#schedule-view', *LAYOUTS[layout])
        page.keyboard.press('Shift')  # keyboard modality: a focused control draws its ring
        found = page.evaluate(GUARD_SETTLED, {'allow': list(ALLOW), 'focus': True})
        assert not found, found
    finally:
        context.close()
