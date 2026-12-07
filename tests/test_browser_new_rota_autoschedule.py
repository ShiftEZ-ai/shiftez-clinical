"""New rota (audit G-01, G-02, G-30, G-42): a start that cannot succeed is disabled with its reason, the dialog has no
taglines, and a rota created with "Run auto-schedule after setup" opens on its Auto-schedule panel, which shows the run
and then its result without any click. Coordinator, 1440 light and 390 dark."""
import re

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one
from .test_browser import browser, holding, live_server, sign_in, navigate, new_draft, save_dialog  # noqa: F401
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_series_reconciliation import template

pytestmark = pytest.mark.browser
VIEWS = [pytest.param({'width': 1440, 'height': 900}, 'light', id='1440-light'),
         pytest.param({'width': 390, 'height': 844}, 'dark', id='390-dark')]


def start_choice(dialog, value):
    return dialog.get_by_label('Start from', exact=True).locator(f'option[value="{value}"]')


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_a_start_that_cannot_succeed_is_disabled_with_its_reason(browser, live_server, h, view, scheme):
    series = [r for r in h.get('admin', '/api/catalogues')['recurring_series'] if r.get('active')]
    rotas = h.get('coordinator', '/api/workspaces?limit=1')['workspaces']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, 'planner')
        new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        expect(dialog).not_to_contain_text('Nothing is shared with staff until it is approved and published')
        expect(dialog).not_to_contain_text('Current rules and eligibility apply')
        if series:
            expect(start_choice(dialog, 'patterns')).to_be_enabled()
        else:
            expect(start_choice(dialog, 'patterns')).to_be_disabled()
            expect(start_choice(dialog, 'patterns')).to_have_attribute('data-hint', 'None set up yet · Configuration')
        if rotas:
            expect(start_choice(dialog, 'previous')).to_be_enabled()
        else:
            expect(start_choice(dialog, 'previous')).to_be_disabled()
            expect(start_choice(dialog, 'previous')).to_have_attribute('data-hint', 'no rota to copy yet')
        # An empty rota has nothing to auto-schedule: no toggle for it.
        expect(dialog.get_by_label('Run auto-schedule after setup', exact=True)).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize('start_from', ['patterns', 'previous'], ids=['recurring', 'copy'])
def test_new_rota_creates_a_draft_without_starting_auto_schedule(browser, live_server, h, start_from):
    if start_from == 'patterns':
        template(h, days=(0,), ends_on=None)
    else:
        h.shift(h.workspace('Copy source'), people=[])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'schedule/week/2026-10-04' if start_from == 'patterns' else 'planner')
        new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        dialog.get_by_label('Start from', exact=True).select_option(start_from)
        automate = dialog.get_by_label('Run auto-schedule after setup', exact=True)
        expect(automate).to_be_visible()
        expect(automate).not_to_be_checked()
        # The name follows the dates from the server's suggestion; a person presses Create once it is there.
        expect(dialog.get_by_label('Rota name', exact=True)).to_have_value(re.compile(r'^Rota '))

        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json.get('kind') == 'workspace.create') as created:
            save_dialog(dialog, 'Create draft')
        assert created.value.ok, created.value.text()
        assert created.value.request.post_data_json['payload']['generate_assignments'] is False
        result = created.value.json()
        assert result['setup']['created'] > 0
        jobs = h.get('coordinator', '/api/jobs?workspace_id=' + result['workspace']['id'])['jobs']
        assert not any(job['kind'] == 'generation' for job in jobs)
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', VIEWS)
def test_new_rota_with_auto_schedule_opens_on_its_run_and_result(browser, cp_server, h, view, scheme):
    source = h.shift(h.workspace('Copy source for auto-schedule'), people=[])['workspace']
    context, page = sign_in(browser, cp_server, 'coordinator', viewport=view)
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, 'planner')
        new_draft(page)
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        dialog.get_by_label('Start from', exact=True).select_option('previous')
        expect(dialog.get_by_label('Previous rota', exact=True)).to_have_value(source['id'])
        automate = dialog.get_by_label('Run auto-schedule after setup', exact=True)
        expect(automate).not_to_be_checked()
        expect(dialog.get_by_role('button', name=re.compile('^Create draft'))).to_be_visible()
        # F-N1: the button says the run starts too; unticked, it is a plain Create draft.
        automate.check()
        create = dialog.get_by_role('button', name=re.compile('^Create and auto-schedule'))
        expect(create).to_be_visible()
        automate.uncheck()
        expect(dialog.get_by_role('button', name=re.compile('^Create draft'))).to_be_visible()
        automate.check()
        save_dialog(dialog, re.compile('^Create and auto-schedule'))
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()  # opened for the run, not left closed on an unstaffed draft
        expect(panel.locator('.auto-body')).to_have_attribute('data-state', 'run')
        process_one(h.app.state.engine)
        expect(panel.get_by_role('region', name='Review')).to_be_visible(timeout=20000)
    finally:
        context.close()


def test_create_before_the_suggested_name_lands_clears_its_error_when_it_does(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    overlaps = '**/api/schedule/overlaps?**'
    try:
        with holding(page) as held:
            navigate(page, 'planner')
            held.hold(overlaps)
            with page.expect_request(lambda r: '/api/schedule/overlaps?' in r.url):
                new_draft(page)
            dialog = page.get_by_role('dialog', name='New rota', exact=True)
            name = dialog.get_by_label('Rota name', exact=True)
            expect(name).to_have_value('')
            dialog.get_by_role('button', name='Create draft', exact=True).click()
            expect(name).to_have_attribute('aria-invalid', 'true')
            # The field's own error: the dialog's screen-reader live region repeats the same words for a moment.
            error = dialog.locator('.field-error').filter(has_text=re.compile(r'^Add a rota name$'))
            expect(error).to_be_visible()
            # Release answers what is held, then unroutes: unrouting first already lets them through (Playwright 1.63+).
            held.release(overlaps)
            expect(name).to_have_value(re.compile(r'^Rota '))
            expect(name).not_to_have_attribute('aria-invalid', 'true')
            expect(error).to_be_hidden()
    finally:
        context.close()


def test_new_rota_from_schedule_starts_after_latest_rota_unless_viewing_future_empty_period(browser, live_server, h):
    from datetime import datetime, timedelta
    from .test_browser_home import local_today, month_start
    from .test_browser_schedule_views import show

    day = local_today()
    this_month = month_start(day, 0)
    next_month = month_start(day, 1)
    after_next = month_start(day, 2)
    future_month = month_start(day, 3)
    after_future = month_start(day, 4)

    w = h.workspace('Current month rota', this_month.isoformat(), next_month.isoformat())
    w = h.shift(w, start=f'{this_month.isoformat()}T08:00:00+02:00', end=f'{this_month.isoformat()}T12:00:00+02:00')['workspace']
    h.publish(w)

    def dialog_span(dialog):
        parse = lambda label: datetime.strptime(dialog.get_by_label(label, exact=True).input_value(), '%a %d %b %Y').date().isoformat()
        return parse('First day'), parse('Last day')

    expected_next = (next_month.isoformat(), (after_next - timedelta(days=1)).isoformat())
    expected_future = (future_month.isoformat(), (after_future - timedelta(days=1)).isoformat())

    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        page.get_by_role('button', name='New rota', exact=True).first.click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        assert dialog_span(dialog) == expected_next
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)

        show(page, f'schedule/week/{day.isoformat()}?edit=none')
        page.locator('#main').get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        assert dialog_span(dialog) == expected_next
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)

        show(page, f'schedule/month/{future_month.isoformat()}?edit=none')
        page.locator('#main').get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        assert dialog_span(dialog) == expected_future
    finally:
        context.close()


def test_new_rota_keeps_a_filled_or_programmatic_name_across_date_changes(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    overlaps = '**/api/schedule/overlaps?**'
    try:
        navigate(page, 'home')
        page.get_by_role('button', name='New rota', exact=True).first.click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        name = dialog.get_by_label('Rota name', exact=True)
        first = dialog.get_by_label('First day', exact=True)
        last = dialog.get_by_label('Last day', exact=True)
        expect(name).to_have_value(re.compile(r'^Rota '))

        # An untouched suggested name continues to track date changes.
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-02-01' in r.url and 'ends_on=2027-03-01' in r.url):
            first.fill('2027-02-01')
            last.fill('2027-02-28')
        expect(name).to_have_value(re.compile(r'Feb 2027'))

        # Filling a custom name before changing dates keeps it.
        name.fill('Custom coverage rota')
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-03-01' in r.url and 'ends_on=2027-04-01' in r.url):
            first.fill('2027-03-01')
            last.fill('2027-03-31')
        expect(name).to_have_value('Custom coverage rota')

        # Clearing the field hands it back to the suggested name on the next date change.
        name.fill('')
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-04-01' in r.url and 'ends_on=2027-05-01' in r.url):
            first.fill('2027-04-01')
            last.fill('2027-04-30')
        expect(name).to_have_value(re.compile(r'Apr 2027'))

        # Programmatic input (autofill/paste/extension without trusted typing) is also kept across date changes.
        name.evaluate("""el => {
            el.value = 'Autofilled spring rota';
            el.dispatchEvent(new Event('input', {bubbles: true}));
        }""")
        with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url and 'starts_on=2027-05-01' in r.url and 'ends_on=2027-06-01' in r.url):
            first.fill('2027-05-01')
            last.fill('2027-05-31')
        expect(name).to_have_value('Autofilled spring rota')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        page.get_by_role('button', name='Discard changes', exact=True).click()
        expect(dialog).to_have_count(0)

        # A programmatic name entered before the first suggestion arrives is kept when that answer lands.
        with holding(page) as held:
            held.hold(overlaps)
            with page.expect_request(lambda r: '/api/schedule/overlaps?' in r.url):
                page.get_by_role('button', name='New rota', exact=True).first.click()
            dialog = page.get_by_role('dialog', name='New rota', exact=True)
            name = dialog.get_by_label('Rota name', exact=True)
            expect(name).to_have_value('')
            name.evaluate("""el => {
                el.value = 'Early autofilled rota';
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""")
            with page.expect_response(lambda r: '/api/schedule/overlaps?' in r.url):
                held.release(overlaps)
            expect(name).to_have_value('Early autofilled rota')
    finally:
        context.close()
