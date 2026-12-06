"""Configured session defaults and complete-duty participant form journeys."""
import re
import pytest
from playwright.sync_api import expect
from .test_browser import browser, live_server, sign_in, open_session, save_dialog, expect_when

pytestmark = pytest.mark.browser


def open_planner(page):
    page.evaluate("location.hash='planner'")
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=20000)
    expect(page.locator('#main [role=alert]')).to_have_count(0)


def configured_type(h, start='08:30', end='12:00'):
    return h.configure('assignment_types', {'name': 'Configured form duty', 'starts_on': '2020-01-01',
        'definition': {'default_timing': {'start_time': start, 'end_time': end}}})['record']


@pytest.mark.parametrize('start,end,until', [
    ('08:30', '12:00', '2026-10-04T12:00'),
    ('20:00', '04:00', '2026-10-05T04:00'),
    ('16:00', '24:00', '2026-10-05T00:00'),
])
def test_new_session_uses_configured_clock_times_without_an_extra_reset(browser, live_server, h, start, end, until):
    typ = configured_type(h, start, end)
    h.workspace()
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_planner(page)
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()  # the toolbar's, or an empty week's card's (SX-14: one shows)
        form = page.locator('.dock-panel')
        form.get_by_label('Duty type', exact=True).select_option(typ['id'])
        expect_when(form, 'Session start', '2026-10-04T' + start)
        expect_when(form, 'Session end', until)
    finally:
        context.close()


def test_manual_session_times_survive_type_selection_and_explicit_reset_keeps_the_day(browser, live_server, h):
    typ = configured_type(h, '20:00', '04:00')
    h.workspace()
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_planner(page)
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()  # the toolbar's, or an empty week's card's (SX-14: one shows)
        form = page.locator('.dock-panel')
        form.get_by_label('Session start', exact=True).fill('2026-10-05T09:00')
        form.get_by_label('Session end', exact=True).fill('2026-10-05T12:30')
        form.get_by_label('Duty type', exact=True).select_option(typ['id'])
        expect_when(form, 'Session start', '2026-10-05T09:00')
        expect_when(form, 'Session end', '2026-10-05T12:30')
        form.get_by_role('button', name='Use default timing', exact=True).click()
        expect_when(form, 'Session start', '2026-10-05T20:00')
        expect_when(form, 'Session end', '2026-10-06T04:00')
    finally:
        context.close()


@pytest.mark.parametrize('copy', [False, True], ids=['edit', 'copy'])
def test_existing_and_copied_sessions_keep_their_custom_clock_times(browser, live_server, h, copy):
    typ = configured_type(h)
    h.shift(h.workspace(), start='2026-10-04T09:00:00+02:00', end='2026-10-04T12:30:00+02:00', typ=typ['id'])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_planner(page)
        if copy:
            page.locator('.wk-rowhead').first.click(button='right')
            page.get_by_role('menuitem', name='Add this session on another day').click()
        else:
            open_session(page)
            page.get_by_role('button', name='Edit session', exact=True).click()
        form = page.locator('.dock-panel')
        expect_when(form, 'Session start', '2026-10-04T09:00')
        expect_when(form, 'Session end', '2026-10-04T12:30')
    finally:
        context.close()


def test_participant_options_are_inline_and_saves_still_book_the_whole_duty(browser, live_server, h):
    w = h.workspace()
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_planner(page)
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()  # the toolbar's, or an empty week's card's (SX-14: one shows)
        form = page.locator('.dock-panel')
        form.get_by_label('Duty type', exact=True).select_option(h.seed['type'])
        form.get_by_label('Location', exact=True).select_option(h.seed['locations'][0])
        form.get_by_label('Continuity clinic', exact=True).check()
        form.get_by_role('button', name='Add participant', exact=True).click()
        form.get_by_label('Participant', exact=True).select_option(h.seed['people'][0])
        expect(form.get_by_label('Named supervisor', exact=True)).to_be_hidden()
        form.get_by_label('Participation role', exact=True).select_option('trainee')
        expect(form.get_by_label('Named supervisor', exact=True)).to_be_visible()
        form.get_by_label('Participation role', exact=True).select_option('staff')
        form.get_by_role('checkbox', name=re.compile('^Keep assigned — ')).check()
        save_dialog(form, 'Save draft session')
        saved = h.detail(w)['shifts'][0]
        assert saved['participants'][0]['fixed']
        assert saved['participants'][0]['start'] == saved['start']
        assert saved['participants'][0]['end'] == saved['end']
        assert saved['participants'][0]['segments'] == []
    finally:
        context.close()


def test_add_session_missing_duty_type_or_clinic_focuses_and_shows_clear_error(browser, live_server, h):
    """Clicking Calculate draft impact or Save draft session with Duty type at 'Choose…' or no clinic ticked
    surfaces visible error feedback (inline + alert) and moves focus to the missing field; ticking any clinic
    clears the clinic error."""
    configured_type(h)  # 2+ duty types so Duty type starts on "Choose…"
    h.workspace()
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_planner(page)
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        duty_type = form.get_by_label('Duty type', exact=True)
        clinics = form.locator('fieldset[name="Clinics"]')

        # Missing Duty type: Calculate and Save both focus Duty type and show clear visible error feedback.
        form.get_by_role('button', name='Calculate draft impact', exact=True).click()
        expect(duty_type).to_have_attribute('aria-invalid', 'true')
        expect(duty_type).to_be_focused()
        expect(form.locator('.field-error:visible').first).to_have_text('Choose a duty type')
        expect(form.locator('[role=alert]').first).to_contain_text('Choose a duty type')

        form.get_by_role('button', name='Save draft session', exact=True).click()
        expect(duty_type).to_be_focused()
        expect(form.locator('[role=alert]').last).to_contain_text('Choose a duty type')

        # Choose a staffed duty type, leave Clinics unticked: Calculate and Save focus the first clinic checkbox
        # and show the error directly on the Clinics fieldset + alert.
        duty_type.select_option(h.seed['type'])
        form.get_by_role('button', name='Calculate draft impact', exact=True).click()
        first_clinic = clinics.locator('input[type=checkbox]').first
        expect(first_clinic).to_have_attribute('aria-invalid', 'true')
        expect(first_clinic).to_be_focused()
        expect(clinics.locator(':scope > .field-error')).to_have_text('Choose at least one clinic.')
        expect(form.locator('[role=alert]').first).to_contain_text('Choose at least one clinic.')

        form.get_by_role('button', name='Save draft session', exact=True).click()
        expect(first_clinic).to_be_focused()
        expect(form.locator('[role=alert]').last).to_contain_text('Choose at least one clinic.')

        # Ticking the second clinic clears the error on the fieldset and the alert.
        clinics.locator('input[type=checkbox]').nth(1).check()
        expect(clinics.locator('[aria-invalid=true]')).to_have_count(0)
        expect(clinics.locator('.field-error:visible')).to_have_count(0)
    finally:
        context.close()


def test_changing_session_start_date_keeps_duty_duration_intact(browser, live_server, h):
    """Moving Session start to another day shifts Session end by the same delta, preserving
    same-day, custom, and overnight duty durations without triggering end-before-start errors."""
    overnight = configured_type(h, '20:00', '04:00')
    h.workspace()
    context, page = sign_in(browser, live_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        open_planner(page)
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        start = form.get_by_label('Session start', exact=True)
        end = form.get_by_label('Session end', exact=True)

        # Default 4h session (08:00-12:00): moving start forward and back keeps the 4h duration.
        expect_when(form, 'Session start', '2026-10-04T08:00')
        expect_when(form, 'Session end', '2026-10-04T12:00')
        start.fill('2026-10-05')
        start.blur()
        expect_when(form, 'Session start', '2026-10-05T08:00')
        expect_when(form, 'Session end', '2026-10-05T12:00')
        assert end.evaluate('i => i.checkValidity()')
        start.fill('2026-10-04')
        start.blur()
        expect_when(form, 'Session start', '2026-10-04T08:00')
        expect_when(form, 'Session end', '2026-10-04T12:00')

        # Custom edited duration (12h) is preserved when moving Session start to a later day.
        end.fill('2026-10-04T20:00')
        start.fill('2026-10-06')
        start.blur()
        expect_when(form, 'Session start', '2026-10-06T08:00')
        expect_when(form, 'Session end', '2026-10-06T20:00')

        # Overnight duty (20:00-04:00, 8h): moving forward and backward preserves the overnight span.
        form.get_by_label('Duty type', exact=True).select_option(overnight['id'])
        form.get_by_role('button', name='Use default timing', exact=True).click()
        expect_when(form, 'Session start', '2026-10-06T20:00')
        expect_when(form, 'Session end', '2026-10-07T04:00')
        start.fill('2026-10-07')
        start.blur()
        expect_when(form, 'Session start', '2026-10-07T20:00')
        expect_when(form, 'Session end', '2026-10-08T04:00')
        start.fill('2026-10-05')
        start.blur()
        expect_when(form, 'Session start', '2026-10-05T20:00')
        expect_when(form, 'Session end', '2026-10-06T04:00')
        expect(form.get_by_text('Whole session for everyone · 5 Oct 2026, 20:00 – 6 Oct 2026, 04:00', exact=True)).to_be_visible()
        assert end.evaluate('i => i.checkValidity()')
        assert not errors
    finally:
        context.close()
