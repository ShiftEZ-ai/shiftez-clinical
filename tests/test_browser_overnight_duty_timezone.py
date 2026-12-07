"""Overnight duty details name both start and end days, and a differing viewer time zone is shown as visible text
and included in accessible names on both phone (390x844) and desktop (1440x1000), light and dark."""
import re

import pytest
from playwright.sync_api import expect

from .conftest import TEST_ZONE
from .test_browser import TEST_PASSWORD, _signed_in, browser, live_server, navigate, open_app  # noqa: F401

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}
DESKTOP = {'width': 1440, 'height': 1000}


def _sign_in_in_zone(browser, origin, role, viewport, timezone_id):
    context = browser.new_context(viewport=viewport, locale='en-GB', timezone_id=timezone_id)
    try:
        reply = context.request.post(origin + '/auth/login', data={'username': role, 'password': TEST_PASSWORD}, headers={'origin': origin})
        assert reply.ok, f'Sign-in failed (HTTP {reply.status})'
        return _signed_in(context, open_app(context, origin))
    except BaseException:
        context.close()
        raise


def _seed_overnight_and_day_duties(h, *, publish=True):
    person = h.seed['people'][0]
    w = h.workspace('Overnight check rota', '2026-10-04', '2026-10-11')
    overnight = h.shift(w, '2026-10-04T19:00:00+02:00', '2026-10-05T07:00:00+02:00', people=[person])
    daytime = h.shift(overnight['workspace'], '2026-10-06T08:00:00+02:00', '2026-10-06T16:00:00+02:00', people=[person])
    if publish:
        h.publish(daytime['workspace'])
    return daytime['workspace'], overnight['shift_id'], daytime['shift_id']


def _assert_no_overflow_or_clip(page, locator):
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1')
    box = locator.evaluate("""n => {
      const r = n.getBoundingClientRect();
      return {left: r.left, right: r.right, width: r.width, height: r.height,
              scrollW: n.scrollWidth, clientW: n.clientWidth, innerW: window.innerWidth};
    }""")
    assert box['width'] > 0 and box['height'] > 0, box
    assert box['left'] >= -1 and box['right'] <= box['innerW'] + 1, box
    assert box['scrollW'] <= box['clientW'] + 1, box


@pytest.mark.parametrize('viewport,theme', [
    pytest.param(PHONE, 'light', id='phone-light'),
    pytest.param(PHONE, 'dark', id='phone-dark'),
    pytest.param(DESKTOP, 'light', id='desktop-light'),
])
def test_overnight_duty_details_and_timezone_when_viewer_zone_differs(browser, live_server, h, viewport, theme):
    _, overnight_id, day_id = _seed_overnight_and_day_duties(h, publish=True)
    context, page = _sign_in_in_zone(browser, live_server, 'staff', viewport, timezone_id='Europe/London')
    page.emulate_media(color_scheme=theme)
    try:
        navigate(page, 'schedule/week/2026-10-04')

        # Schedule navigator shows the department zone as visible text (not tooltip-only) and in its accessible name.
        nav = page.locator('.planner-toolbar .wk-nav')
        expect(nav).to_be_visible()
        tz_text = nav.locator('.wk-tz')
        expect(tz_text).to_be_visible()
        expect(tz_text).to_have_text(f'Times in {TEST_ZONE}')
        assert nav.locator('strong').get_attribute('title') is None
        expect(nav).to_have_accessible_name(re.compile(r'Sun 4 Oct.*Sat 10 Oct.*Times in ' + re.escape(TEST_ZONE)))
        _assert_no_overflow_or_clip(page, tz_text)

        # Open the overnight duty details header.
        if viewport == PHONE:
            page.locator(f'.ag-item[data-session="{overnight_id}"]').click()
        else:
            page.locator(f'.pchip:not(.gap)[data-shift="{overnight_id}"]').first.click()
        panel = page.locator('.dock-panel')
        expect(panel).to_be_visible()
        head = panel.locator('.side-head')
        heading = head.locator('h2')
        sub = head.locator('small:not(.side-pos)')
        expect(heading).to_contain_text('Sun 4 Oct – Mon 5 Oct')
        expect(sub).to_contain_text('Sun 4 Oct 19:00 – Mon 5 Oct 07:00')
        expect(sub).to_contain_text(TEST_ZONE)
        assert heading.get_attribute('title') is None
        assert sub.get_attribute('title') is None
        expect(panel).to_have_accessible_name(re.compile(r'Sun 4 Oct.*Mon 5 Oct.*' + re.escape(TEST_ZONE)))
        _assert_no_overflow_or_clip(page, heading)
        _assert_no_overflow_or_clip(page, sub)
        panel.get_by_role('button', name='Close panel', exact=True).click()
        expect(panel).to_have_count(0)

        # Same-day duty keeps the short form while still showing the differing department time zone.
        if viewport == PHONE:
            page.locator(f'.ag-item[data-session="{day_id}"]').click()
        else:
            page.locator(f'.pchip:not(.gap)[data-shift="{day_id}"]').first.click()
        expect(panel).to_be_visible()
        expect(panel.locator('.side-head h2')).to_have_text(re.compile(r'^Tue 6 Oct · '))
        same_sub = panel.locator('.side-head small:not(.side-pos)')
        expect(same_sub).to_contain_text(f'08:00–16:00 ({TEST_ZONE})')
        expect(same_sub).not_to_contain_text('Tue 6 Oct')
        expect(panel).to_have_accessible_name(re.compile(r'Tue 6 Oct.*08:00–16:00 \(' + re.escape(TEST_ZONE) + r'\)'))
        _assert_no_overflow_or_clip(page, same_sub)
    finally:
        context.close()


def test_phone_overnight_duty_same_timezone_omits_zone_and_keeps_both_dates(browser, live_server, h):
    _, overnight_id, day_id = _seed_overnight_and_day_duties(h, publish=True)
    context, page = _sign_in_in_zone(browser, live_server, 'staff', PHONE, timezone_id=TEST_ZONE)
    try:
        navigate(page, 'schedule/week/2026-10-04')
        nav = page.locator('.planner-toolbar .wk-nav')
        expect(nav.locator('.wk-tz')).to_have_count(0)
        assert nav.locator('strong').get_attribute('title') is None

        page.locator(f'.ag-item[data-session="{overnight_id}"]').click()
        panel = page.locator('.dock-panel')
        expect(panel.locator('.side-head h2')).to_contain_text('Sun 4 Oct – Mon 5 Oct')
        expect(panel.locator('.side-head small:not(.side-pos)')).to_contain_text('Sun 4 Oct 19:00 – Mon 5 Oct 07:00')
        expect(panel.locator('.side-head')).not_to_contain_text(TEST_ZONE)
        panel.get_by_role('button', name='Close panel', exact=True).click()

        page.locator(f'.ag-item[data-session="{day_id}"]').click()
        expect(panel.locator('.side-head h2')).to_have_text(re.compile(r'^Tue 6 Oct · '))
        expect(panel.locator('.side-head small:not(.side-pos)')).to_contain_text('08:00–16:00')
        expect(panel.locator('.side-head')).not_to_contain_text(TEST_ZONE)
    finally:
        context.close()


def test_phone_draft_session_panel_shows_overnight_dates_and_differing_timezone(browser, live_server, h):
    w, overnight_id, _ = _seed_overnight_and_day_duties(h, publish=False)
    context, page = _sign_in_in_zone(browser, live_server, 'coordinator', PHONE, timezone_id='Europe/London')
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        page.locator(f'.ag-item[data-session="{overnight_id}"]').click()
        panel = page.locator('.wk-panel')
        expect(panel).to_be_visible()
        sub = panel.locator('.wk-panel-head small:not(.side-pos)')
        expect(sub).to_contain_text(f'Sun 4 Oct 19:00 – Mon 5 Oct 07:00 ({TEST_ZONE})')
        expect(panel).to_have_accessible_name(re.compile(r'Sun 4 Oct 19:00 – Mon 5 Oct 07:00 \(' + re.escape(TEST_ZONE) + r'\)'))
        _assert_no_overflow_or_clip(page, sub)
    finally:
        context.close()
