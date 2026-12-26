"""Data health stays reachable (audit C-24, C-27, C-33): once setup is done the guide is still first in Configuration,
named Data health with what is left to fix; the Opening hours step opens Services filtered to the clinics without hours; an item
whose setup step is not done yet (no ranks, no clinics) is not listed as a data problem; an empty list that needs another
kind first (recurring sessions need duty types) offers that step instead of a Create that cannot be saved (C-28)."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import contacts
from packages.contracts.schemas import ROLE_LABELS
from .governance_support import identity, second_department
from .test_browser import keyboard_focus, open_add_session, browser, live_server, sign_in, navigate, new_draft, save_dialog  # noqa: F401
from .test_browser_configuration_shell import expect_coordinator_sections
from .test_browser_people_merged import row as person_row
from .test_browser_w3_setup_today import finish_required_steps, empty_department, waiting_rule
from .test_resources_calendars import update

pytestmark = pytest.mark.browser


def test_data_health_stays_first_and_set_hours_opens_the_clinics_without_hours(browser, live_server, h):
    # Opening hours is done only when every clinic has them (8df451143): setup done needs them all, so the one thing to
    # fix is a rule waiting for approval; a clinic losing its hours then reopens the step, whose Set opening hours lists it.
    finish_required_steps(h, clinic_hours=True)
    waiting_rule(h)
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration')
        expect(page).to_have_url(re.compile(r'#configuration/assignment_types$'))  # setup done: opens on a list
        health = page.locator('.config-nav [data-section=setup]')
        expect(health).to_have_accessible_name('Data health, 1 thing to fix')
        expect(health.locator('.nav-count')).to_have_text('1')
        health.click()
        expect(page.locator('.setup-hero h2')).to_have_text('Ready to plan · 1 thing to fix')
        clinic = next(s for s in h.get('admin', '/api/catalogues')['services'] if s.get('active') is not False)
        update(h, 'services', clinic, calendar_id=None)
        page.reload()
        expect(page.locator('.setup-hero h2')).to_have_text('Set up your department')
        step = page.locator('.setup-step').filter(has=page.get_by_text('Opening hours', exact=True))
        expect(step).to_contain_text('1 service without opening hours')
        # Said once: the unfinished step says it; Data health does not list it again beside it.
        expect(page.locator('.setup-health')).not_to_contain_text('opening hours')
        step.get_by_role('button', name='Set opening hours', exact=True).click()
        expect(page).to_have_url(re.compile(r'#configuration/services'))
        rows = page.locator('.config-pane[data-kind=services] .dt-body tbody tr')
        expect(rows).to_have_count(1)  # only the clinic without opening hours
        expect(rows.filter(has_text=clinic['name']).filter(has_text='Not set')).to_have_count(1)
    finally:
        context.close()


def test_coordinator_keeps_data_health_beside_tags_on_a_phone(browser, live_server, h):
    finish_required_steps(h, clinic_hours=True)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844})
    page.emulate_media(color_scheme='dark')
    try:
        navigate(page, 'configuration/tags')
        nav = page.locator('.config-nav')
        expect_coordinator_sections(page, h)
        expect(nav.locator('[data-section=auto_schedule]')).to_have_count(1)
        expect(nav.locator('[data-section=setup]')).to_have_text('Data health')
        expect(nav.locator('[data-section=scheduling_groups]')).to_have_count(1)
        expect(nav.locator('[data-section=tags]')).to_have_attribute('aria-current', 'page')
    finally:
        context.close()


def test_health_lists_no_problem_whose_setup_step_is_not_done(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/setup')
        titles = page.evaluate("""async () => { const {dataHealth} = await window.importBundle('setup_guide.js');
          const ctx = c => ({me: {organisation: {timezone: 'Etc/GMT-2'}}, catalogues: c});
          const open = {catalogue() {}, page() {}};
          const person = {id: 'p1', display_name: 'Fictional Person'};
          return [dataHealth(ctx({people: [person]}), open).map(i => i.title),
                  dataHealth(ctx({people: [person], categories: [{id: 'r'}], services: [{id: 's', name: 'Clinic', calendar_id: 'c'}]}), open).map(i => i.title)]; }""")
        assert titles[0] == []  # no ranks or clinics yet: those steps say so, not Data health
        assert titles[1] == ['People without a current rank', 'People not eligible for any clinic']
    finally:
        context.close()


def test_setup_and_data_health_counts_follow_the_department_directory(browser, live_server, h):
    staff_label = ROLE_LABELS['staff']
    second_department(h)
    for index in range(4, 7):
        h.command('separate-admin', 'catalogue.create', {'catalogue': 'people',
            'value': {'display_name': f'{staff_label} {index:02}(test)'}, 'reason': 'Add synthetic colleague'})
    local_name = f'{staff_label} 07(test)'
    h.command('admin', 'catalogue.create', {'catalogue': 'people',
        'value': {'display_name': local_name}, 'reason': 'Add synthetic colleague'})
    directory_count = len(h.get('staff', '/api/directory')['people'])
    assert directory_count == len(h.seed['people']) + 1

    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/setup')
        people_step = page.locator('.setup-step').filter(has=page.get_by_text('People & eligibility', exact=True))
        expect(people_step.get_by_text(f'{directory_count} people', exact=True)).to_be_visible()
        for index, title in enumerate(('People without a current rank', 'People not eligible for any clinic')):
            if index:
                navigate(page, 'configuration/setup')
            item = page.locator('.setup-health').get_by_role('listitem').filter(has_text=title)
            expect(item.locator('strong')).to_have_text(re.compile(f'^1 .* {title}$'))
            expect(item).not_to_contain_text(local_name)
            item.get_by_role('button', name='Show them').click()
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'people')
            expect(page.locator('.dt-table tbody tr')).to_have_count(1)
            expect(page.locator('.dt-table tbody')).to_contain_text(local_name)
    finally:
        context.close()


def test_empty_recurring_sessions_offer_the_missing_step_not_create(browser, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/recurring_series')
        empty_department(page)
        state = page.locator('.config-pane[data-kind=recurring_series] .empty-state')
        expect(state).to_contain_text('No duty types yet.')
        expect(state.get_by_role('button', name='New recurring session')).to_have_count(0)
        state.get_by_role('button', name='Add a duty type', exact=True).click()
        expect(page).to_have_url(re.compile(r'#configuration/assignment_types$'))
    finally:
        context.close()


def test_new_department_setup_guide_guides_every_prerequisite_without_dead_ends(browser, live_server, h):
    """Issue 2738: a new department guides Location types -> Locations -> Services -> Duty types -> Ranks -> People
    without unguided dead ends, and shows missing-prerequisite links only while the prerequisite is missing."""
    with transaction(h.app.state.engine, write=True) as db:
        dept = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic fresh setup department')
        db.add(dept)
        db.flush()
        contacts.seed(db, dept.id)
        dept_id = dept.id
    identity(h, 'fresh-setup-admin', ['admin', 'coordinator', 'credentialer'], department=dept_id)
    context, page = sign_in(browser, live_server, 'fresh-setup-admin')
    try:
        navigate(page, 'configuration/setup')
        expect(page.locator('.setup-step .setup-title strong').first).to_be_visible()
        titles = page.locator('.setup-step .setup-title strong').all_inner_texts()
        assert titles.index('Location types') == 0
        assert (titles.index('Location types') < titles.index('Locations') < titles.index('Services')
                < titles.index('Opening hours') < titles.index('Duty types')
                < titles.index('Ranks & skills') < titles.index('People & eligibility')), titles
        expect(page.locator('.setup-step.current')).to_contain_text('Location types')
        # A later step says what it is for behind its "?" (#4685), here with the keyboard.
        keyboard_focus(page.get_by_role('button', name='About People & eligibility', exact=True))
        expect(page.get_by_role('tooltip')).to_contain_text('give them a current rank')
        page.keyboard.press('Escape')

        # 1. Locations before Location types: empty state guides straight to Location types instead of an unsaveable form.
        navigate(page, 'configuration/locations')
        loc_empty = page.locator('.config-pane[data-kind=locations] .empty-state')
        expect(loc_empty).to_contain_text('No location types yet.')
        expect(loc_empty.get_by_role('button', name='New location', exact=True)).to_have_count(0)
        loc_empty.get_by_role('button', name='Add location types', exact=True).click()
        expect(page).to_have_url(re.compile(r'#configuration/location_types$'))

        page.locator('.config-pane[data-kind=location_types]').get_by_role('button', name='New location type', exact=True).click()
        dialog = page.get_by_role('dialog', name='New location type', exact=True)
        dialog.get_by_label('Name', exact=True).fill('Clinic room')
        save_dialog(dialog)

        # Once a location type exists, Locations offers New location with zero missing-setup helper text.
        navigate(page, 'configuration/locations')
        page.locator('.config-pane[data-kind=locations]').get_by_role('button', name='New location', exact=True).click()
        dialog = page.get_by_role('dialog', name='New location', exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.locator('.missing-setup')).to_have_count(0)
        dialog.get_by_label('Name', exact=True).fill('Room 1')
        dialog.get_by_label('Location type', exact=True).select_option(label='Clinic room')
        save_dialog(dialog)

        # 2. Duty type and Add session before Services: staffed duty surfaces the service prerequisite and links directly to Services.
        navigate(page, 'configuration/assignment_types')
        page.locator('.config-pane[data-kind=assignment_types]').get_by_role('button', name='New duty type', exact=True).click()
        dialog = page.get_by_role('dialog', name='New duty type', exact=True)
        expect(dialog.locator('.missing-setup')).to_contain_text('Staffed duties need a service')
        expect(dialog.locator('.missing-setup').get_by_role('button', name='Add services', exact=True)).to_be_visible()
        dialog.get_by_label('Purpose', exact=True).select_option('protected')
        expect(dialog.locator('.missing-setup')).to_be_hidden()
        dialog.get_by_label('Purpose', exact=True).select_option('staffed')
        expect(dialog.locator('.missing-setup')).to_be_visible()
        dialog.get_by_label('Name', exact=True).fill('Morning clinic')
        save_dialog(dialog)

        # Home reports the missing service instead of offering New rota prematurely.
        navigate(page, 'home')
        expect(page.locator('.home-missing')).to_contain_text('No services yet')

        # Opening Add session without any service stops with guidance and links directly to Services.
        navigate(page, 'schedule')
        new_draft(page)
        draft_dialog = page.get_by_role('dialog', name='New rota', exact=True)
        draft_dialog.get_by_label('Rota name', exact=True).fill('First setup rota')
        save_dialog(draft_dialog)
        open_add_session(page)
        session_panel = page.locator('.dock-panel')
        session_panel.get_by_label('Duty type', exact=True).select_option(label='Morning clinic')
        session_panel.get_by_label('Location', exact=True).select_option(label='Room 1')
        expect(session_panel.locator('.missing-setup')).to_contain_text('Staffed duties need a service.')
        expect(session_panel.locator('.missing-setup')).to_contain_text('No services yet.')
        session_panel.get_by_role('button', name='Save draft session', exact=True).click()
        expect(session_panel).to_contain_text('A staffed duty needs at least one service.')
        session_panel.locator('.missing-setup').get_by_role('button', name='Add services', exact=True).click()
        expect(page).to_have_url(re.compile(r'#configuration/services$'))
        expect(session_panel).to_have_count(0)

        page.locator('.config-pane[data-kind=services]').get_by_role('button', name='New service', exact=True).click()
        dialog = page.get_by_role('dialog', name='New service', exact=True)
        dialog.get_by_label('Name', exact=True).fill('General clinic')
        save_dialog(dialog)

        # Once a service exists, New duty type shows no missing-service helper text.
        navigate(page, 'configuration/assignment_types')
        page.locator('.config-pane[data-kind=assignment_types]').get_by_role('button', name='New duty type', exact=True).click()
        dialog = page.get_by_role('dialog', name='New duty type', exact=True)
        expect(dialog).to_be_visible()
        expect(dialog.locator('.missing-setup')).to_have_count(0)
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)

        # 3. Clinic eligibility before Ranks / assigning a rank names the rank (department membership) prerequisite.
        navigate(page, 'people')
        page.get_by_role('button', name='New person', exact=True).click()
        dialog = page.get_by_role('dialog', name='New person', exact=True)
        dialog.get_by_label('Display name', exact=True).fill('Fictional Clinician')
        save_dialog(dialog)
        person_panel = page.locator('.dock-panel.person-panel')
        person_panel.get_by_role('button', name='Authorise eligibility', exact=True).click()
        dialog = page.get_by_role('dialog', name='Authorise clinics', exact=True)
        expect(dialog.locator('.missing-setup')).to_contain_text('current rank (department membership)')
        dialog.locator('.missing-setup').get_by_role('button', name='Add ranks', exact=True).click()
        expect(page).to_have_url(re.compile(r'#configuration/categories$'))

        page.locator('.config-pane[data-kind=categories]').get_by_role('button', name='New rank', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rank', exact=True)
        dialog.get_by_label('Name', exact=True).fill('Consultant')
        save_dialog(dialog)

        # Rank exists in the department, but the person does not have one yet: Authorise clinics links directly to Add rank.
        navigate(page, 'people')
        person_row(page, 'Fictional Clinician').get_by_role('button', name=re.compile('^Open ')).click()
        person_panel = page.locator('.dock-panel.person-panel')
        person_panel.get_by_role('button', name='Authorise eligibility', exact=True).click()
        dialog = page.get_by_role('dialog', name='Authorise clinics', exact=True)
        expect(dialog.locator('.missing-setup')).to_contain_text('no current rank (department membership)')
        # Add rank opens over Authorise clinics, which keeps what was ticked. Cancelled, nothing has changed.
        dialog.get_by_label('General clinic', exact=True).check()
        rank_dialog = page.get_by_role('dialog', name='Add rank', exact=True)
        dialog.locator('.missing-setup').get_by_role('button', name='Add rank', exact=True).click()
        rank_dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(rank_dialog).to_have_count(0)
        expect(dialog.locator('.missing-setup')).to_contain_text('no current rank (department membership)')
        expect(dialog.get_by_label('General clinic', exact=True)).to_be_checked()

        dialog.locator('.missing-setup').get_by_role('button', name='Add rank', exact=True).click()
        rank_dialog.get_by_label('Rank', exact=True).select_option(label='Consultant')
        rank_dialog.get_by_role('button', name='Add rank', exact=True).click()
        expect(rank_dialog).to_have_count(0)

        # Once the rank is saved, the same window has no missing-setup text, still has the clinic ticked and saves cleanly.
        expect(dialog.locator('.missing-setup')).to_have_count(0)
        expect(dialog.get_by_label('General clinic', exact=True)).to_be_checked()
        dialog.get_by_role('button', name='Authorise clinics', exact=True).click()
        expect(dialog).to_have_count(0)
        # Opened again, it says nothing is missing either.
        person_panel.get_by_role('button', name='Authorise eligibility', exact=True).click()
        expect(dialog.get_by_label('General clinic', exact=True)).to_be_visible()
        expect(dialog.locator('.missing-setup')).to_have_count(0)
    finally:
        context.close()
