"""Planner confirmation and independent review of recorded closures, with and without a pooled cover shortfall."""
import pytest
from playwright.sync_api import expect

from .conftest import TEST_ZONE
from .test_browser import browser, live_server, navigate, route_fetch  # noqa: F401
from .test_browser_schedule import at, show, sign_in
from .test_closure_proposal import PRIVATE, REASON, away_all_week, leave_display, series
from .test_duty_staffing_approval import PENDING, decide
from .test_leave_types import absence, selected
from .test_resources_calendars import update
from .test_schedule_overlaps import published_rota, replacement
from .test_series_reconciliation import materialise

pytestmark = pytest.mark.browser

TITLE = 'Close sessions whose usual people are away'
PHONE = {'width': 390, 'height': 844}
PER_SESSION = 'Closing this session removes it from its own cover check.'
POOLED = ('The rota checks cover across the sessions left open in this group. It reports a must-fix if at least one '
          'stays open and their combined cover is below the minimum. If all are closed, this rule reports no gap.')


def optional_staffing(h):
    """No minimum staff on the duty type: the admin's lower limit waits for an independent approver (PR 3062)."""
    duty = next(t for t in h.get('admin', '/api/catalogues')['assignment_types'] if t['id'] == h.seed['type'])
    update(h, 'assignment_types', duty, definition={**duty['definition'], 'requirements': [{'minimum': 0}]})
    waiting, = h.get('approver', f"{PENDING}?duty_type_id={duty['id']}")['proposals']
    assert decide(h, waiting['proposal'])['record']['definition']['requirements'][0]['minimum'] == 0


def draft_with_proposals(h):
    """Monday and Wednesday lists (first person, all week away) are ready; Tuesday's (second person) is still required."""
    one, two, _ = h.seed['people']
    optional_staffing(h)
    leave_display(h, 'type')
    cover = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope={'service_ids': [h.seed['services'][1]]})
    templates = [
        series(h, 'Synthetic Monday list', 0, [one], 0, timezone=TEST_ZONE),
        series(h, 'Synthetic Tuesday list', 1, [two], 1, timezone=TEST_ZONE),
        series(h, 'Synthetic Wednesday list', 2, [one], 0, timezone=TEST_ZONE),
    ]
    leave = selected(h)
    for person in [one, two]:
        absence(h, leave, person_id=person, start=at(4)[0], end=at(10)[1])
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
        expect(panel).to_contain_text(f"Cover rule applies · {cover['name']}: at least 1 person")
        expect(panel).to_contain_text('— ' + selected(h)['name'])
        expect(panel).not_to_contain_text('Synthetic private leave note')

        # Select all covers the two Ready rows only.
        everyone = panel.get_by_label('Select all 2 ready sessions', exact=True)
        expect(everyone).to_be_checked()
        everyone.press('Space')
        expect(status).to_contain_text('0 are ticked')
        everyone.press('Space')
        expect(status).to_contain_text('2 are ticked')
        kept = panel.locator('section').filter(has=page.get_by_role('heading', name='Rules apply (1)')).get_by_role('checkbox')
        expect(kept).not_to_be_checked()

        # Ticking a still-required row is allowed; its consequence is said before the confirm.
        kept.press('Space')
        expect(status).to_contain_text('Rules apply to 1 selected session. ' + PER_SESSION)
        expect(status).not_to_contain_text(POOLED)
        primary = panel.get_by_role('button', name='Close 3 sessions', exact=True)
        expect(primary).to_be_enabled()

        reason = panel.get_by_label('Reason', exact=True)
        reason.press('Control+a')
        reason.press('Backspace')
        expect(panel.get_by_text('Give a reason.', exact=True).first).to_be_visible()
        expect(primary).to_be_disabled()
        reason.press_sequentially('Usual people away all week')
        expect(primary).to_be_enabled()

        primary.press('Enter')
        confirm = panel.get_by_role('button', name='Confirm close 3 sessions?', exact=True)
        expect(confirm).to_have_accessible_description(PER_SESSION)
        expect(reason).to_have_value('Usual people away all week')
        expect(panel.locator('.bulk-foot').get_by_text(PER_SESSION, exact=True)).to_be_visible()
        everyone.press('Space')
        expect(confirm).to_have_count(0)
        panel.get_by_role('button', name='Close 1 session', exact=True).press('Enter')
        expect(panel.get_by_role('button', name='Confirm close 1 session?', exact=True)).to_be_visible()
        assert not any(row['cancelled'] for row in h.detail(w)['shifts'])
        everyone.press('Space')
        primary.press('Enter')
        expect(reason).to_have_value('Usual people away all week')
        confirm.press('Enter')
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
        expect(panel).to_contain_text('— Away')
        expect(panel).not_to_contain_text('— ' + selected(h)['name'])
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
        # Exercise the disclosure and obligation fields as returned by the proposal read.
        def show_obligations(route):
            reply = route_fetch(route)
            data = reply.json()
            ready, kept, mixed = data['sessions']
            for session, code in [(ready, 'EXTERNAL_ROTATION'), (mixed, 'UNAVAILABLE')]:
                session['away'] = [{'person_id': h.seed['people'][0], 'code': code,
                                    'start': session['start'], 'end': session['end']}]
            source = kept['required_by'][0]
            kept['required_by'] = [
                {**source, 'kind': kind, 'rule_id': None, 'name': name, 'line': None, 'minimum': minimum, 'pooled': False}
                for kind, name, minimum in [('staffing', 'Duty staffing', 2), ('capability', 'Duty skill', 1),
                                            ('supervision', 'Trainee supervision', 2), ('leadership', 'Duty lead', 1)]]
            route.fulfill(response=reply, json=data)

        page.route('**/closure-proposal?*', show_obligations)
        show(page, f"schedule/week/2026-10-05?edit={w['id']}")
        _, panel = open_panel(page)
        expect(panel).to_contain_text('— On rotation')
        expect(panel).to_contain_text('— Away')
        for label in ['Staffing minimum applies · Duty staffing: at least 2 people',
                      'Skill required · Duty skill: at least 1 qualified person',
                      'Supervision required · Trainee supervision: at least 2 qualified supervisors',
                      'Team lead required · Duty lead: at least 1 qualified team lead']:
            expect(panel.get_by_text(label, exact=True)).to_be_visible()
        kept = panel.get_by_label('Close Tue 6 Oct 08:00', exact=True)
        expect(kept).not_to_be_checked()
        kept.press('Space')
        panel.get_by_role('button', name='Close 3 sessions', exact=True).press('Enter')
        expect(panel.get_by_role('button', name='Confirm close 3 sessions?', exact=True)).to_be_in_viewport()
        expect(panel.locator('.bulk-foot').get_by_text('Closing this session removes it from the listed duty requirements.')).to_be_in_viewport()
        expect(panel.get_by_label('Reason', exact=True)).to_be_in_viewport()
        expect(panel.locator('table').first.locator('thead th')).to_have_count(2)
        expect(panel.locator('.bulk-foot')).to_be_in_viewport()
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    finally:
        context.close()


@pytest.mark.parametrize('case', ['sufficient', 'shortfall', 'last peer', 'mixed'])
def test_the_approver_sees_each_closure_independently_of_pooled_cover(browser, live_server, h, case):
    one, _, three = h.seed['people']
    optional_staffing(h)
    scope = {'service_ids': [h.seed['services'][0]]}
    cover = h.policy({'kind': 'minimum_cover', 'aggregation': 'service_group',
                      'minimum': 2 if case == 'shortfall' else 1}, scope=scope)
    if case == 'mixed':
        h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope=scope)
    duty = series(h, 'Synthetic Tuesday list', 1, [one], 0, timezone=TEST_ZONE)
    away_all_week(h, one)
    w = materialise(h, duty, h.workspace(end='2026-10-13'))
    if case != 'last peer':
        w = h.shift(w, *at(6), people=[three])['workspace']
    # A separate close outside the planner's visible week must retain its own reason and place.
    later_reason = 'Later session closed for a different reason'
    w = h.shift(w, *at(12), people=[], service=1, location=1)['workspace']
    later = next(s for s in h.detail(w)['shifts'] if s['location_id'] == h.seed['locations'][1])
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'action': 'cancel',
                  'shift_ids': [later['id']], 'reason': later_reason}, revision=w['revision'])['workspace']

    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 1000})
    try:
        show(page, f"schedule/week/2026-10-05?edit={w['id']}")
        _, panel = open_panel(page)
        box = panel.get_by_role('checkbox')
        expect(box).not_to_be_checked()
        box.press('Space')
        status = panel.get_by_role('status')
        expect(status).to_contain_text('Rules apply to 1 selected session.')
        warning = (PER_SESSION + ' ' if case == 'mixed' else '') + POOLED
        expect(status).to_contain_text(warning)
        primary = panel.get_by_role('button', name='Close 1 session', exact=True)
        reason = panel.get_by_label('Reason', exact=True)
        reason.fill(REASON)
        expect(primary).to_have_accessible_description(warning)
        primary.press('Enter')
        confirm = panel.get_by_role('button', name='Confirm close 1 session?', exact=True)
        expect(panel.locator('.bulk-foot').get_by_text(warning, exact=True)).to_be_visible()
        expect(reason).to_have_value(REASON)
        expect(confirm).to_have_accessible_description(warning)
        confirm.press('Enter')
        expect(page.locator('.toast').filter(has_text='1 session closed')).to_be_visible()
    finally:
        context.close()

    detail = h.detail(w)
    w = detail['workspace']
    closed = [s for s in detail['shifts'] if s['cancelled']]
    assert len(closed) == 2
    if case == 'last peer':
        assert closed == detail['shifts']
    checked = h.lifecycle(w, 'validate')['workspace']['validation']
    gaps = [f for f in checked['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == cover['id']]
    assert bool(gaps) == (case == 'shortfall')
    if gaps:
        assert all(f['severity'] == 'error' for f in gaps)
        refusal = h.lifecycle(w, 'submit', status=422)['error']
        assert refusal['code'] == 'VALIDATION_FAILED' and h.detail(w)['workspace']['status'] == 'draft'
    else:
        w = h.lifecycle(w, 'submit')['workspace']

    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 1000})
    try:
        if gaps:
            show(page, f"schedule/week/2026-10-05?edit={w['id']}")
            page.get_by_role('button', name='Rota tools', exact=True).press('Enter')
            page.get_by_role('menu', name='Rota tools').get_by_role('menuitem', name='Fix list', exact=False).press('Enter')
            actual = h.get('approver', f"/api/workspaces/{w['id']}/fix-list")
            cause = next(c for c in actual['causes'] if c['level'] == 'must'
                         and any(e.get('rule_id') == cover['id'] and e['code'] == 'SCOPED_COVERAGE_GAP' for e in c['evidence']))
            expect(page.locator(f'li[data-cause="{cause["id"]}"]')).to_contain_text(cause['sentence'])
            expect(page.get_by_role('button', name='Approve rota', exact=True)).to_have_count(0)
            review = page
        else:
            navigate(page, 'schedule?approve=' + w['id'])
            review = page.get_by_role('dialog', name='Approve rota', exact=True)
            expect(review.locator('li[data-level="must"]')).to_have_count(0)
        closures = review.get_by_role('region', name='Closed sessions', exact=True)
        expect(closures.get_by_role('heading')).to_have_text('Closed sessions (2)')
        expect(closures).to_contain_text('Review each closure and its reason, including when the rota check shows no cover gap.')
        rows = closures.locator('tbody tr')
        expect(rows).to_have_count(2)
        locations = {r['id']: r['name'] for r in h.get('approver', '/api/catalogues')['locations']}
        for i, (day, place, reason) in enumerate([('Tue 6 Oct', 0, REASON), ('Mon 12 Oct', 1, later_reason)]):
            expect(rows.nth(i).get_by_role('cell')).to_have_text([
                f'{day} · 08:00 – {day} · 12:00', locations[h.seed['locations'][place]], reason])
        expect(closures).not_to_contain_text(PRIVATE)
    finally:
        context.close()

    if gaps:
        context, page = sign_in(browser, live_server, 'auditor', {'width': 1440, 'height': 1000})
        try:
            navigate(page, 'schedule/issues?draft=' + w['id'])
            expect(page.locator(f'li[data-cause="{cause["id"]}"]')).to_be_visible()
            expect(page.get_by_role('region', name='Closed sessions')).to_have_count(0)
            expect(page.locator('#main')).not_to_contain_text(later_reason)
        finally:
            context.close()


def test_amendment_closure_review_uses_the_local_start_day(browser, live_server, h):
    publication = published_rota(h)
    h.publish(replacement(h, publication))
    w = h.workspace('Amendment', base=publication)
    # The effective period ends at the start of the eighth. The overnight session begins inside it.
    for start, end, reason in [(at(7, '22')[0], at(8, end='02')[1], 'Overnight session closed'),
                               (*at(8, '00', '04'), 'Later session closed')]:
        w = h.shift(w, start, end, people=[])['workspace']
        session = next(s for s in h.detail(w)['shifts'] if not s['cancelled'] and not s['participants'])
        w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [session['id']],
                      'action': 'cancel', 'reason': reason}, revision=w['revision'])['workspace']
    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 1000})
    try:
        navigate(page, 'schedule/issues?draft=' + w['id'])
        closed = page.get_by_role('region', name='Closed sessions', exact=True)
        expect(closed.get_by_role('heading')).to_have_text('Closed sessions (1)')
        expect(closed).to_contain_text('Wed 7 Oct · 22:00 – Thu 8 Oct · 02:00')
        expect(closed).to_contain_text('Overnight session closed')
        expect(closed).not_to_contain_text('Later session closed')
    finally:
        context.close()
