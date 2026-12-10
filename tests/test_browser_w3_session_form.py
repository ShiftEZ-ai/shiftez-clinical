"""Session form: inline participant switches, formatted whole-session time, read-only, phone and dark mode."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .test_people_picker import other_department_people
from .test_browser import browser, live_server, sign_in, navigate, save_dialog, open_session  # noqa: F401
from .test_browser import open_rota

pytestmark = pytest.mark.browser
OVERTIME = re.compile('^Overtime — ')
KEEP = re.compile('^Keep assigned — ')


def edit_session(page):
    navigate(page, 'planner')
    open_session(page)
    page.get_by_role('button', name='Edit session', exact=True).click()
    return page.locator('.dock-panel')


def watch(page):
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    return errors


def test_participant_switches_are_inline_and_persist(browser, live_server, h):
    w = h.shift(h.workspace(), start='2026-10-04T22:00:00+02:00', end='2026-10-05T02:00:00+02:00')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    errors = watch(page)
    try:
        form = edit_session(page)
        expect(form.get_by_text('Whole session for everyone · 4 Oct 2026, 22:00 – 5 Oct 2026, 02:00', exact=True)).to_be_visible()
        expect(page.get_by_text('More participant options')).to_have_count(0)
        assert not form.locator('details').count()
        name = form.get_by_label('Participant', exact=True).evaluate('s => s.selectedOptions[0].textContent')
        overtime = form.get_by_role('checkbox', name=f'Overtime — {name}', exact=True)
        keep = form.get_by_role('checkbox', name=f'Keep assigned — {name}', exact=True)
        expect(overtime).to_be_visible(); expect(keep).to_be_visible()
        overtime.check(); keep.check()
        save_dialog(form, 'Save draft session')
        saved = h.detail(w)['shifts'][0]['participants'][0]
        assert saved['overtime'] and saved['fixed']
        page.reload()
        form = edit_session(page)
        expect(form.get_by_role('checkbox', name=OVERTIME)).to_be_checked()
        expect(form.get_by_role('checkbox', name=KEEP)).to_be_checked()
        # Same-day sessions show the end as a time only.
        form.get_by_label('Session start', exact=True).fill('2026-10-06T08:00')
        form.get_by_label('Session end', exact=True).fill('2026-10-06T12:30')
        expect(form.get_by_text('Whole session for everyone · 6 Oct 2026, 08:00 – 12:30', exact=True)).to_be_visible()
        assert not errors
    finally:
        context.close()


def test_read_only_role_sees_no_session_editing(browser, live_server, h):
    workspace = h.shift(h.workspace())['workspace']
    context, page = sign_in(browser, live_server, 'auditor')
    try:
        open_rota(page, workspace['id'])
        open_session(page)
        expect(page.get_by_role('button', name='Edit session', exact=True)).to_have_count(0)
        expect(page.get_by_role('checkbox', name=OVERTIME)).to_have_count(0)
        expect(page.get_by_role('checkbox', name=KEEP)).to_have_count(0)
    finally:
        context.close()


def test_session_people_follow_local_day_and_keep_saved_nonmembers(browser, live_server, h):
    trainee, supervisor, current = h.seed['people']
    w = h.shift(h.workspace(), people=[trainee])['workspace']
    session = h.detail(w)['shifts'][0]
    newcomer = h.configure('people', {'display_name': 'Fictional New Member'})['record']
    h.command('coordinator', 'membership.create', {
        'person_id': newcomer['id'], 'category_id': h.seed['category'], 'starts_on': '2026-10-06'})
    with transaction(h.app.state.engine, write=True) as db:
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        _, shared = other_department_people(db, organisation.id, 'Synthetic Shared Supervisor')
        organisation.share_people_between_departments = True
        db.flush()
        db.scalar(select(m.Membership).where(m.Membership.person_id == shared)).ends_on = date(2026, 10, 8)
        db.add(m.Membership(person_id=shared, department_id=h.seed['department_id'], category_id=h.seed['category'],
                            starts_on=date(2026, 10, 7), ends_on=date(2026, 10, 8)))
        assignment = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == session['id']))
        assignment.participation, assignment.supervisor_person_id = 'trainee', supervisor
        for membership in db.scalars(select(m.Membership).where(m.Membership.person_id.in_((trainee, supervisor)))):
            membership.ends_on = date(2026, 10, 6)

    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        form = edit_session(page)
        participant = form.get_by_label('Participant', exact=True)
        named = form.get_by_label('Named supervisor', exact=True)
        expect(participant.locator(f'option[value="{current}"]')).to_have_count(1)
        expect(named.locator(f'option[value="{current}"]')).to_have_count(1)
        expect(participant.locator(f'option[value="{newcomer["id"]}"]')).to_have_count(0)
        expect(named.locator(f'option[value="{newcomer["id"]}"]')).to_have_count(0)

        form.get_by_label('Session start', exact=True).fill('2026-10-06T08:00')
        form.get_by_label('Session end', exact=True).fill('2026-10-06T12:00')
        expect(participant.locator(f'option[value="{newcomer["id"]}"]')).to_have_count(1)
        expect(named.locator(f'option[value="{newcomer["id"]}"]')).to_have_count(1)
        expect(participant).to_have_value(trainee)
        expect(named).to_have_value(supervisor)
        expect(participant).to_have_accessible_description('Not a current department member on Tue 6 Oct 2026.')
        expect(named).to_have_accessible_description('Not a current department member on Tue 6 Oct 2026.')
        expect(participant.locator(f'option[value="{supervisor}"]')).to_have_count(0)
        expect(named.locator(f'option[value="{trainee}"]')).to_have_count(0)

        named.click()
        search = page.get_by_role('combobox', name='Search Named supervisor')
        options = page.get_by_role('listbox', name='Named supervisor')
        shared_option = options.get_by_role('option', name=re.compile('Synthetic Shared Supervisor'))
        expect(shared_option).to_have_count(0)
        search.fill('Shared Supervisor')
        shared_option.click()
        expect(named).to_have_value(shared)

        form.get_by_label('Session start', exact=True).fill('2026-10-07T08:00')
        form.get_by_label('Session end', exact=True).fill('2026-10-07T12:00')
        shared_value = named.locator(f'option[value="{shared}"]')
        expect(shared_value).not_to_have_attribute('data-search-only', '')
        expect(named).to_be_enabled()
        expect(named).to_have_value(shared)
        named.click()
        expect(shared_option).to_have_count(1)
        search.press('Escape')

        form.get_by_label('Session start', exact=True).fill('2026-10-06T08:00')
        form.get_by_label('Session end', exact=True).fill('2026-10-06T12:00')
        expect(shared_value).to_have_attribute('data-search-only', '')
        expect(named).to_be_enabled()
        expect(named).to_have_value(shared)
        named.click()
        expect(shared_option).to_have_count(0)
        search.press('Escape')

        form.get_by_label('Session start', exact=True).fill('2026-10-08T08:00')
        form.get_by_label('Session end', exact=True).fill('2026-10-08T12:00')
        expect(named).to_have_value('')
        expect(named).to_have_accessible_description(
            'Synthetic Shared Supervisor is unavailable on Thu 8 Oct 2026. The selection was cleared.')

        form.get_by_label('Session start', exact=True).fill('2026-10-04T08:00')
        form.get_by_label('Session end', exact=True).fill('2026-10-04T12:00')
        expect(named).to_be_enabled()
        named.click()
        search.fill('Shared Supervisor')
        shared_option.click()
        expect(named).to_have_value(shared)
        form.get_by_role('checkbox', name=KEEP).check()
        save_dialog(form, 'Save draft session')
        [saved] = h.detail(w)['shifts'][0]['participants']
        assert (saved['person_id'], saved['supervisor_person_id'], saved['fixed']) == (trainee, shared, True)
    finally:
        context.close()


@pytest.mark.parametrize('viewport,scheme', [({'width': 390, 'height': 844}, 'light'), (None, 'dark')], ids=['phone', 'dark'])
def test_session_form_fits_phone_and_renders_dark(browser, live_server, h, viewport, scheme):
    h.shift(h.workspace())
    context, page = sign_in(browser, live_server, 'coordinator', viewport)
    errors = watch(page)
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'planner')
        # Phone has no List view: start from Add session and add a person.
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        form.get_by_role('button', name='Add participant', exact=True).click()
        expect(form.get_by_role('checkbox', name=KEEP)).to_be_visible()
        assert form.evaluate('d => d.scrollWidth <= d.clientWidth + 1')
        assert page.evaluate('document.scrollingElement.scrollWidth <= innerWidth + 1')
        if scheme == 'dark':
            bg = form.locator('.nested-card').first.evaluate('n => getComputedStyle(n).backgroundColor')
            assert sum(int(n) for n in re.findall(r'\d+', bg)[:3]) < 384, bg
        assert not errors
    finally:
        context.close()


def test_add_session_uses_shared_date_time_fields_and_order(browser, live_server, h):
    """SR-12 / LIVE-37: Add session asks Duty type → Clinics → Location → when, with the shared
    date field (no browser picker), and starts on the first day in view, not the rota's first day."""
    w = h.workspace('Add session order', '2026-10-04', '2026-10-25')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f"schedule/week/2026-10-12?edit={w['id']}")
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        form = page.locator('.dock-panel')
        text = form.inner_text()
        order = [text.index(x) for x in ('Duty type', 'Clinics', 'Location', 'Session start')]
        assert order == sorted(order), text[:400]
        expect(form.locator('input[type=date], input[type=datetime-local]')).to_have_count(0)
        start = form.get_by_label('Session start', exact=True).input_value()
        assert '11 Oct' in start or '12 Oct' in start, start  # the week in view, not 4 Oct
    finally:
        context.close()
