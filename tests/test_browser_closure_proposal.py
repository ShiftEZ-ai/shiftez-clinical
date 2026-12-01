"""Close sessions whose usual people are away, by keyboard only: the draft's Rota tools item opens the docked review;
Ready rows are ticked and select all covers only them; ticking a still-required row says its consequence in the
summary, the primary and the confirm; an empty reason is refused; one close gives the toast with Undo and focus goes
back to Rota tools; a reader without the leave type sees "Away"; a published rota's item is disabled with its reason;
at 390 wide the panel keeps two columns and its footer in view."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_schedule import at, show, sign_in
from .test_closure_proposal import REASON, away_all_week, closed_and_submitted, leave_display, series
from .test_series_reconciliation import materialise

pytestmark = pytest.mark.browser

TITLE = 'Close sessions whose usual people are away'
PHONE = {'width': 390, 'height': 844}
# A per-session cover line: the close takes the session out of every check (Design, 13:06Z).
SILENT = 'Closing it takes the session out of every check, so nothing else will warn about this cover.'


def draft_with_proposals(h):
    """Monday and Wednesday lists (first person, all week away) are ready; Tuesday's (second person) is still required."""
    one, two, _ = h.seed['people']
    leave_display(h, 'type')
    cover = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope={'service_ids': [h.seed['services'][1]]})
    templates = [series(h, 'Synthetic Monday list', 0, [one], 0), series(h, 'Synthetic Tuesday list', 1, [two], 1),
                 series(h, 'Synthetic Wednesday list', 2, [one], 0)]
    away_all_week(h, one)
    away_all_week(h, two)
    w = h.workspace()
    for row in templates:
        w = materialise(h, row, w)
    return w, cover


def open_panel(page):
    tools = page.get_by_role('button', name='Rota tools', exact=True)
    tools.press('Enter')
    page.get_by_role('menu', name='Rota tools', exact=True).get_by_role('menuitem', name=TITLE + '…').press('Enter')
    panel = page.get_by_role('region', name=TITLE)
    expect(panel.get_by_role('status')).to_contain_text('every usual person away')
    return tools, panel


def test_close_sessions_review_by_keyboard(browser, live_server, h):
    w, cover = draft_with_proposals(h)
    _, _, three = h.seed['people']
    published = h.publish(h.shift(h.workspace('Synthetic published week', '2026-10-12', '2026-10-19'), *at(12), people=[three])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 1000})
    try:
        show(page, f"schedule/week/2026-10-05?edit={w['id']}")
        tools, panel = open_panel(page)
        status = panel.get_by_role('status')
        expect(status).to_have_text('3 sessions have every usual person away. 2 are ticked. Nothing closes until you confirm.')
        expect(panel.locator('.bulk-tile.ok')).to_contain_text('2')
        expect(panel.locator('.bulk-tile.warn')).to_contain_text('1')
        expect(panel).to_contain_text(f"Still required · {cover['name']}: at least 1 person")
        assert '— away' not in panel.inner_text()  # the department shows the leave type to planners

        # Select all covers the two Ready rows only.
        everyone = panel.get_by_label('Select all 2 ready sessions', exact=True)
        expect(everyone).to_be_checked()
        everyone.press('Space')
        expect(status).to_contain_text('0 are ticked')
        everyone.press('Space')
        expect(status).to_contain_text('2 are ticked')
        kept = panel.locator('section').filter(has=page.get_by_role('heading', name='Still required (1)')).get_by_role('checkbox')
        expect(kept).not_to_be_checked()

        # Ticking a still-required row is allowed; its consequence is said before the confirm.
        kept.press('Space')
        expect(status).to_contain_text('1 still required. ' + SILENT)
        primary = panel.get_by_role('button', name=re.compile(r'^Close 3 sessions · 1 still required'))
        expect(primary).to_be_enabled()

        reason = panel.get_by_label('Reason', exact=True)
        reason.press('Control+a')
        reason.press('Backspace')
        expect(panel.get_by_text('Give a reason.', exact=True).first).to_be_visible()
        expect(primary).to_be_disabled()
        reason.press_sequentially('Usual people away all week')
        primary = panel.get_by_role('button', name=re.compile(r'^Close 3 sessions · 1 still required'))
        expect(primary).to_be_enabled()

        primary.press('Enter')
        expect(panel.locator('.armed-label')).to_have_text('Confirm close 3? 1 is still required. ' + SILENT)
        panel.locator('button.armed').press('Enter')
        toast = page.locator('.toast').filter(has_text='3 sessions closed')
        expect(toast).to_be_visible()
        expect(panel).to_have_count(0)
        expect(tools).to_be_focused()
        assert all(row['cancelled'] for row in h.detail(w)['shifts'])

        toast.get_by_role('button', name='Undo', exact=True).press('Enter')
        expect(page.locator('.toast').filter(has_text='Undone')).to_be_visible()

        # Reopened by Undo, the sessions are proposed again; a department that hides leave types shows "Away".
        leave_display(h, 'none')
        _, panel = open_panel(page)
        expect(panel.get_by_role('status')).to_contain_text('3 sessions have every usual person away')
        expect(panel).to_contain_text('— away')
        panel.get_by_role('button', name='Close panel', exact=True).press('Enter')
        expect(panel).to_have_count(0)

        # A published rota's item is there, disabled, with its reason.
        show(page, 'schedule/week/2026-10-12?edit=none')
        page.get_by_role('button', name='Schedule tools', exact=True).press('Enter')
        item = page.get_by_role('menu', name='Schedule tools', exact=True).get_by_role('menuitem', name=TITLE + '…')
        expect(item).to_have_attribute('aria-disabled', 'true')
        item.press('Enter')
        expect(page.locator('.toast').filter(has_text='Closing published sessions is an amendment: open a draft first.')).to_be_visible()
        assert published['publication_id']
    finally:
        context.close()


def test_close_sessions_review_on_a_phone(browser, live_server, h):
    w, _ = draft_with_proposals(h)
    context, page = sign_in(browser, live_server, 'coordinator', PHONE)
    try:
        show(page, f"schedule/week/2026-10-05?edit={w['id']}")
        _, panel = open_panel(page)
        expect(panel.locator('table').first.locator('thead th')).to_have_count(2)
        expect(panel.locator('.bulk-foot')).to_be_in_viewport()
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    finally:
        context.close()


def test_the_approver_sees_every_closed_session_with_its_reason_before_approving(browser, live_server, h):
    w, ids = closed_and_submitted(h)
    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 1000})
    try:
        navigate(page, 'schedule?approve=' + w['id'])
        form = page.get_by_role('dialog', name='Approve rota', exact=True)
        closed = form.get_by_role('region', name='Closed sessions', exact=True)
        expect(closed.get_by_role('heading')).to_have_text(f'Closed sessions ({len(ids)})')
        expect(closed.locator('tbody tr')).to_have_count(len(ids))
        for row in closed.locator('tbody tr').all():
            expect(row).to_contain_text(REASON)
    finally:
        context.close()
