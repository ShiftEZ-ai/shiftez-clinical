"""UX audit B2 (web): the step a button takes is its name, locking is one click with Undo, lists never keep a typed
search, one way to record leave, the auto-schedule review counts its cards, plain words. Desktop at 1440 and 1024, light
and dark; the employee views on a phone."""
import re
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect
from sqlalchemy import insert

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.availability import AVAILABILITY_LIST_LIMIT
from packages.contracts.schemas import ABSENCE_REPORT_LABEL
from packages.domain.time import aware, local_midnight

from .governance_support import identity
from .test_browser import browser, live_server, navigate, open_rota, open_config, pick_calendar_layout, sign_in, route_fetch, holding, reconnect, restart_app, wait_held, wait_until, pause_clock, drawn_duty  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_leave_types import selected
from .test_published_operational import absence, approved_leave_and_reclassified_meeting, issue, replace_reported_duty, report_duty, update_duty
from .test_rotation_leave_policy import record_away, resident

from .test_browser import choose_radio, close_popover, view_settings, DRAFT_CHIP, draft_chip  # noqa: F401
pytestmark = pytest.mark.browser
DESKTOP = [({'width': 1440, 'height': 1000}, 'light'), ({'width': 1024, 'height': 900}, 'dark')]
PHONE = {'width': 390, 'height': 844}


def schedule_read(url):
    """The Schedule's own read of the days it shows. Staff Home reads the one day of the next duty (who you are with) from
    the same address, and that answer can still land after Home is left."""
    parts = urlsplit(url)
    if parts.path != '/api/schedule/sessions':
        return False
    query = parse_qs(parts.query)
    return date.fromisoformat(query['end'][0]) - date.fromisoformat(query['start'][0]) > timedelta(days=1)


def themed(browser, origin, role, viewport, theme):
    context, page = sign_in(browser, origin, role, viewport=viewport)
    page.emulate_media(color_scheme=theme)
    return context, page


def two_sessions(h, name='Lock rota'):
    w = h.workspace(name)
    for day in (4, 5):
        w = h.shift(w, start=f'2026-10-{day:02}T08:00:00+02:00', end=f'2026-10-{day:02}T12:00:00+02:00')['workspace']
    return h.lifecycle(w, 'validate')['workspace']


def locked(h, w):
    return [s['locked'] for s in sorted(h.detail(w)['shifts'], key=lambda s: s['start'])]


def test_rapid_draft_locks_and_undos_follow_each_saved_revision(browser, live_server, h):
    w = h.workspace('Rapid draft edits')
    for day in (4, 5, 6):
        w = h.shift(w, start=f'2026-10-{day:02}T08:00:00+02:00', end=f'2026-10-{day:02}T12:00:00+02:00')['workspace']
    first = min(h.detail(w)['shifts'], key=lambda s: s['start'])
    w = h.command('coordinator', 'shift.action',
        {'workspace_id': w['id'], 'shift_ids': [first['id']], 'action': 'lock', 'reason': 'Locked on the schedule'},
        None, w['revision'])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    context, page = themed(browser, live_server, 'coordinator', *DESKTOP[0])
    held = []
    sent = {'shift.action': [], 'workspace.undo': []}

    def capture(route):
        body = route.request.post_data_json or {}
        kind = body.get('kind')
        if kind not in sent:
            return route.continue_()
        calls = sent[kind]
        calls.append(body)
        if len(calls) == 1:
            held.append(route)
        else:
            route.continue_()

    def release():
        route = held.pop()
        response = route_fetch(route)
        assert response.ok
        route.fulfill(response=response)

    def lock(index):
        page.locator(DRAFT_CHIP).nth(index).click(button='right')
        page.get_by_role('menuitem', name=re.compile(r'^Lock this session\b')).click()

    try:
        open_rota(page, w['id'])
        page.route('**/api/commands', capture)
        lock(1)
        wait_held(page, held)
        lock(2)
        release()
        expect(page.get_by_role('button', name=re.compile(r'^Unlock .* on '))).to_have_count(3)
        assert locked(h, w) == [True, True, True]
        assert [c['expected_revision'] for c in sent['shift.action']] == [w['revision'], w['revision'] + 1]

        undo = page.get_by_role('button', name=re.compile(r'^Undo last edit, You'))
        undo.click()
        wait_held(page, held)
        undo.click()
        undo.click()
        release()
        wait_until(page, lambda: locked(h, w) == [False, False, False], 'All three rapid undos must save')
        assert [c['expected_revision'] for c in sent['workspace.undo']] == list(range(w['revision'] + 2, w['revision'] + 5))
        assert len({c['payload']['undo_of'] for c in sent['workspace.undo']}) == 3
    finally:
        for route in held:
            route.abort()
        context.close()


def test_locking_is_one_click_with_undo_and_shows_where_it_is(browser, live_server, h):
    viewport, theme = DESKTOP[0]
    w = two_sessions(h)
    context, page = themed(browser, live_server, 'coordinator', viewport, theme)
    try:
        open_rota(page, w['id'])
        # The session panel: Lock, no reason, no impact preview; Undo in the message.
        page.locator(DRAFT_CHIP).first.click()
        panel = page.locator('.wk-panel')
        panel.get_by_role('button', name='Lock', exact=True).click()
        expect(page.locator('dialog.dialog')).to_have_count(0)  # no reason or impact step
        toast = page.locator('.toast').filter(has_text='Session locked')
        expect(toast).to_be_visible()
        lock_mark = page.get_by_role('button', name=re.compile(r'^Unlock .* on 4 Oct 2026'))
        expect(lock_mark).to_be_visible()  # the locked state is on the schedule
        assert locked(h, w) == [True, False]
        toast.get_by_role('button', name='Undo').click()
        expect(lock_mark).to_have_count(0)
        assert locked(h, w) == [False, False]
        # Right-click a person: Lock this session; then the lock mark unlocks it in one click.
        page.locator(DRAFT_CHIP).first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Lock this session')).click()
        expect(lock_mark).to_be_visible()
        assert locked(h, w) == [True, False]
        bar = page.locator('#selection-bar')
        before_unlock = bar.get_attribute('data-bar')
        lock_mark.click()
        expect(lock_mark).to_have_count(0)
        assert locked(h, w) == [False, False]
        # The unlock patches the grid before the refresh replaces its selection bar.
        expect(bar).not_to_have_attribute('data-bar', before_unlock)
        # The selection bar never calls a staffed session "open"; Lock there is instant too.
        page.locator('.wk-check').first.check()
        expect(bar).not_to_contain_text('open')
        # A menu of one entry is a needless step: Lock alone stands in the bar.
        expect(bar.get_by_role('button', name='Lock', exact=True)).to_be_visible()
        expect(bar.get_by_role('button', name='More actions', exact=True)).to_have_count(0)
        # With a locked session picked too, Lock and Unlock share the menu.
        page.locator(DRAFT_CHIP).nth(1).click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Lock this session')).click()
        wait_until(page, lambda: locked(h, w) == [False, True], 'The second session must be locked')
        page.locator('.wk-check').nth(1).check()
        # A refresh already in flight when More opens replaces its bar. The same selected session stays actionable.
        draft = re.compile(rf"/api/workspaces/{w['id']}(\?.*)?$")
        more = bar.get_by_role('button', name=re.compile('More'))
        # The focus has moved from the tick to More, as a keyboard user's does: a pulse waits while a field has focus
        # (app.ts readerBusy), so the refresh starts only now.
        more.focus()
        expect(more).to_be_focused()
        # Pause the fallback poll so it cannot supply the pulse that the online event owes.
        pause_clock(page)
        with holding(page) as held:
            held.hold(draft)
            reconnect(page)
            wait_held(page, held[draft])
            # Reconnect again while the first pulse still owns the refresh. Its draft read started before this outage.
            pulse = '**/api/pulse'
            held.hold(pulse)
            reconnect(page)
            held.release(draft)
            wait_held(page, held[pulse])
            page.clock.resume()
            held.hold(draft)
            more.focus()
            expect(more).to_be_focused()
            held.release(pulse)
            wait_held(page, held[draft])
            before_menu = bar.get_attribute('data-bar')
            more.click()
            item = page.get_by_role('menuitem', name='Lock', exact=True)
            expect(item).to_be_visible()
            held.release(draft)
        expect(bar).not_to_have_attribute('data-bar', before_menu)
        expect(more).to_have_attribute('aria-expanded', 'true')
        # The open menu sits above messages: a message left by the steps above never takes the click meant for Lock.
        assert page.evaluate("""() => +getComputedStyle(document.querySelector('.popover[role=menu]')).zIndex
            > +getComputedStyle(document.getElementById('toast-tray')).zIndex""")
        item.click()
        expect(lock_mark).to_be_visible()
        assert locked(h, w) == [True, True]
        expect(page.locator('dialog.dialog')).to_have_count(0)
    finally:
        context.close()


def test_a_right_click_menu_stays_on_its_session_when_a_refresh_redraws_the_schedule(browser, live_server, h):
    """D-057: a redraw already on its way when a person's right-click menu opens used to close it (its name on the grid
    was replaced). The menu stays open on the same person's place, the focus inside it, and it is filled again for the
    session as it is now: locked elsewhere meanwhile, it offers Unlock, never the Lock it was opened with."""
    w = two_sessions(h, 'Kept menu rota')
    context, page = themed(browser, live_server, 'coordinator', *DESKTOP[0])
    try:
        open_rota(page, w['id'])
        chip = page.locator(DRAFT_CHIP).first
        expect(chip).to_be_visible()
        # A draft opens on its window: its first menu reads it whole; the refresh below then reads the whole rota again.
        chip.click(button='right')
        expect(page.get_by_role('menu')).to_be_visible()
        page.keyboard.press('Escape')
        expect(page.get_by_role('menu')).to_have_count(0)
        held = []
        draft = re.compile(rf"/api/workspaces/{w['id']}(\?.*)?$")
        page.route(draft, lambda route: held.append(route))
        # Someone else locks the first session; this page's background refresh is reading the rota when the menu opens.
        now = h.detail(w)
        first = sorted(now['shifts'], key=lambda s: s['start'])[0]
        h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [first['id']], 'action': 'lock',
                                                  'reason': 'Locked elsewhere'}, None, now['workspace']['revision'])
        reconnect(page)
        wait_held(page, held)
        chip.click(button='right')
        menu = page.get_by_role('menu')
        expect(menu.get_by_role('menuitem', name=re.compile('^Lock this session'))).to_be_visible()
        chip.evaluate('b => { window.fixtureOldChip = b; }')
        for route in held:  # continue first: removing the last interceptor resumes held routes (Playwright 1.63+, test_browser.Held)
            route.continue_()
        page.unroute(draft)
        wait_until(page, lambda: page.evaluate('!window.fixtureOldChip.isConnected'), 'the schedule was never redrawn')
        unlock = menu.get_by_role('menuitem', name=re.compile('^Unlock this session'))
        expect(unlock).to_be_visible()
        expect(menu.get_by_role('menuitem', name=re.compile('^Lock this session'))).to_have_count(0)
        expect(menu.locator(':focus')).to_have_count(1)  # the focus stays in the menu
        expect(chip).to_have_attribute('aria-expanded', 'true')  # the name now on the grid
        unlock.click()
        expect(page.get_by_role('button', name=re.compile(r'^Unlock .* on 4 Oct 2026'))).to_have_count(0)
        assert locked(h, w) == [False, False]
    finally:
        context.close()


def test_draft_button_says_submit_for_review_and_the_logo_goes_home(browser, live_server, h):
    viewport, theme = DESKTOP[1]
    w = two_sessions(h, 'Submit rota')
    context, page = themed(browser, live_server, 'coordinator', viewport, theme)
    try:
        open_rota(page, w['id'])
        expect(page.get_by_role('button', name='Publish…', exact=True)).to_have_count(0)
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Submit Submit rota for review')
        expect(dialog.get_by_role('button', name='Submit for review', exact=True)).to_be_visible()
        # One way out of a dialog besides Cancel: the × (no second "Close" word).
        expect(dialog.get_by_role('button', name='Close dialog')).to_have_text('')
        dialog.get_by_role('button', name='Close dialog').click()
        expect(dialog).to_have_count(0)
        page.get_by_role('link', name=re.compile('^Home')).click()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
    finally:
        context.close()


def test_lists_never_keep_a_typed_search_and_say_when_rows_are_hidden(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'people')
        table = page.locator('#main .dt').first
        strip = table.locator('.dt-filtered')
        expect(strip).to_be_hidden()
        table.get_by_role('searchbox').first.fill('Staff 01')
        expect(strip).to_contain_text(re.compile(r'Filtered: 1 of \d+ people shown'))
        strip.get_by_role('button', name='Show all').click()
        expect(strip).to_be_hidden()
        expect(table.get_by_role('searchbox').first).to_have_value('')
        table.get_by_role('searchbox').first.fill('Staff 01')
        page.reload()
        navigate(page, 'people')
        expect(page.locator('#main .dt').first.get_by_role('searchbox').first).to_have_value('')
    finally:
        context.close()


def test_coordinator_records_leave_in_one_place_with_a_type_and_dates_that_follow(browser, live_server, h):
    viewport, theme = DESKTOP[1]
    context, page = themed(browser, live_server, 'coordinator', viewport, theme)
    try:
        navigate(page, 'requests')
        page.get_by_role('button', name='New request', exact=True).click()
        dialog = page.get_by_role('dialog', name='New request')
        expect(dialog.get_by_role('radio', name=re.compile('^Record leave or absence'))).to_be_visible()
        expect(dialog.get_by_role('radio', name=re.compile('^Leave An approver'))).to_have_count(0)  # one way in
        dialog.get_by_role('radio', name=re.compile('^Record leave or absence')).check()
        dialog.get_by_label('Staff 01(test)', exact=True).check()
        expect(dialog.get_by_label('Type', exact=True)).to_be_visible()  # the one Type picker (maintenance), no free text
        dialog.get_by_label('Type', exact=True).select_option(label='Annual')
        dialog.get_by_label('All day').uncheck()
        start = dialog.get_by_label('Unavailable from', exact=True)
        start.fill('2026-10-12T08:00')
        start.press('Tab')
        expect(dialog.get_by_label('Unavailable until', exact=True)).to_have_value('Mon 12 Oct 2026')  # the end follows
        dialog.get_by_label('Unavailable until', exact=True).fill('2026-10-14T16:00')
        dialog.get_by_label('All day').check()
        expect(dialog.get_by_label('First day', exact=True)).to_have_value('Mon 12 Oct 2026')  # typed dates kept
        expect(dialog.get_by_label('Last day', exact=True)).to_have_value('Wed 14 Oct 2026')
        dialog.get_by_label('Reason', exact=True).fill('Family trip')
        dialog.get_by_role('button', name='Record leave', exact=True).click()
        expect(dialog).to_have_count(0)
        with transaction(h.app.state.engine) as db:
            row = db.query(m.Availability).filter(m.Availability.person_id == h.seed['people'][0]).one()
            assert row.leave_type_id == selected(h, 'ANNUAL')['id'] and row.kind == 'recorded_leave'
    finally:
        context.close()


def test_own_request_says_someone_else_decides(browser, live_server, h):
    department = h.get('staff', '/api/me')['department']['id']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['staff'], department_id=department, role='approver', starts_on=date(2020, 1, 1)))
    made = h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'leave', 'start': '2026-10-20T00:00:00+02:00',
                                                 'end': '2026-10-21T00:00:00+02:00', 'private_reason': 'Own leave'})['record']
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        navigate(page, f"requests?open={made['id']}")
        panel = page.locator('.request-panel')
        expect(panel).to_contain_text("Another approver decides: you can't approve your own request")
        expect(panel.get_by_role('button', name='Approve', exact=True)).to_have_count(0)
    finally:
        context.close()


# In the earlier look only until the new Month says "Leave approved" too (#5040).
def test_staff_see_approved_leave_on_their_published_duty(browser, live_server, h):
    person, peer = h.seed['people'][:2]
    workspace = h.workspace('Published with leave')
    duties = []
    for day in (5, 6, 7):
        start, end = f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00'
        issued = h.shift(workspace, start, end, people=[person, peer])
        workspace = issued['workspace']
        duties.append(issued['shift_id'])
    h.publish(workspace)
    approved, pattern, assignable = duties
    absence(h, 'leave', '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    absence(h, 'pattern')  # Tuesday's weekly pattern has no leave record.
    typ = h.configure('leave_types', {'name': 'Assignable study', 'short_code': 'ASSTDY', 'counts_as_unavailable': False})['record']
    nonblocking = h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'leave_type_id': typ['id'],
        'start': '2026-10-07T08:00:00+02:00', 'end': '2026-10-07T12:00:00+02:00', 'private_reason': 'Study',
    })['record']
    assert not nonblocking['counts_as_unavailable']
    context, page = themed(browser, live_server, 'staff', PHONE, 'dark')
    try:
        for viewport, route in ((PHONE, 'schedule/week/2026-10-05'), (DESKTOP[0][0], 'schedule/month/2026-10-05')):
            page.set_viewport_size(viewport)
            navigate(page, route)
            for sid, words in ((approved, 'Leave approved'), (pattern, 'Your duty overlaps unavailability'), (assignable, '')):
                if viewport == PHONE:
                    duty = page.locator(f'.ag-item.mine[data-session="{sid}"]')
                    expect(duty).to_be_visible()
                    if words:
                        expect(duty.locator('.ag-leave')).to_have_text(words)
                    else:
                        expect(duty.locator('.ag-leave')).to_have_count(0)
                else:
                    duty = drawn_duty(page, sid, person)
                    expect(duty).to_be_visible()
                    if words:
                        expect(duty).to_have_accessible_name(re.compile(words))
                    else:
                        expect(duty).not_to_have_accessible_name(re.compile('Leave approved|unavailability'))
    finally:
        context.close()


def pin_schedule_changes(page, pulse):
    page.add_init_script('window.EventSource = undefined')
    page.route('**/api/pulse', lambda route: route.fulfill(json=pulse))
    restart_app(page)


@pytest.mark.parametrize('viewport,role', [(PHONE, 'staff'), (DESKTOP[0][0], 'linked-coordinator')], ids=['phone', 'coordinator-desktop'])
def test_staff_warm_leave_after_another_actor_undoes_rotation_approval(browser, live_server, h, viewport, role):
    _, pub, (cleared, weekly, approved, other, reported) = issue(h, days=(5, 6, 7, 8, 9))
    person = h.seed['people'][0]
    if role != 'staff':
        identity(h, role, ['coordinator', 'staff'], person)
    shifts = h.get('staff', f'/api/publications/{pub}')['snapshot']['shifts']
    assignment, = next(s for s in shifts if s['id'] == reported)['participants']
    report = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
        'assignment_id': assignment['id'], 'reason': 'Synthetic private report'})['record']
    resident(h, 'needs_approval')
    routed = record_away(h, start='2026-10-05T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')
    assert routed['approval_required']
    request = routed['record']
    decision = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Reviewed leave'},
                         request['id'], request['revision'])['record']
    absence(h, 'pattern')  # Tuesday's pattern survives Undo of the overlapping approval.
    absence(h, 'leave', '2026-10-07T09:00:00+02:00', '2026-10-07T10:00:00+02:00')
    absence(h, 'actual_absence', '2026-10-08T09:00:00+02:00', '2026-10-08T10:00:00+02:00')
    context, page = sign_in(browser, live_server, role, viewport=viewport)
    view = page.locator('#schedule-view')
    generic = 'Your duty overlaps unavailability'
    approved_words = 'Leave approved' if role == 'staff' else generic

    def check(shift, words, grid=False):
        if viewport == PHONE and not grid:
            duty = view.locator(f'.ag-item.mine[data-session="{shift}"]')
            mark = duty.locator('.ag-leave')
        else:
            duty = view.locator(f'.pchip[data-shift="{shift}"][data-person="{person}"]')
            mark = view.locator(f'.wk-cell[data-session~="{shift}"]').get_by_text(words or generic, exact=True)
            if words:
                expect(duty).to_have_accessible_name(re.compile(re.escape(words)))
                expect(duty).to_have_class(re.compile(r'\babsent\b'))
            else:
                expect(duty).not_to_have_class(re.compile(r'\babsent\b'))
                expect(duty).not_to_have_accessible_name(re.compile('Leave approved|unavailability'))
        expect(duty).to_be_visible()
        if words:
            expect(mark).to_be_visible()
            expect(mark).to_have_text(words)
        else:
            expect(mark).to_have_count(0)

    try:
        # Delay change delivery. Both duty windows, the live check and the shared leave reply come from the server.
        pin_schedule_changes(page, h.get(role, '/api/pulse'))
        reads = []
        page.on('request', lambda req: reads.append(req.url))
        coverage = f'/api/publications/{pub}/coverage'
        with page.expect_response(lambda r: r.url.endswith(coverage) and r.ok) as checked:
            navigate(page, 'schedule/month/2026-10-05?edit=none')
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        findings = checked.value.json()['evaluation']['findings']
        assert any(f.get('shift_id') == cleared and f.get('person_id') == person and f['code'] == 'UNAVAILABLE'
                   for f in findings) == (role != 'staff')
        check(cleared, approved_words)
        check(weekly, approved_words)
        if viewport == PHONE:
            pick_calendar_layout(page, 'Grid')
            check(cleared, approved_words, grid=True)
            pick_calendar_layout(page, 'Agenda')
            check(cleared, approved_words)
        leave_reads = [url for url in reads if '/api/availability?' in url]
        assert bool(leave_reads) == (role == 'staff')
        assert all(url.endswith('start=2026-10-05&end=2026-10-10') for url in leave_reads)
        warmed = len(leave_reads)
        pinned = 'schedule/month/2026-10-05?edit=none&source='+pub
        navigate(page, pinned)
        check(cleared, approved_words)
        h.command('approver', 'request.undo', {'reason': 'Withdraw approval'}, decision['id'], decision['revision'])
        anchor = date(2026, 10, 5)
        start = anchor - timedelta(days=(anchor.weekday() - h.get('staff', '/api/me')['organisation']['week_start']) % 7)
        window = f'/api/schedule/sessions?start={start}&end={start + timedelta(days=7)}'
        with page.expect_response(lambda r: r.url.endswith(coverage) and r.ok) as rechecked:
            with page.expect_response(lambda r: r.url.endswith(window) and r.ok) as fresh:
                navigate(page, 'schedule/week/2026-10-05')
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        assert not any(f.get('shift_id') == cleared and f['code'] == 'UNAVAILABLE'
                       for f in rechecked.value.json()['evaluation']['findings'])
        conflicts = {s['id']: [c for c in s.get('double_booking_conflicts', []) if c['person_id'] == person]
                     for s in fresh.value.json()['shifts']}
        assert conflicts[cleared] == conflicts[reported] == [] and all(conflicts[s] for s in (weekly, approved, other))
        reported_duty = next(s for s in fresh.value.json()['shifts'] if s['id'] == reported)
        assert [(r['request_id'], r['status']) for r in reported_duty['absence_reports']] == [(report['id'], 'submitted')]
        check(cleared, '')
        check(weekly, generic)
        check(approved, approved_words)
        check(other, generic)
        if viewport == PHONE:
            pick_calendar_layout(page, 'Grid')
            check(cleared, '', grid=True)
            check(weekly, generic, grid=True)
            check(approved, approved_words, grid=True)
        expect(view.locator(f'.pchip[data-shift="{reported}"][data-person="{person}"]')).to_have_class(re.compile(r'\babsent\b'))
        # The range picker redraws the Month that was open before Undo without a page navigation.
        panel = view_settings(page.locator('.planner-toolbar'))
        month = '/api/schedule/sessions?start=2026-10-01&end=2026-11-01'
        with page.expect_response(lambda r: r.url.endswith(month) and r.ok) as reopened:
            choose_radio(panel, 'Range', 'Month')
        close_popover(page)
        assert reopened.value.json()['current_availability_revision'] == fresh.value.json()['current_availability_revision']
        expect(view).to_have_attribute('aria-label', 'Month view')
        check(cleared, '', grid=viewport == PHONE)
        check(weekly, generic, grid=viewport == PHONE)
        check(approved, approved_words, grid=viewport == PHONE)
        with page.expect_response(lambda r: r.url.endswith('/api/publications/'+pub) and r.ok) as detail:
            navigate(page, pinned)
        assert detail.value.json()['current_availability_revision'] == fresh.value.json()['current_availability_revision']
        check(cleared, '', grid=viewport == PHONE)
        check(weekly, generic, grid=viewport == PHONE)
        navigate(page, 'schedule/list/2026-10-05?range=week')
        clear_row = view.locator(f'[data-row][data-session="{cleared}"]')
        expect(clear_row).to_be_visible()
        expect(clear_row).not_to_contain_text('Absent · needs cover')
        expect(clear_row).not_to_contain_text('(absent)')
        for sid in (weekly, approved, other, reported):
            expect(view.locator(f'[data-row][data-session="{sid}"]')).to_contain_text('Absent · needs cover')
        assert sum('/api/availability?' in url for url in reads) == warmed + int(role == 'staff')
        if viewport != PHONE:
            navigate(page, 'schedule/day/2026-10-07')
            bar = view.locator('button.sd-bar')
            expect(bar.get_by_text(approved_words, exact=True)).to_be_visible()
            expect(bar).to_have_accessible_name(re.compile(approved_words))
            bar.hover()
            expect(page.locator('.hovercard').get_by_text(approved_words, exact=True)).to_be_visible()
    finally:
        context.close()


def test_input_only_rotation_removal_refreshes_coverage_and_pinned_duty(browser, live_server, h):
    viewport = DESKTOP[0][0]
    from .test_rotation_withdrawal import remove
    _, pub, (sid,) = issue(h, days=(6,))
    _, value, _ = resident(h, create=False)
    rotation = h.configure('rotations', {**value, 'starts_on': '2026-10-06', 'ends_on': '2026-10-07',
                                         'department_available': False})['record']
    person = h.seed['people'][0]
    identity(h, 'linked-planner', ['coordinator', 'staff'], person)
    context, page = sign_in(browser, live_server, 'linked-planner', viewport=viewport)
    path = '/api/publications/'+pub
    pinned = 'schedule/month/2026-10-06?edit=none&source='+pub
    def duty_words(away):
        chip = page.locator(f'#schedule-view .pchip[data-shift="{sid}"][data-person="{person}"]')
        expect(chip).to_be_visible()
        if away:
            expect(chip).to_have_class(re.compile(r'\babsent\b'))
            expect(chip).to_have_accessible_name(re.compile('Your duty overlaps unavailability'))
        else:
            expect(chip).not_to_have_class(re.compile(r'\babsent\b'))
            expect(chip).not_to_have_accessible_name(re.compile('unavailability|absent|Leave approved', re.I))

    try:
        pin_schedule_changes(page, h.get('linked-planner', '/api/pulse'))
        navigate(page, pinned)
        duty_words(True)
        with page.expect_response(lambda r: r.url.endswith(path+'/coverage') and r.ok) as before:
            navigate(page, 'schedule/month/2026-10-06?edit=none')
        old = before.value.json()
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        assert any(f.get('shift_id') == sid and f['code'] == 'EXTERNAL_ROTATION' for f in old['evaluation']['findings'])
        assert remove(h, [rotation])['removed'] == 1
        with page.expect_response(lambda r: r.url.endswith(path+'/coverage') and r.ok) as after:
            navigate(page, 'schedule/week/2026-10-06?edit=none')
        new = after.value.json()
        assert new['input_revision'] > old['input_revision'] and new['availability_revision'] == old['availability_revision']
        assert not any(f.get('shift_id') == sid and f['code'] == 'EXTERNAL_ROTATION' for f in new['evaluation']['findings'])
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        duty_words(False)
        with page.expect_response(lambda r: r.url.endswith(path) and r.ok) as reopened:
            navigate(page, pinned)
        assert reopened.value.json()['current_input_revision'] == new['input_revision']
        duty_words(False)
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
def test_submitted_report_marks_only_its_own_published_duty(browser, live_server, h, viewport):
    from .test_published_changes import change
    from .test_browser_fe_c4 import sent_commands
    _, pub, (first, later, other) = issue(h, days=(5, 6, 8))
    shifts = {s['id']: s for s in h.get('staff', '/api/publications/'+pub)['snapshot']['shifts']}
    for sid in (first, later):
        report_duty(h, pub, shifts[sid]['participants'][0]['id'])
    changed = change(h, pub, shifts[other])
    submitted = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review other duty'},
                          target=pub, revision=changed['workspace']['revision'])
    approved = h.lifecycle(submitted['workspace'], 'approve', 'approver')['workspace']
    amended = h.lifecycle(approved, 'publish')['publication_id']
    clones = sorted(h.get('staff', '/api/publications/'+amended)['snapshot']['shifts'], key=lambda s: s['start'])
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    hero = page.locator('#main .home-hero')
    # The duty after the next one: the list's first row on a phone, the calendar's second duty on a desktop.
    coming = page.get_by_role('region', name='Coming up')
    upcoming = coming.locator('.home-duty-list li').first if viewport == PHONE else coming.locator('.hw-item.duty').nth(1)
    panel = page.locator('.dock-panel')
    ask = lambda container: container.get_by_role('button', name=ABSENCE_REPORT_LABEL, exact=True)

    def open_duty(shift, reported):
        navigate(page, 'schedule/week/2026-10-05?edit=none')
        if viewport == PHONE:
            pick_calendar_layout(page, 'Grid')
        aid = shift['participants'][0]['id']
        chip = page.locator(f'#schedule-view .pchip[data-assignment="{aid}"]')
        expect(chip).to_be_visible()
        if reported:
            expect(chip).to_have_class(re.compile(r'\babsent\b'))
        else:
            expect(chip).not_to_have_class(re.compile(r'\babsent\b'))
        expect(chip).not_to_have_accessible_name(re.compile('Leave approved'))
        chip.click()

    try:
        expect(hero).to_contain_text('Reported · waiting for approval')
        expect(upcoming.get_by_text('Reported', exact=True)).to_be_visible()
        open_duty(clones[0], True)
        expect(panel.get_by_text('Reported', exact=True)).to_be_visible()
        expect(ask(panel)).to_have_count(0)
        successor, _ = replace_reported_duty(h, amended, clones[0], clones[1])
        restart_app(page)
        navigate(page, 'home')
        expect(ask(hero)).to_be_visible()
        if viewport == PHONE:
            upcoming.get_by_role('button', name=re.compile('^Actions for ')).click()
            expect(page.get_by_role('menuitem', name=ABSENCE_REPORT_LABEL)).to_be_visible()
            page.keyboard.press('Escape')
        expect(upcoming).to_be_visible()
        expect(upcoming.get_by_text('Reported', exact=True)).to_have_count(0)
        replacements = sorted(h.get('staff', '/api/publications/'+successor)['snapshot']['shifts'], key=lambda s: s['start'])
        open_duty(replacements[0], False)
        expect(ask(panel)).to_be_visible()
        sent = sent_commands(page, ('request.create',))
        if viewport == PHONE:
            navigate(page, 'home')
            ask(hero).click()
        else:
            ask(panel).click()
        page.get_by_role('dialog', name=ABSENCE_REPORT_LABEL+'?').get_by_role('button', name='Tell the coordinator').click()
        expect(page.get_by_role('status').filter(has_text='Reported. An approver decides the absence')).to_be_visible()
        assignment = replacements[0]['participants'][0]['id']
        assert [(c['payload']['publication_id'], c['payload']['assignment_id']) for c in sent] == [(successor, assignment)]
        current = sorted(h.get('staff', '/api/publications/'+successor)['snapshot']['shifts'], key=lambda s: s['start'])
        assert [r['assignment_id'] for r in current[0]['absence_reports']] == [assignment]
        assert current[1]['absence_reports'] == []
        navigate(page, 'home')
        expect(hero).to_contain_text('Reported · waiting for approval')
        expect(upcoming.get_by_text('Reported', exact=True)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('viewport,mutation', [(PHONE, 'withdraw'), (DESKTOP[0][0], 'amend')],
                         ids=['phone-availability', 'desktop-input'])
def test_warm_home_waits_for_calendar_after_week_observes_new_duties(browser, live_server, h, viewport, mutation):
    _, pub, (first, second) = issue(h, (5, 6))
    issued = {s['id']: s for s in h.get('staff', '/api/publications/'+pub)['snapshot']['shifts']}
    report = report_duty(h, pub, issued[first]['participants'][0]['id'])['record']
    report_duty(h, pub, issued[second]['participants'][0]['id'])
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    hero = page.locator('.home-hero')
    coming = page.get_by_role('region', name='Coming up')
    upcoming = coming if viewport == PHONE else coming.locator('.hw-item.duty').nth(1)  # the calendar also holds the next duty
    calendar = re.compile(r'/api/calendar\?.*\bperson_id=')

    try:
        page.clock.set_fixed_time(page.evaluate('new Date().toISOString()'))
        # The initial Home draw also requests this URL. Finish it before reloading so
        # the response waiter cannot match a body that the reload will discard.
        expect(upcoming.get_by_text('Reported', exact=True)).to_have_count(1)
        with page.expect_response(lambda r: calendar.search(r.url) and r.ok) as warm:
            pin_schedule_changes(page, h.get('staff', '/api/pulse'))
        old = warm.value.json()
        expect(hero).to_contain_text('Reported · waiting for approval')
        expect(upcoming.get_by_text('Reported', exact=True)).to_have_count(1)

        if mutation == 'withdraw':
            h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': 'Able to attend'},
                      report['id'], report['revision'])
            current = issued[first]
        else:
            draft = h.workspace('Change one duty', base=pub)
            changed = next(s for s in h.detail(draft)['shifts'] if s['start'] == issued[first]['start'])
            draft = update_duty(h, draft, changed, service_ids=[h.seed['services'][1]])
            new_pub = h.publish(draft)['publication_id']
            current = next(s for s in h.get('staff', '/api/publications/'+new_pub)['snapshot']['shifts']
                           if s['start'] == issued[first]['start'])

        with page.expect_response(lambda r: schedule_read(r.url) and r.ok) as fresh:
            navigate(page, 'schedule/week/2026-10-05?edit=none')
        week = fresh.value.json()
        assert week['current_input_revision'] > old['input_revision']
        assert (week['current_availability_revision'] > old['availability_revision']) == (mutation == 'withdraw')
        duty = next(s for s in week['shifts'] if s['id'] == current['id'])
        assert duty['absence_reports'] == []
        assert len([s for s in week['shifts'] if s['absence_reports']]) == 1
        if viewport == PHONE:
            pick_calendar_layout(page, 'Grid')
        chip = page.locator(f'.pchip[data-assignment="{current["participants"][0]["id"]}"]')
        expect(chip).to_be_visible()
        expect(chip).not_to_have_class(re.compile(r'\babsent\b'))
        chip.click()
        expect(page.locator('.dock-panel').get_by_role('button', name=ABSENCE_REPORT_LABEL, exact=True)).to_be_visible()

        with holding(page) as held:
            held.hold(calendar)
            page.go_back()
            wait_held(page, held[calendar])
            expect(coming.locator('.loading[aria-busy=true]')).to_be_visible()
            expect(hero).to_be_hidden()
            with page.expect_response(lambda r: calendar.search(r.url) and r.ok) as returned:
                held.release(calendar)
        data = returned.value.json()
        assert data['input_revision'] == week['current_input_revision']
        assert data['availability_revision'] == week['current_availability_revision']
        expect(hero.get_by_role('button', name=ABSENCE_REPORT_LABEL, exact=True)).to_be_visible()
        expect(hero).not_to_contain_text('Reported')
        expect(upcoming.get_by_text('Reported', exact=True)).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('unchanged', [True, False], ids=['unchanged-amendment', 'unrelated-replacement'])
def test_old_home_replace_checks_the_current_assignment_on_click(browser, live_server, h, unchanged):
    from .test_published_changes import change

    _, pub, (first, second) = issue(h, (6, 7))
    issued = {s['id']: s for s in h.get('coordinator', '/api/publications/'+pub)['snapshot']['shifts']}
    report = report_duty(h, pub, issued[first]['participants'][0]['id'])['record']
    approved_report = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Arrange cover'},
                                report['id'], report['revision'])['record']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP[0][0])

    try:
        pin_schedule_changes(page, h.get('coordinator', '/api/pulse'))
        row = page.locator('.home-needs-list li[data-need=absence_reported]')
        replace = row.get_by_role('button', name='Replace', exact=True)
        expect(replace).to_be_visible()
        # The copy on the open Home page still names the original publication.
        if unchanged:
            # Publish while the absence is awaiting approval. Then approve it against
            # the issued successor, leaving the original Home row stale on purpose.
            waiting = h.command('approver', 'request.undo', {'reason': 'Reconsider the approval'},
                                report['id'], approved_report['revision'])['record']
            changed = change(h, pub, issued[second])
            sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review other duty'},
                             pub, changed['workspace']['revision'])['workspace']
            approved = h.lifecycle(sent, 'approve', 'approver')['workspace']
            new_pub = h.lifecycle(approved, 'publish')['publication_id']
            h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Arrange cover on current rota'},
                      report['id'], waiting['revision'])
            clone, = h.get('staff', '/api/publications/'+new_pub)['snapshot']['shifts']
            assert clone['id'] != first
        else:
            workspace = h.command('coordinator', 'workspace.create', {'name': 'Replacement rota',
                'starts_on': '2026-10-06', 'ends_on': '2026-10-11', 'replaces_publication_id': pub})['workspace']
            workspace = h.shift(workspace, issued[first]['start'], issued[first]['end'], people=[h.seed['people'][2]])['workspace']
            h.publish(workspace)

        path = f'/api/requests/{report["id"]}/absence-replacement'
        with page.expect_response(lambda r: r.url.endswith(path) and r.ok) as resolved:
            replace.click()
        action = resolved.value.json()['replace_action']
        if unchanged:
            assert (action['publication_id'], action['shift_id'], action['assignment_id']) == (
                new_pub, clone['id'], clone['participants'][0]['id'])
            expect(page.locator('.dock-panel').get_by_role('heading', name=re.compile('^Replace '))).to_be_visible()
            expect(page.locator(f'#schedule-view [data-shift="{clone["id"]}"]').first).to_be_visible()
        else:
            assert action is None
            expect(page.get_by_text('This report no longer has a current duty to replace.', exact=True)).to_be_visible()
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
            expect(row).to_have_count(0)
    finally:
        context.close()


def test_staff_approval_words_follow_current_decision_after_reclassification(browser, live_server, h):
    viewport = PHONE
    _, (meeting, edited, genuine), _, (original, _) = approved_leave_and_reclassified_meeting(h)
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    view = page.locator('#schedule-view')
    generic = 'Your duty overlaps unavailability'

    def notice(sid, words):
        mark = view.locator(f'.ag-item.mine[data-session="{sid}"] .ag-leave')
        expect(mark).to_be_visible()
        expect(mark).to_have_text(words)

    try:
        pin_schedule_changes(page, h.get('staff', '/api/pulse'))
        reads = []
        page.on('request', lambda req: reads.append(req.url) if '/api/availability?' in req.url else None)
        navigate(page, 'schedule/month/2026-10-05')
        notice(meeting, generic)
        notice(edited, 'Leave approved')
        notice(genuine, 'Leave approved')
        assert reads
        warmed = len(reads)
        changed = h.command('coordinator', 'availability.update', {'kind': 'external_commitment',
            'reason': 'Record the current commitment'}, original['id'], original['revision'])['record']
        assert changed['id'] == original['id'] and changed['request_id'] == original['request_id']
        with page.expect_response(lambda r: schedule_read(r.url) and r.ok) as fresh:
            navigate(page, 'schedule/week/2026-10-05')
        duty = next(s for s in fresh.value.json()['shifts'] if s['id'] == edited)
        assert [c['availability_id'] for c in duty['double_booking_conflicts']] == [original['id']]
        notice(edited, generic)
        notice(meeting, generic)
        notice(genuine, 'Leave approved')
        assert len(reads) == warmed + 1
    finally:
        context.close()


def test_staff_schedule_reports_missing_leave_and_retains_confirmed_cover(browser, live_server, h):
    viewport = PHONE
    person = h.seed['people'][0]
    early, late, clear = (date(2026, 10, d) for d in (5, 6, 7))
    _, _, (omitted, approved, unaffected) = issue(h, days=(early.day, late.day, clear.day))
    absence(h, 'leave')  # The partial page contains Tuesday's approval, but omits Monday's blocking record.
    zone = h.get('staff', '/api/me')['organisation']['timezone']
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Availability), [
            {'department_id': h.seed['department_id'], 'person_id': person, 'kind': 'recorded_leave',
             'start': local_midnight(day, zone), 'end': local_midnight(day + timedelta(days=1), zone),
             'counts_as_unavailable': day == early, 'private_reason': 'Synthetic range fixture',
             'recorded_by': h.seed['identities']['coordinator']}
            for day in [early] + [late] * (AVAILABILITY_LIST_LIMIT - 1)])
    window = f'start={early}&end={clear + timedelta(days=1)}'
    page_data = h.get('staff', '/api/availability?' + window)
    assert page_data['availability_partial']
    assert len(page_data['availability']) == AVAILABILITY_LIST_LIMIT
    assert all(aware(r['start']) >= local_midnight(late, zone) for r in page_data['availability'])
    assert [r['kind'] for r in page_data['availability'] if r['counts_as_unavailable']] == ['approved_leave']
    shifts = h.get('staff', '/api/schedule/sessions?' + window)['shifts']
    assert {s['id'] for s in shifts} == {omitted, approved, unaffected}
    assert {s['id'] for s in shifts if any(c['code'] == 'UNAVAILABLE' and c['person_id'] == person
                                           for c in s.get('double_booking_conflicts', []))} == {omitted, approved}
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    route = re.compile(r'/api/availability\?')
    try:
        page.route(route, lambda r: r.fulfill(status=503, json={'error': {'code': 'SERVER_BUSY', 'message': 'Busy'}}))
        navigate(page, f'schedule/week/{early}', alert=True)
        # Keep the failure in place through the live coverage redraw, which reads leave again.
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        view = page.locator('#schedule-view')
        retry = view.get_by_role('button', name='Retry loading your leave status', exact=True)
        expect(retry).to_be_visible()

        def check_duties(approval_known):
            for shift, blocked in ((omitted, True), (approved, True), (unaffected, False)):
                words = 'Leave approved' if shift == approved and approval_known else 'Your duty overlaps unavailability'
                duty = view.locator(f'.ag-item.mine[data-session="{shift}"]')
                expect(duty).to_be_visible()
                notice = duty.locator('.ag-leave')
                if blocked:
                    expect(notice).to_be_visible()
                    expect(notice).to_have_text(words)
                elif not approval_known:  # The failed leave read leaves this duty's leave status unknown.
                    expect(notice).to_have_text('Leave status unavailable')
                    expect(notice).to_have_class(re.compile(r'\bunknown\b'))
                else:
                    expect(notice).to_have_count(0)

        check_duties(approval_known=False)
        page.unroute(route)
        with page.expect_response(lambda response: route.search(response.url) and response.ok):
            retry.click()
        expect(view.get_by_text('Leave may be incomplete for these days', exact=True)).to_be_visible()
        expect(retry).to_have_count(0)
        check_duties(approval_known=True)
    finally:
        context.close()


def test_linked_programme_lead_opens_published_duty_without_staff_leave_read(browser, live_server, h):
    person = h.seed['people'][0]
    identity(h, 'linked-lead', ['programme_lead'], person)
    _, _, (shift,) = issue(h, days=(5,))
    account = h.get('linked-lead', '/api/me')
    assert account['roles'] == ['programme_lead'] and account['person_id'] == person
    assert 'schedule.read_team' in account['permissions']
    h.get('linked-lead', '/api/availability?start=2026-10-05&end=2026-10-06', status=403)
    context, page = sign_in(browser, live_server, 'linked-lead', viewport=PHONE)
    try:
        requests = []
        page.on('request', lambda req: requests.append(req.url))
        navigate(page, 'schedule/week/2026-10-05')
        view = page.locator('#schedule-view')
        duty = view.locator(f'.ag-item.mine[data-session="{shift}"]')
        expect(duty).to_be_visible()
        expect(view.get_by_text('Not available for your role.', exact=True)).to_have_count(0)
        duty.click()
        expect(page.locator('.dock-panel').get_by_role('heading', name='People', exact=True)).to_be_visible()
        assert not [url for url in requests if re.search(r'/api/availability(?:\?|$)', url)]
    finally:
        context.close()


def test_resolve_issues_offers_find_someone_for_an_open_place(browser, live_server, h):
    w = h.lifecycle(h.shift(h.workspace('Gap rota'), people=[])['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f"schedule/issues?draft={w['id']}&view=checks")
        page.locator('#main tbody tr[data-row]').first.get_by_role('checkbox').check()
        bar = page.get_by_role('toolbar', name='Bulk actions')
        expect(bar.get_by_role('button', name='Replace…')).to_have_count(0)
        bar.get_by_role('button', name='Find someone…').click()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        expect(page.locator('.wk-panel')).to_be_visible(timeout=15000)
    finally:
        context.close()


def test_new_draft_after_a_whole_month_is_the_next_whole_month(browser, live_server, h):
    h.workspace('October', start='2026-10-01', end='2026-11-01')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'schedule')
        page.get_by_role('button', name=re.compile('^(New rota|Switch draft · |Choose a draft)')).first.click()
        expect(page.get_by_role('dialog', name=re.compile('^(New rota|Drafts)$'))).to_be_visible()
        if not page.get_by_role('dialog', name='New rota', exact=True).count():
            page.get_by_role('dialog', name='Drafts', exact=True).get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        expect(dialog.get_by_label('First day', exact=True)).to_have_value('Sun 1 Nov 2026')
        expect(dialog.get_by_label('Last day', exact=True)).to_have_value('Mon 30 Nov 2026')
    finally:
        context.close()


@pytest.mark.todays_rules
def test_opening_a_rule_changes_nothing_until_turned_on(browser, live_server, h):
    viewport, theme = DESKTOP[0]
    flag(h)
    context, page = themed(browser, live_server, 'coordinator', viewport, theme)
    try:
        navigate(page, 'rules/duties_per_week')
        summary = page.locator('.rc-summary')
        expect(summary).to_contain_text('Off')
        footer = page.locator('.app-footer')
        expect(footer).to_contain_text('0 lines')  # U-21: the line count is the footer's, not the header's
        propose = page.get_by_role('button', name='Propose', exact=True)
        expect(propose).to_be_disabled()
        expect(propose).to_have_attribute('data-tip', 'Nothing to propose yet: change a line first.')
        summary.get_by_role('switch').check()
        expect(summary).to_contain_text('On')
        expect(footer).to_contain_text('1 line')  # the count follows the draft
        expect(page.get_by_role('button', name='Propose 2 changes', exact=True)).to_be_enabled()
    finally:
        context.close()


def test_auto_schedule_settings_keep_priorities_apart_from_advanced(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Auto-schedule & scoring')
        pane = page.locator('.config-pane')
        # Main choices holds what matters most, by name; the five weights show for a mix of the department's own. Search
        # tuning is under Fine tuning.
        expect(pane.get_by_role('tab', name='Main choices', exact=True)).to_have_attribute('aria-selected', 'true')
        expect(pane.get_by_label('Coverage weight', exact=True)).to_be_hidden()
        pane.get_by_role('radio', name='Your own mix', exact=True).check()
        expect(pane.get_by_label('Coverage weight', exact=True)).to_be_visible()
        expect(pane.get_by_role('region', name='Unsaved changes')).to_be_hidden()  # looking at the numbers changes nothing
        expect(pane.get_by_label('People tried first for each place', exact=True)).to_be_hidden()
        expect(pane).not_to_contain_text('Tolerance')
        expect(pane.get_by_label('First priority', exact=True)).to_have_count(0)
        pane.get_by_role('tab', name='Fine tuning', exact=True).click()
        expect(pane.get_by_label('People tried first for each place', exact=True)).to_be_visible()
        expect(pane.get_by_label('Coverage weight', exact=True)).to_be_hidden()
        assert page.evaluate('location.hash') == '#configuration/auto_schedule'
        open_config(page, 'Opening hours')
        assert page.evaluate('location.hash') == '#configuration/opening-hours'  # the address says the section's name
    finally:
        context.close()
