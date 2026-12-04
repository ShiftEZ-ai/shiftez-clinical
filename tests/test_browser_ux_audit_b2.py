"""UX audit B2 (web): the step a button takes is its name, locking is one click with Undo, lists never keep a typed
search, one way to record leave, the auto-schedule review counts its cards, plain words. Desktop at 1440 and 1024, light
and dark; the employee views on a phone."""
import re
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import ABSENCE_REPORT_LABEL, FINDING_MESSAGES

from .test_browser import browser, live_server, navigate, open_rota, open_config, sign_in, holding, reconnect, wait_held, wait_until  # noqa: F401
from .test_browser import choose_radio, close_popover, restart_app, route_fetch, view_settings
from .clock_support import freeze_clock
from .governance_support import identity
from .test_published_operational import issue, replace_reported_duty, report_duty
from .test_browser_rule_catalogue import flag
from .test_leave_types import absence, request_leave, selected

from .test_browser import DRAFT_CHIP, draft_chip  # noqa: F401
pytestmark = pytest.mark.browser
DESKTOP = [({'width': 1440, 'height': 1000}, 'light'), ({'width': 1024, 'height': 900}, 'dark')]
PHONE = {'width': 390, 'height': 844}


def themed(browser, origin, role, viewport, theme):
    context, page = sign_in(browser, origin, role, viewport=viewport)
    page.emulate_media(color_scheme=theme)
    return context, page


def two_sessions(h, name='Lock rota'):
    w = h.workspace(name)
    for day in (4, 5):
        w = h.shift(w, start=f'2026-10-{day:02}T08:00:00+03:00', end=f'2026-10-{day:02}T12:00:00+03:00')['workspace']
    return h.lifecycle(w, 'validate')['workspace']


def locked(h, w):
    return [s['locked'] for s in sorted(h.detail(w)['shifts'], key=lambda s: s['start'])]


@pytest.mark.parametrize('viewport,theme', DESKTOP, ids=['1440-light', '1024-dark'])
def test_locking_is_one_click_with_undo_and_shows_where_it_is(browser, live_server, h, viewport, theme):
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
        # A refresh already in flight when More opens replaces its bar. The same selected session stays actionable.
        draft = re.compile(rf"/api/workspaces/{w['id']}(\?.*)?$")
        more = bar.get_by_role('button', name=re.compile('More'))
        # The focus has moved from the tick to More, as a keyboard user's does: a pulse waits while a field has focus
        # (app.ts readerBusy), so the refresh starts only now.
        more.focus()
        expect(more).to_be_focused()
        # Pause the fallback poll so it cannot supply the pulse that the online event owes.
        page.clock.pause_at(page.evaluate("new Date(Date.now()+1000).toISOString()"))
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
        assert locked(h, w) == [True, False]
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


@pytest.mark.parametrize('viewport,theme', DESKTOP, ids=['1440-light', '1024-dark'])
def test_draft_button_says_submit_for_review_and_the_logo_goes_home(browser, live_server, h, viewport, theme):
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
        table.get_by_role('searchbox').first.fill('Alex')
        expect(strip).to_contain_text(re.compile(r'Filtered: 1 of \d+ people shown'))
        strip.get_by_role('button', name='Show all').click()
        expect(strip).to_be_hidden()
        expect(table.get_by_role('searchbox').first).to_have_value('')
        table.get_by_role('searchbox').first.fill('Alex')
        page.reload()
        navigate(page, 'people')
        expect(page.locator('#main .dt').first.get_by_role('searchbox').first).to_have_value('')
    finally:
        context.close()


@pytest.mark.parametrize('viewport,theme', DESKTOP, ids=['1440-light', '1024-dark'])
def test_coordinator_records_leave_in_one_place_with_a_type_and_dates_that_follow(browser, live_server, h, viewport, theme):
    context, page = themed(browser, live_server, 'coordinator', viewport, theme)
    try:
        navigate(page, 'requests')
        page.get_by_role('button', name='New request', exact=True).click()
        dialog = page.get_by_role('dialog', name='New request')
        expect(dialog.get_by_role('radio', name=re.compile('^Leave An approver'))).to_have_count(0)  # one way in
        dialog.get_by_role('radio', name=re.compile('^Leave or absence')).check()
        dialog.get_by_label('Alex Morgan', exact=True).check()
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
    made = h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': 'leave', 'start': '2026-10-20T00:00:00+03:00',
                                                 'end': '2026-10-21T00:00:00+03:00', 'private_reason': 'Own leave'})['record']
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        navigate(page, f"requests?open={made['id']}")
        panel = page.locator('.request-panel')
        expect(panel).to_contain_text("Another approver decides: you can't approve your own request")
        expect(panel.get_by_role('button', name='Approve', exact=True)).to_have_count(0)
    finally:
        context.close()


APPROVED = 'Leave approved · cover being arranged'
RECORDED = 'Leave recorded · cover being arranged'
UNAVAILABLE = 'Unavailable for this duty'
DUTY_DATABASES = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def expect_published_duty(page, viewport, shift, viewer, notice, *, grid=False):
    view = page.locator('#schedule-view')
    agenda = viewport == PHONE and not grid
    if agenda:
        duty = view.locator(f'.ag-item.mine[data-session="{shift}"][data-person~="{viewer}"]')
        if not notice:
            duty = duty.filter(has_not=page.locator('.ag-leave'))
    else:
        state = '.absent' if notice else ':not(.absent)'
        duty = view.locator(f'.pchip{state}[data-shift="{shift}"][data-person="{viewer}"]').first
        if notice:
            expect(duty).to_have_accessible_name(re.compile(re.escape(notice)))
        else:
            expect(duty).not_to_have_accessible_name(re.compile(r'absent|leave|unavailab|away at this time', re.I))
    if notice:
        mark = duty.locator('.ag-leave') if agenda else duty.get_by_text(notice, exact=True)
        expect(mark).to_have_text(notice, timeout=15000)
        expect(mark).to_be_visible()
        if notice != APPROVED:
            expect(duty).not_to_contain_text('Leave approved')
        if notice == UNAVAILABLE:
            expect(duty).not_to_contain_text('cover being arranged')
    else:
        duty = duty.filter(has_not_text=re.compile('Leave (approved|recorded)|Unavailable for this duty'))
    expect(duty).to_be_visible(timeout=15000)


@pytest.mark.parametrize('viewport,theme', [(PHONE, 'light'), (PHONE, 'dark'), DESKTOP[0]], ids=['light', 'dark', 'desktop'])
def test_staff_see_approved_leave_on_their_published_duty(browser, live_server, h, viewport, theme):
    def interval(day, start, end):
        return {'start': f'2026-10-{day:02}T{start}:00+03:00', 'end': f'2026-10-{day:02}T{end}:00+03:00'}

    w = h.workspace('Published with leave')
    viewer, relief = h.seed['people'][0], h.seed['people'][2]
    shifts = {}
    for day in (5, 6, 7, 8):
        session = interval(day, '09:00', '12:00')
        own = {'person_id': viewer, **session}
        if day == 7:
            own['segments'] = [interval(day, '09:00', '10:00'), interval(day, '10:30', '12:00')]
        duty = h.shift(w, **session, people=[own, {'person_id': relief, **session}])
        shifts[day] = duty['shift_id']
        w = duty['workspace']
    h.publish(w)
    absence(h, **interval(5, '11:00', '11:30'))
    permitted = h.configure('leave_types', {'name': 'Assignable study', 'short_code': 'ASSTDY', 'counts_as_unavailable': False})['record']
    absence(h, permitted, **interval(6, '09:00', '12:00'))
    absence(h, **interval(6, '08:00', '09:00'))
    absence(h, **interval(6, '12:00', '14:00'))
    # The off-cover gap is still part of the viewer's reservation for unavailability.
    request = request_leave(h, **interval(7, '10:00', '10:30'))['record']
    approved = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve leave'}, request['id'], request['revision'])['record']
    absence(h, kind='actual_absence', **interval(8, '09:00', '12:00'))
    context, page = themed(browser, live_server, 'staff', viewport, theme)

    def expect_duty(day, notice):
        expect_published_duty(page, viewport, shifts[day], viewer, notice)

    try:
        # Keep the staff tab open through the changes, with no wall time expiring its reads.
        page.clock.set_fixed_time(page.evaluate('new Date().toISOString()'))
        navigate(page, 'schedule/week/2026-10-05')
        expect_duty(5, RECORDED)
        expect_duty(6, None)
        expect_duty(8, UNAVAILABLE)
        expect_duty(7, APPROVED)
        h.command('approver', 'request.undo', {'reason': 'Withdraw the approval'}, approved['id'], approved['revision'])
        reconnect(page)
        expect_duty(7, None)
        expect_duty(5, RECORDED)
        absence(h, **interval(6, '11:00', '11:30'))
        reconnect(page)
        expect_duty(6, RECORDED)
        expect_duty(7, None)
        meeting = h.command('staff', 'request.create', {'kind': 'meeting', 'person_id': viewer,
            'private_reason': 'Scheduled meeting', **interval(7, '11:00', '11:30')})['record']
        h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve meeting'},
                  meeting['id'], meeting['revision'])
        protected = next(a for a in h.get('staff', '/api/availability')['availability'] if a['request_id'] == meeting['id'])
        reconnect(page)
        expect_duty(7, UNAVAILABLE)
        edited = h.command('coordinator', 'availability.update', {'kind': 'recorded_leave', 'reason': 'Correct entry'},
                           protected['id'], protected['revision'])['record']
        assert (edited['id'], edited['request_id']) == (protected['id'], meeting['id'])
        reconnect(page)
        expect_duty(6, RECORDED)
        expect_duty(7, RECORDED)
    finally:
        context.close()


@DUTY_DATABASES
@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
def test_historical_attendance_uses_the_shorter_reservation(browser, h, viewport, monkeypatch, request):
    from apps.api.services import schedule_view
    from packages.domain.time import aware

    viewer, _, colleague = h.seed['people']

    def at(time):
        return f'2026-10-05T{time}:00+03:00'

    created = h.shift(h.workspace(), at('08:00'), at('14:00'), people=[viewer, colleague])
    h.publish(created['workspace'])
    shift = created['shift_id']
    reservation = {'start': at('09:00'), 'end': at('12:00')}
    original_reader = schedule_view.viewer_published_shifts

    def historical_reader(*args, **kwargs):
        return [{**row, 'participants': [
            {**person, **reservation, 'segments': [reservation]} if person['person_id'] == viewer else person
            for person in row['participants']]} if row['id'] == shift else row
            for row in original_reader(*args, **kwargs)]

    # Start the browser server only after it can inherit the historical read projection.
    monkeypatch.setattr(schedule_view, 'viewer_published_shifts', historical_reader)
    live_server = request.getfixturevalue('live_server')
    before = absence(h, start=at('08:30'), end=at('09:00'))
    after = absence(h, start=at('12:00'), end=at('12:30'))
    path = '/api/schedule/sessions?start=2026-10-05&end=2026-10-06'

    def own_duty():
        duty, = h.get('staff', path)['shifts']
        person, = [p for p in duty['participants'] if p['person_id'] == viewer]
        assert duty['id'] == shift
        assert (aware(duty['start']), aware(duty['end'])) == (aware(at('08:00')), aware(at('14:00')))
        assert (aware(person['start']), aware(person['end'])) == (aware(before['end']), aware(after['start']))
        return duty, person['id']

    clear, assignment = own_duty()
    assert not clear.get('own_leave') and not clear.get('double_booking_conflicts')
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    try:
        navigate(page, 'schedule/week/2026-10-05?edit=none')
        expect_published_duty(page, viewport, shift, viewer, None)
        overlapping = absence(h, start=at('11:30'), end=at('12:00'))
        current, same_assignment = own_duty()
        assert same_assignment == assignment and current['own_leave'] == 'recorded'
        assert [(f['person_id'], f['availability_id']) for f in current['double_booking_conflicts']
                if f['code'] == 'UNAVAILABLE'] == [(viewer, overlapping['id'])]
        reconnect(page)
        expect_published_duty(page, viewport, shift, viewer, RECORDED)
    finally:
        context.close()


@DUTY_DATABASES
@pytest.mark.parametrize('role', ['staff', 'linked_coordinator'])
@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
def test_fresh_published_duties_decide_attendance_with_a_warm_check(browser, live_server, h, role, viewport):
    _, pub, (cleared, changed, surviving, reported) = issue(h, days=(5, 6, 7, 8))
    viewer = h.seed['people'][0]
    if role == 'linked_coordinator':
        identity(h, role, ['coordinator'], person=viewer)
    decisions = []
    for day in (5, 6, 7):
        request = request_leave(h, start=f'2026-10-{day:02}T09:00:00+03:00', end=f'2026-10-{day:02}T10:00:00+03:00')['record']
        decisions.append(h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve leave'},
                                   request['id'], request['revision'])['record'])
    record = next(a for a in h.get('staff', '/api/availability')['availability'] if a['request_id'] == decisions[1]['id'])
    snapshot = h.get('staff', f'/api/publications/{pub}')['snapshot']
    assignment = next(s for s in snapshot['shifts'] if s['id'] == reported)['participants'][0]
    context, page = sign_in(browser, live_server, role, viewport=viewport)
    try:
        # Keep the pulse fixed in this tab. The duty windows and both checks use real server replies.
        pulse = h.get(role, '/api/pulse')
        page.add_init_script('window.EventSource = undefined')
        page.route('**/api/pulse', lambda route: route.fulfill(json=pulse))
        restart_app(page)
        page.clock.set_fixed_time(page.evaluate('new Date().toISOString()'))
        detail = '/api/publications/' + pub
        pinned = f'schedule/week/2026-10-05?edit=none&source={pub}'
        with page.expect_response(lambda r: r.url.endswith(detail) and r.ok) as original:
            navigate(page, pinned)
        expect_published_duty(page, viewport, cleared, viewer, APPROVED)
        expect_published_duty(page, viewport, surviving, viewer, APPROVED)
        availability_reads = []
        coverage = f'/api/publications/{pub}/coverage'
        page.on('request', lambda r: availability_reads.append(r.url) if r.url.endswith('/api/availability') else None)
        with page.expect_response(lambda r: r.url.endswith(coverage) and r.ok) as warm:
            navigate(page, 'schedule/month/2026-10-05?edit=none')
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        old_absences = {f['shift_id'] for f in warm.value.json()['evaluation']['findings']
                        if f['code'] == 'UNAVAILABLE' and f.get('person_id') == viewer}
        assert old_absences == ({cleared, changed, surviving} if role == 'linked_coordinator' else set())
        for shift in (cleared, changed, surviving):
            expect_published_duty(page, viewport, shift, viewer, APPROVED)
        expect_published_duty(page, viewport, reported, viewer, None)
        if viewport == PHONE:
            layout = page.get_by_role('radiogroup', name='Calendar layout')
            layout.get_by_role('radio', name='Grid', exact=True).click()
            expect_published_duty(page, viewport, cleared, viewer, APPROVED, grid=True)
            expect_published_duty(page, viewport, reported, viewer, None, grid=True)
            layout.get_by_role('radio', name='Agenda', exact=True).click()

        h.command('approver', 'request.undo', {'reason': 'Withdraw approval'}, decisions[0]['id'], decisions[0]['revision'])
        edited = h.command('coordinator', 'availability.update', {'kind': 'external_commitment', 'reason': 'Correct record kind'},
                           record['id'], record['revision'])['record']
        assert edited['id'] == record['id'] and edited['kind'] == 'external_commitment' and edited['counts_as_unavailable']
        report = h.command('staff', 'request.create', {'kind': 'absence_report', 'publication_id': pub,
            'assignment_id': assignment['id'], 'reason': 'Unable to attend'})['record']
        anchor = date(2026, 10, 5)
        start = anchor - timedelta(days=(anchor.weekday() - h.get(role, '/api/me')['organisation']['week_start']) % 7)
        path = f'/api/schedule/sessions?start={start}&end={start + timedelta(days=7)}'
        expected = ((cleared, None), (changed, UNAVAILABLE), (surviving, APPROVED), (reported, UNAVAILABLE))
        with holding(page) as held:
            held.hold('**' + coverage)
            with page.expect_response(lambda r: r.url.endswith(path) and r.ok) as fresh:
                navigate(page, 'schedule/week/2026-10-05?edit=none')
            window = fresh.value.json()
            assert window['availability_revision'] > warm.value.json()['availability_revision']
            wait_held(page, held['**' + coverage])
            expect(page.locator('#schedule-view[data-live-checked]')).to_have_count(0)
            for shift, notice in expected:
                expect_published_duty(page, viewport, shift, viewer, notice)
            with page.expect_response(lambda r: r.url.endswith(coverage) and r.ok) as rechecked:
                held.release('**' + coverage)
        assert rechecked.value.json()['availability_revision'] == window['availability_revision']
        duties = {s['id']: s for s in window['shifts']}
        assert not duties[cleared].get('double_booking_conflicts') and not duties[cleared]['absence_reports']
        assert any(c['availability_id'] == record['id'] for c in duties[changed]['double_booking_conflicts'])
        assert duties[surviving]['own_leave'] == 'approved' and not duties[changed].get('own_leave')
        assert [r['request_id'] for r in duties[reported]['absence_reports']] == [report['id']]
        assert not duties[reported].get('double_booking_conflicts')
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        for shift, notice in expected:
            expect_published_duty(page, viewport, shift, viewer, notice)
        # Reopen the same edition while its revalidation is held. The old approval cannot flash on screen.
        with holding(page) as held:
            held.hold('**' + detail)
            previous = page.locator('#schedule-view').element_handle()
            page.evaluate("route => {location.hash = route}", pinned)
            wait_held(page, held['**' + detail])
            stale = page.locator(f'#schedule-view [data-session="{cleared}"], #schedule-view [data-shift="{cleared}"]')
            expect(stale.get_by_text(APPROVED, exact=True)).to_have_count(0)
            with page.expect_response(lambda r: r.url.endswith(detail) and r.ok) as updated:
                held.release('**' + detail)
        page.wait_for_function('node => !node.isConnected', arg=previous)
        expect(page.get_by_text(re.compile(r'· version .* is published and read-only'))).to_be_visible()
        assert updated.value.json()['publication']['id'] == original.value.json()['publication']['id'] == pub
        for key in ('input_revision', 'availability_revision'):
            assert updated.value.json()[key] == window[key] == rechecked.value.json()[key]
        assert updated.value.json()['availability_revision'] > original.value.json()['availability_revision']
        expect_published_duty(page, viewport, cleared, viewer, None)
        expect_published_duty(page, viewport, surviving, viewer, APPROVED)
        navigate(page, 'schedule/week/2026-10-05?edit=none')
        if viewport == PHONE:
            layout.get_by_role('radio', name='Grid', exact=True).click()
            for shift, notice in expected:
                expect_published_duty(page, viewport, shift, viewer, notice, grid=True)
        # Return to the Month opened before Undo through the actual range control, with the pulse still held.
        panel = view_settings(page.locator('.planner-toolbar'))
        choose_radio(panel, 'Range', 'Month')
        close_popover(page)
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', 'Month view')
        for shift, notice in expected:
            expect_published_duty(page, viewport, shift, viewer, notice, grid=viewport == PHONE)
        if viewport != PHONE:
            navigate(page, 'schedule/list/2026-10-05?edit=none&range=week')
            for shift in (cleared, changed, surviving, reported):
                row = page.locator(f'#schedule-view tr[data-session="{shift}"]')
                expect(row).to_be_visible()
                if shift == cleared:
                    expect(row).not_to_contain_text('Absent · needs cover')
                    expect(row).not_to_contain_text('(absent)')
                else:
                    expect(row).to_contain_text('Absent · needs cover')
            navigate(page, 'schedule/day/2026-10-06?edit=none')
            bar = page.locator('#schedule-view button.sd-bar')
            expect(bar.get_by_text(UNAVAILABLE, exact=True)).to_be_visible()
            expect(bar).not_to_contain_text('Leave approved')
        assert not availability_reads
    finally:
        context.close()


@DUTY_DATABASES
@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
def test_input_only_rotation_change_refreshes_findings_and_cover(browser, live_server, h, viewport):
    from .test_rotation_leave_policy import resident
    from .test_rotation_attachments import remove_rotation

    h.policy({'kind': 'minimum_cover', 'minimum': 1})
    _, pub, (cleared, surviving) = issue(h, days=(5, 6))
    viewer = h.seed['people'][0]
    identity(h, 'linked_coordinator', ['coordinator'], person=viewer)
    _, value, _ = resident(h, create=False)
    rotations = [h.configure('rotations', {**value, 'department_available': False,
        'starts_on': f'2026-10-{day:02}', 'ends_on': f'2026-10-{day+1:02}'})['record'] for day in (5, 6)]
    context, page = sign_in(browser, live_server, 'linked_coordinator', viewport=viewport)
    check = f'/api/publications/{pub}/coverage'
    issue_words = re.compile(re.escape(FINDING_MESSAGES['EXTERNAL_ROTATION']))

    def grid():
        if viewport == PHONE:
            page.get_by_role('radiogroup', name='Calendar layout').get_by_role('radio', name='Grid', exact=True).click()

    def check_reply(body, affected):
        evaluation = body['evaluation']
        assert {f['shift_id'] for f in evaluation['findings'] if f['code'] == 'EXTERNAL_ROTATION'} == affected
        for sid in (cleared, surviving):
            rows = [r for r in evaluation['coverage'] if r['shift_id'] == sid]
            assert rows and max(r['places_open'] for r in rows) == int(sid in affected)

    def check_grid(sid, affected):
        view = page.locator('#schedule-view')
        pill = view.locator(f'.pchip[data-shift="{sid}"][data-person="{viewer}"]').first
        expect(pill).to_be_visible()
        marker = pill.locator('.iss-mark')
        place = view.locator(f'.pchip.gap[data-open="fill"][data-shift="{sid}"]').first
        if affected:
            expect(pill).to_have_class(re.compile(r'\babsent\b'))
            expect(pill).to_have_accessible_name(issue_words)
            expect(marker).to_be_visible()
            expect(place).to_be_visible()
            expect(place).to_have_accessible_name(re.compile('1 place open'))
            marker.click()
            expect(page.locator('.iss-pop').get_by_text(FINDING_MESSAGES['EXTERNAL_ROTATION'], exact=True)).to_be_visible()
        else:
            expect(pill).not_to_have_class(re.compile(r'\babsent\b'))
            expect(pill).not_to_have_accessible_name(issue_words)
            expect(marker).to_have_count(0)
            expect(place).to_have_count(0)

    try:
        pulse = h.get('linked_coordinator', '/api/pulse')
        page.add_init_script('window.EventSource = undefined')
        page.route('**/api/pulse', lambda route: route.fulfill(json=pulse))
        restart_app(page)
        with page.expect_response(lambda r: r.url.endswith(check) and r.ok) as warm:
            navigate(page, 'schedule/month/2026-10-05?edit=none')
        before = warm.value.json()
        check_reply(before, {cleared, surviving})
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        grid()
        assert remove_rotation(h, rotations[0])['removed'] == 1
        with holding(page) as held:
            held.hold('**' + check)
            with page.expect_response(lambda r: '/api/schedule/sessions?' in r.url and r.ok) as latest:
                navigate(page, 'schedule/week/2026-10-05?edit=none')
            window = latest.value.json()
            assert window['input_revision'] > before['input_revision']
            assert window['availability_revision'] == before['availability_revision']
            wait_held(page, held['**' + check])
            expect(page.locator('#schedule-view[data-live-checked]')).to_have_count(0)
            # Deliver the real Month body against the new Week. Only its input stamp is wrong.
            delayed = held['**' + check].pop(0)
            with page.expect_response(lambda r: r.url.endswith(check) and r.ok) as late:
                delayed.fulfill(json=before)
            late.value.finished()
            # Same dates and publication: a new draw must ask again, even with availability unchanged.
            navigate(page, 'schedule/week/2026-10-05?edit=none&range=week')
            wait_held(page, held['**' + check])
            expect(page.locator('#schedule-view[data-live-checked]')).to_have_count(0)
            with page.expect_response(lambda r: r.url.endswith(check) and r.ok) as rechecked:
                held.release('**' + check)
        result = rechecked.value.json()
        for key in ('input_revision', 'availability_revision'):
            assert result[key] == window[key]
        check_reply(result, {surviving})
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        grid()
        check_grid(cleared, False)
        check_grid(surviving, True)
    finally:
        context.close()


def amend_other_duty(h, pub, duty):
    from .test_published_changes import change
    edit = change(h, pub, duty)
    submitted = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review later duty'},
                          target=pub, revision=edit['workspace']['revision'])
    approved = h.lifecycle(submitted['workspace'], 'approve', 'approver')['workspace']
    return h.lifecycle(approved, 'publish')['publication_id']


@DUTY_DATABASES
@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
def test_replacement_duty_stays_available_after_a_report_on_the_original(browser, live_server, h, viewport):
    _, pub, (_, first, later) = issue(h, (5, 6, 7))
    issued = {s['id']: s for s in h.get('staff', '/api/publications/'+pub)['snapshot']['shifts']}
    viewer = h.seed['people'][0]
    original_assignment = issued[first]['participants'][0]['id']
    original = report_duty(h, pub, original_assignment)['record']
    calendar = '/api/calendar?start=2026-10-05&end=2026-10-08&person_id=' + viewer
    assert [e['report_status'] for e in h.get('staff', calendar)['events'] if e['id'] == original_assignment] == ['submitted']
    identity(h, 'other_reader', ['coordinator', 'staff'], person=h.seed['people'][1])
    for role in ('coordinator', 'other_reader'):
        assert all('report_status' not in e for e in h.get(role, calendar)['events'])
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    hero = page.locator('.home-hero')
    coming = page.get_by_role('region', name='Coming up').locator('.home-duty-list li').first
    schedule = 'schedule/week/2026-10-06?edit=none'
    panel = page.locator('.dock-panel')

    def open_duty(shift):
        selector = f'.ag-item[data-session="{shift}"]' if viewport == PHONE else f'.pchip[data-shift="{shift}"][data-person="{viewer}"]'
        page.locator('#schedule-view ' + selector).first.click()

    try:
        navigate(page, schedule)
        expect_published_duty(page, viewport, first, viewer, UNAVAILABLE)
        amended = amend_other_duty(h, pub, issued[later])
        clone = next(s for s in h.get('staff', '/api/publications/'+amended)['snapshot']['shifts']
                     if s['start'] == issued[first]['start'])
        restart_app(page)
        navigate(page, 'home')
        expect(coming.get_by_text('Reported', exact=True)).to_be_visible()
        navigate(page, schedule)
        expect_published_duty(page, viewport, clone['id'], viewer, UNAVAILABLE)
        open_duty(clone['id'])
        expect(panel.get_by_text('Reported', exact=True)).to_be_visible()
        expect(panel.get_by_role('button', name=ABSENCE_REPORT_LABEL)).to_have_count(0)

        successor, second = replace_reported_duty(h, amended, clone)
        replacement = h.get('staff', '/api/publications/'+successor)['snapshot']
        clinic, = [s['name'] for s in replacement['services'].values()]
        restart_app(page)
        navigate(page, 'home')
        expect(coming).to_contain_text(clinic)
        coming.get_by_role('button', name=re.compile('^Actions for ')).click()
        expect(page.get_by_role('menuitem', name=ABSENCE_REPORT_LABEL)).to_be_visible()
        page.keyboard.press('Escape')
        # B becomes the next duty once the earlier, unaltered duty has ended.
        page.clock.set_fixed_time('2026-10-05T16:00:00+03:00')
        navigate(page, schedule)
        navigate(page, 'home')
        expect(hero.get_by_role('button', name=ABSENCE_REPORT_LABEL)).to_be_visible()
        expect(hero).to_contain_text(clinic)
        expect(hero).not_to_contain_text('Reported')
        navigate(page, schedule)
        expect_published_duty(page, viewport, second, viewer, None)
        open_duty(second)
        panel.get_by_role('button', name=ABSENCE_REPORT_LABEL).click()
        dialog = page.get_by_role('dialog', name=ABSENCE_REPORT_LABEL + '?')
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and
                                  r.request.post_data_json.get('kind') == 'request.create') as sent:
            dialog.get_by_role('button', name='Tell the coordinator').click()
        assert sent.value.ok
        expect(dialog).to_have_count(0)
        issued_again, = h.get('staff', '/api/publications/'+successor)['snapshot']['shifts']
        assignment = issued_again['participants'][0]['id']
        assert sent.value.request.post_data_json['payload']['assignment_id'] == assignment
        history = {r['id']: r['assignment_id'] for r in h.get('staff', '/api/home')['my_requests'] if r.get('kind') == 'absence_report'}
        own, = issued_again['absence_reports']
        assert own['request_id'] != original['id'] and history == {original['id']: original_assignment, own['request_id']: assignment}
    finally:
        context.close()


@DUTY_DATABASES
@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
def test_back_to_warm_home_uses_the_report_state_already_seen_on_week(browser, live_server, h, viewport):
    _, pub, shifts = issue(h, (5, 6, 7))
    viewer = h.seed['people'][0]
    duties = {d['id']: d for d in h.get('staff', '/api/publications/' + pub)['snapshot']['shifts']}
    assignments = [duties[shift]['participants'][0]['id'] for shift in shifts]
    withdrawn, rejected, surviving = [report_duty(h, pub, aid)['record'] for aid in assignments]
    pulse = h.get('staff', '/api/pulse')
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    hero = page.locator('.home-hero')
    coming = page.get_by_role('region', name='Coming up')
    rows = coming.locator('.home-duty-list li')
    report_badge = 'Reported · waiting for approval'
    calendar = re.compile(r'/api/calendar\?[^#]*&person_id=' + viewer + r'$')

    initial_calendars = []

    def capture_initial_calendar(route):
        response = route_fetch(route)
        if response.ok:
            initial_calendars.append(response.json())
        route.fulfill(response=response)

    def report_statuses(body):
        events = {e['id']: e for e in body['events'] if e['kind'] == 'duty'}
        return [events[aid].get('report_status') for aid in assignments]

    try:
        page.add_init_script('window.EventSource = undefined')
        page.route('**/api/pulse', lambda route: route.fulfill(json=pulse))
        page.clock.set_fixed_time(page.evaluate('new Date().toISOString()'))
        page.route(calendar, capture_initial_calendar)
        restart_app(page)
        wait_held(page, initial_calendars)
        page.unroute(calendar, capture_initial_calendar)
        initial = initial_calendars[0]
        assert report_statuses(initial) == ['submitted'] * 3
        expect(hero.get_by_text(report_badge, exact=True)).to_be_visible()
        expect(coming.get_by_text('Reported', exact=True)).to_have_count(2)
        home_url = page.url
        h.command('staff', 'request.decide', {'decision': 'withdraw', 'reason': 'Able to attend'},
                  withdrawn['id'], withdrawn['revision'])
        h.command('approver', 'request.decide', {'decision': 'reject', 'reason': 'Report declined'},
                  rejected['id'], rejected['revision'])

        anchor = date(2026, 10, 5)
        start = anchor - timedelta(days=(anchor.weekday() - h.get('staff', '/api/me')['organisation']['week_start']) % 7)
        week = f'/api/schedule/sessions?start={start}&end={start + timedelta(days=7)}'
        with page.expect_response(lambda reply: reply.url.endswith(week) and reply.ok) as fresh:
            navigate(page, 'schedule/week/2026-10-05?edit=none')
        current = fresh.value.json()
        assert current['availability_revision'] > initial['availability_revision']
        visible = {d['id']: d for d in current['shifts']}
        assert [visible[shift]['absence_reports'] for shift in shifts[:2]] == [[], []]
        assert [r['request_id'] for r in visible[shifts[2]]['absence_reports']] == [surviving['id']]
        for shift in shifts[:2]:
            expect_published_duty(page, viewport, shift, viewer, None)
        expect_published_duty(page, viewport, shifts[2], viewer, UNAVAILABLE)
        selector = (f'.ag-item[data-session="{shifts[0]}"]' if viewport == PHONE else
                    f'.pchip[data-shift="{shifts[0]}"][data-person="{viewer}"]')
        page.locator('#schedule-view ' + selector).first.click()
        expect(page.locator('.dock-panel').get_by_role('button', name=ABSENCE_REPORT_LABEL)).to_be_visible()
        # Back opens Home again from the same tab's cache. Hold the actual fresh body before it reaches the page.
        held = []
        page.route(calendar, lambda route: held.append((route, route_fetch(route))))
        page.evaluate('history.back()')
        expect(page).to_have_url(home_url)
        wait_held(page, held)
        expect(coming).to_be_visible()
        expect(hero.get_by_text(report_badge, exact=True)).to_have_count(0)
        expect(hero.get_by_role('button', name=ABSENCE_REPORT_LABEL)).to_have_count(0)
        expect(coming.get_by_text('Reported', exact=True)).to_have_count(0)
        route, response = held.pop()
        assert report_statuses(response.json()) == [None, None, 'submitted']
        for key in ('input_revision', 'availability_revision'):
            assert response.json()[key] == current[key]
        route.fulfill(response=response)
        page.unroute(calendar)

        expect(hero.get_by_role('button', name=ABSENCE_REPORT_LABEL)).to_be_visible()
        expect(hero.get_by_text(report_badge, exact=True)).to_have_count(0)
        expect(rows).to_have_count(2)
        expect(rows.nth(0).get_by_text('Reported', exact=True)).to_have_count(0)
        expect(rows.nth(1).get_by_text('Reported', exact=True)).to_be_visible()
        rows.nth(0).get_by_role('button', name=re.compile('^Actions for ')).click()
        expect(page.get_by_role('menuitem', name=ABSENCE_REPORT_LABEL)).to_be_visible()
    finally:
        context.close()


@DUTY_DATABASES
@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
@pytest.mark.parametrize('replacement', ['unchanged-amendment', 'different-replacement'])
def test_open_coordinator_home_replace_resolves_the_original_report(browser, live_server, h, viewport, replacement):
    viewer, colleague, cover = h.seed['people']
    w = h.shift(h.workspace(), '2026-10-06T08:00:00+03:00', '2026-10-06T12:00:00+03:00')
    other = h.shift(w['workspace'], '2026-10-07T08:00:00+03:00', '2026-10-07T12:00:00+03:00', people=[colleague])
    pub = h.publish(other['workspace'])['publication_id']
    original = h.get('coordinator', '/api/publications/' + pub)['snapshot']
    issued, later = sorted(original['shifts'], key=lambda duty: duty['start'])
    assignment, = issued['participants']
    report = report_duty(h, pub, assignment['id'])['record']
    approved = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Arrange cover'},
                         report['id'], report['revision'])['record']
    path = f"/api/requests/{report['id']}/replacement"
    identity(h, 'home_coordinator', ['coordinator'])
    pulse = h.get('home_coordinator', '/api/pulse')
    stale_home = h.get('home_coordinator', '/api/home')
    sample, = next(item['sample'] for item in stale_home['attention'] if item['key'] == 'absence_reported')
    assert (sample['request_id'], sample['status'], sample['replace_action']) == (
        report['id'], 'approved', report['details']['replace_action'])
    context, page = sign_in(browser, live_server, 'home_coordinator', viewport=viewport)
    try:
        page.add_init_script('window.EventSource = undefined')
        page.route('**/api/pulse', lambda route: route.fulfill(json=pulse))
        page.route('**/api/home', lambda route: route.fulfill(json=stale_home))
        page.clock.set_fixed_time(page.evaluate('new Date().toISOString()'))
        restart_app(page)
        row = page.locator('#main .home-needs-list li[data-need=absence_reported]')
        replace = row.get_by_role('button', name='Replace', exact=True)
        expect(replace).to_be_visible()
        home_url = page.url

        if replacement == 'unchanged-amendment':
            # Publishing the unchanged duty requires the report to be pending.
            pending = h.command('approver', 'request.undo', {'reason': 'Reconsider the report'},
                                approved['id'], approved['revision'])['record']
            successor = amend_other_duty(h, pub, later)
            h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Arrange cover'},
                      pending['id'], pending['revision'])
        else:
            w = h.command('coordinator', 'workspace.create', {'name': 'Replacement rota', 'starts_on': '2026-10-06',
                'ends_on': '2026-10-11', 'replaces_publication_id': pub})['workspace']
            w = h.shift(w, issued['start'], issued['end'], people=[cover])['workspace']
            successor = h.publish(w)['publication_id']
        current = h.get('coordinator', '/api/publications/' + successor)['snapshot']
        duty, = [d for d in current['shifts'] if d['start'] == issued['start']]
        active, = duty['participants']
        assert duty['id'] != issued['id'] and active['id'] != assignment['id']
        history = h.get('coordinator', '/api/requests/all?id=' + report['id'])['item']
        assert history['details']['replace_action'] == report['details']['replace_action']

        with page.expect_response(lambda reply: reply.url.endswith(path) and reply.ok) as resolved:
            replace.click()
        action = resolved.value.json()['replace_action']
        panel = page.locator('.dock-panel')
        if replacement == 'unchanged-amendment':
            assert active['person_id'] == viewer
            assert (action['publication_id'], action['shift_id'], action['assignment_id']) == (successor, duty['id'], active['id'])
            name = current['people'][viewer]['display_name']
            expect(panel.get_by_role('heading', name='Replace ' + name, exact=True)).to_be_visible()
            if viewport == PHONE:
                panel.get_by_role('button', name='Close panel', exact=True).click()
                expect(panel).to_have_count(0)
            shift = duty['id']
            current_duty = page.locator('#schedule-view').locator(
                f'.pchip[data-shift="{shift}"][data-person="{viewer}"], '
                f'.ag-item[data-session="{shift}"][data-person~="{viewer}"]')
            expect(current_duty.first).to_be_visible()
        else:
            assert active['person_id'] == cover and action is None and duty['absence_reports'] == []
            expect(page.get_by_text('This duty no longer needs replacement cover.', exact=True)).to_be_visible()
            expect(page).to_have_url(home_url)
            expect(panel).to_have_count(0)
    finally:
        context.close()


@DUTY_DATABASES
@pytest.mark.parametrize('viewport', [PHONE, DESKTOP[0][0]], ids=['phone', 'desktop'])
def test_notification_replace_resolves_the_current_reported_duty(browser, live_server, h, viewport, monkeypatch):
    from apps.worker.main import dispatch_batch
    from sqlalchemy import select

    _, pub, (first, later) = issue(h, (6, 7))
    original = {s['id']: s for s in h.get('coordinator', '/api/publications/'+pub)['snapshot']['shifts']}
    report = report_duty(h, pub, original[first]['participants'][0]['id'])['record']
    amended = amend_other_duty(h, pub, original[later])
    clone, = h.get('staff', '/api/publications/'+amended)['snapshot']['shifts']
    approved = h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Arrange cover'},
                         report['id'], report['revision'])
    action = approved['replace_action']
    assert (action['publication_id'], action['shift_id'], action['assignment_id']) == (amended, clone['id'], clone['participants'][0]['id'])
    assert approved['record']['details']['replace_action'] == report['details']['replace_action']
    with monkeypatch.context() as clock:
        after_grace = m.now() + timedelta(minutes=1)
        freeze_clock(clock, after_grace)
        with transaction(h.app.state.engine, write=True) as db:
            dispatch_batch(db)
            event = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'request-decision:' + report['id']))
            assert event.state == 'available_in_app' and event.payload['replace_action'] == report['details']['replace_action']

    def inbox(role):
        return [n for n in h.get(role, '/api/notifications')['notifications'] if n['link'].get('request_id') == report['id']]

    note, = [n for n in inbox('coordinator') if n['replace_action']]
    destination = '/api/notifications/' + note['id'] + '/destination'
    assert note['replace_action'] == h.get('coordinator', destination)['notification']['replace_action'] == action
    staff_notes = inbox('staff')
    assert staff_notes and all(not n.get('replace_action') for n in staff_notes)
    h.get('staff', destination, status=404)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=viewport)
    try:
        pulse = h.get('coordinator', '/api/pulse')
        page.add_init_script('window.EventSource = undefined')
        page.route('**/api/pulse', lambda route: route.fulfill(json=pulse))
        restart_app(page)
        navigate(page, 'inbox')
        replace = page.get_by_role('button', name=re.compile('^Replace:'))
        expect(replace).to_be_visible()
        # The notice stays on screen while a different publication covers the hours with another person.
        w = h.command('coordinator', 'workspace.create', {'name': 'Replacement rota', 'starts_on': '2026-10-06',
            'ends_on': '2026-10-11', 'replaces_publication_id': amended})['workspace']
        w = h.shift(w, clone['start'], clone['end'], people=[h.seed['people'][2]])['workspace']
        h.publish(w)
        with page.expect_response(lambda r: r.url.endswith(destination) and r.ok) as fresh:
            replace.click()
        assert fresh.value.json()['notification']['replace_action'] is None
        expect(page.get_by_text('This duty no longer needs replacement cover.', exact=True)).to_be_visible()
        expect(page).to_have_url(re.compile('#inbox'))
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
        if not page.get_by_role('dialog', name='New rota', exact=True).count():
            page.get_by_role('dialog', name='Drafts', exact=True).get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        expect(dialog.get_by_label('First day', exact=True)).to_have_value('Sun 1 Nov 2026')
        expect(dialog.get_by_label('Last day', exact=True)).to_have_value('Mon 30 Nov 2026')
    finally:
        context.close()


@pytest.mark.parametrize('viewport,theme', DESKTOP, ids=['1440-light', '1024-dark'])
def test_opening_a_rule_changes_nothing_until_turned_on(browser, live_server, h, viewport, theme):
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
        # How it decides holds the score weights auto-schedule optimises; search tuning is under Advanced.
        expect(pane.get_by_role('tab', name='How it decides', exact=True)).to_have_attribute('aria-selected', 'true')
        expect(pane.get_by_label('Coverage weight', exact=True)).to_be_visible()
        expect(pane.get_by_label('People tried first for each place', exact=True)).to_be_hidden()
        expect(pane).not_to_contain_text('Tolerance')
        expect(pane.get_by_label('First priority', exact=True)).to_have_count(0)
        pane.get_by_role('tab', name='Advanced', exact=True).click()
        expect(pane.get_by_label('People tried first for each place', exact=True)).to_be_visible()
        expect(pane.get_by_label('Coverage weight', exact=True)).to_be_hidden()
        assert page.evaluate('location.hash') == '#configuration/auto_schedule'
        open_config(page, 'Opening hours')
        assert page.evaluate('location.hash') == '#configuration/opening-hours'  # the address says the section's name
    finally:
        context.close()
