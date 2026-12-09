"""End-to-end journeys for the planner, calendar and setup improvements (real browser, API and database)."""
import re
from urllib.parse import quote
import pytest
from playwright.sync_api import expect
from sqlalchemy import select
from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_browser_cp_sat import _joins, _check_after_apply
from .test_events import event_type
from .test_browser import auto_setup, auto_result, route_fetch, wait_held, wait_run_created, browser, live_server, sign_in, navigate, open_scheduling, open_rota, planner_tool  # noqa: F401

pytestmark = pytest.mark.browser


def test_choose_which_suggestions_to_apply_then_undo(browser, live_server, h):
    from apps.worker.main import process_one
    w = h.shift(h.workspace('Choose suggestions'), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_scheduling(page)
        open_rota(page, w['id'])
        page.get_by_role('button', name='Run auto-schedule', exact=True).click()
        expect(page.locator('#auto-panel').get_by_role('progressbar')).to_be_visible()  # drawn as soon as Run is pressed
        wait_run_created(page)  # the worker can only take the run once job.create has answered
        process_one(h.app.state.engine)
        page.get_by_role('button', name='Review latest result', exact=True).click(timeout=15000)
        dialog = page.get_by_role('dialog', name='Auto-schedule results')
        rows = dialog.locator('.dt-table tbody tr')
        expect(rows).to_have_count(2)
        rows.nth(0).locator('input.bulk-check').uncheck()
        joined = _joins(page)
        dialog.get_by_role('button', name='Apply chosen (1 of 2)', exact=True).click()
        expect(page.get_by_text('Suggestions applied to the draft.')).to_be_visible()
        _check_after_apply(page, h, w['id'], joined)  # the worker finishes the complete check Apply queued (BE-18)
        assert sum(bool(s['participants']) for s in h.detail(w)['shifts']) == 1
        # The applied result counts what was chosen and saved, not every suggestion (DEV: 449 of 461 read "461 added").
        expect(page.get_by_text('1 added · 0 removed', exact=True)).to_be_visible()
        expect(page.get_by_text('2 added', exact=False)).to_have_count(0)
        # After a reload the count comes from the stored result (server's applied record), not this browser's memory.
        page.reload()
        navigate(page, 'planner')
        open_scheduling(page)
        open_rota(page, w['id'])
        auto_result(page.locator('#auto-panel'))
        expect(page.get_by_text('1 added · 0 removed', exact=True)).to_be_visible()
        expect(page.get_by_text('2 added', exact=False)).to_have_count(0)
    finally:
        context.close()


def test_chosen_apply_then_undo_restores_the_draft(browser, live_server, h):
    from apps.worker.main import process_one
    w = h.shift(h.workspace('Choose then undo'), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_scheduling(page)
        open_rota(page, w['id'])
        page.get_by_role('button', name='Run auto-schedule', exact=True).click()
        expect(page.locator('#auto-panel').get_by_role('progressbar')).to_be_visible()
        wait_run_created(page)
        process_one(h.app.state.engine)
        page.get_by_role('button', name='Review latest result', exact=True).click(timeout=15000)
        dialog = page.get_by_role('dialog', name='Auto-schedule results')
        dialog.locator('.dt-table tbody tr').nth(0).locator('input.bulk-check').uncheck()
        joined = _joins(page)
        dialog.get_by_role('button', name='Apply chosen (1 of 2)', exact=True).click()
        expect(page.get_by_text('Suggestions applied to the draft.')).to_be_visible()
        _check_after_apply(page, h, w['id'], joined)  # the worker finishes the complete check Apply queued (BE-18)
        # Draft edits save straight away; Undo puts the previous arrangement back.
        page.locator('.toast').get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Undone.', exact=False)).to_be_visible()
        assert not any(s['participants'] for s in h.detail(w)['shifts'])
    finally:
        context.close()


def test_resolve_walks_through_open_places(browser, live_server, h):
    w = h.shift(h.workspace('Resolve rota'), people=[])['workspace']
    h.lifecycle(w, 'validate')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_rota(page, w['id'])
        planner_tool(page, 'Resolve problems one by one')
        panel = page.locator('.wk-panel')
        expect(panel.locator('.resolve-bar')).to_contain_text('1 to resolve')
        panel.get_by_role('button', name=re.compile(r'^Assign (?!.* with a warning$)')).first.click()
        expect(page.get_by_text('Everything is resolved', exact=False)).to_be_visible(timeout=15000)
        assert h.detail(w)['shifts'][0]['participants']
    finally:
        context.close()


def test_arrow_keys_move_between_people_in_the_week(browser, live_server, h):
    a, b = h.seed['people'][:2]
    w = h.shift(h.workspace('Keyboard rota'), people=[a])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[b])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_rota(page, w['id'])
        chips = page.locator('.wk-grid button.pchip')
        expect(chips).to_have_count(2)
        chips.nth(0).focus()
        # The grid is one tab stop (S-17): arrows reach every control in it, so the session's own select box comes
        # first, then the next day's name.
        page.keyboard.press('ArrowRight')
        expect(page.locator('.wk-grid .wk-check').first).to_be_focused()
        page.keyboard.press('ArrowRight')
        expect(chips.nth(1)).to_be_focused()
        page.keyboard.press('ArrowLeft')
        page.keyboard.press('ArrowLeft')
        expect(chips.nth(0)).to_be_focused()
    finally:
        context.close()


def test_long_rota_is_scheduled_a_month_at_a_time(browser, live_server, h):
    w = h.workspace('Two month rota', '2026-10-04', '2026-12-04')
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    w = h.shift(w, start='2026-11-20T08:00:00+02:00', end='2026-11-20T12:00:00+02:00', people=[])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_scheduling(page)
        open_rota(page, w['id'])
        # It opens on the first month with an open place; a longer range is refused before anything runs.
        panel = page.locator('#auto-panel')
        auto_setup(panel)  # D76: the setup's fields open under Change
        expect(panel.get_by_label('From', exact=True)).to_have_value('Sun 4 Oct 2026')
        expect(panel.get_by_label('To', exact=True)).to_have_value('Sat 31 Oct 2026')
        panel.get_by_label('To', exact=True).fill('2026-12-03')
        # Said before Run is pressed (SR-28): Run is off and the panel says why.
        expect(panel.get_by_role('button', name='Run auto-schedule', exact=True)).to_be_disabled()
        expect(panel.locator('.auto-why')).to_have_text('Choose at most 31 days at a time.')
        assert h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'] == []
    finally:
        context.close()


def test_staff_subscribe_to_their_calendar_and_stop_sharing(browser, live_server, h):
    me = h.get('staff', '/api/me')['person_id']
    assert me == h.seed['people'][0], 'Seeded staff account must be linked to its person'
    h.publish(h.shift(h.workspace('Subscribed rota'), people=[me])['workspace'])
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page,'insights/exports')  # the subscription lives in Insights › Exports (and Home › Add to my calendar)
        page.get_by_role('button', name='Subscribe in my calendar', exact=True).click()
        link = page.get_by_label('Your private calendar link', exact=True)
        expect(link).to_have_value(re.compile(r'/calendar/[\w-]+\.ics$'))
        url = link.input_value()
        assert page.request.get(url).text().count('BEGIN:VEVENT') == 1
        # One tap per calendar app, each carrying the same private link.
        webcal = re.sub(r'^https?:', 'webcal:', url)
        expect(page.get_by_role('link', name='Apple or Outlook app', exact=True)).to_have_attribute('href', webcal)
        expect(page.get_by_role('link', name='Google Calendar', exact=True)).to_have_attribute('href', 'https://calendar.google.com/calendar/r?cid=' + quote(webcal, safe=''))
        expect(page.get_by_role('link', name='Outlook on the web', exact=True)).to_have_attribute('href', re.compile(r'^https://outlook\.office\.com/calendar/0/addfromweb\?url=' + re.escape(quote(url, safe=''))))
        # Same-button confirm in the link's ⋯ menu: the first click arms it, the second stops sharing.
        page.get_by_role('button', name='More link actions', exact=True).click()
        page.get_by_role('menuitem', name='Stop sharing', exact=True).click()
        page.get_by_role('menuitem', name='Confirm? Stop sharing', exact=True).click()
        expect(page.get_by_text('Calendar link stopped.')).to_be_visible()
        assert h.get('staff', '/api/calendar-feed')['active'] is False
    finally:
        context.close()


def test_staff_choose_how_much_their_calendar_shows_and_undo_it(browser, live_server, h):
    me = h.get('staff', '/api/me')['person_id']
    h.publish(h.shift(h.workspace('Subscribed rota'), people=[me])['workspace'])
    feed = h.command('staff', 'calendar_feed.create', {})
    hidden = [event_type(h)['id']]
    h.command('staff', 'calendar_feed.settings', {'hidden_event_type_ids': hidden}, revision=feed['revision'])
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        shows = page.get_by_role('radiogroup', name='Shows', exact=True)
        expect(shows.get_by_role('radio', name='Generic', exact=True)).to_have_attribute('aria-checked', 'true')
        shows.get_by_role('radio', name='Event and date', exact=True).click()
        expect(page.get_by_text('Calendar shows: Event and date.')).to_be_visible()
        expect(page.get_by_role('radio', name='Event and date', exact=True)).to_have_attribute('aria-checked', 'true')
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['detail'] == 'event_date' and saved['hidden_event_type_ids'] == hidden
        page.get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Undone.')).to_be_visible()
        expect(page.get_by_role('radio', name='Generic', exact=True)).to_have_attribute('aria-checked', 'true')
        restored = h.get('staff', '/api/calendar-feed')
        assert restored['detail'] == 'generic' and restored['hidden_event_type_ids'] == hidden
    finally:
        context.close()


def search_for(page, word, tap=False):
    """Search for a word and wait for its results to settle; returns the open command menu. `tap`: as on a phone, the
    search button in Menu (which stays open behind what search opened), not Ctrl K."""
    if tap:
        menu = page.get_by_role('button', name='Menu', exact=True)
        if menu.get_attribute('aria-expanded') != 'true':
            menu.click()
        page.get_by_role('dialog', name='Menu').get_by_role('button', name='Search or jump to', exact=True).click()
    else:
        page.keyboard.press('Control+k')
    palette = page.get_by_role('dialog', name='Command menu', exact=True)
    palette.get_by_role('combobox').fill(word)
    expect(palette.get_by_role('listbox')).not_to_have_attribute('aria-busy', 'true')
    return palette


@pytest.mark.parametrize('viewport', [{'width': 390, 'height': 844}, {'width': 1440, 'height': 1000}], ids=['phone', 'desktop'])
def test_staff_reach_their_calendar_subscription_from_schedule_and_search(browser, live_server, h, viewport):
    """Issue 2136: a person-linked employee reaches the calendar subscription from Schedule in two taps (Schedule tools,
    then Subscribe in my calendar) and from search by "calendar", "subscribe" or "sync", on a phone and a desktop."""
    me = h.get('staff', '/api/me')['person_id']
    assert me, 'The seeded staff account must be linked to its person'
    h.publish(h.shift(h.workspace('Calendar entry'), people=[me])['workspace'])
    context, page = sign_in(browser, live_server, 'staff', viewport, phone_notice=True)  # the phone scope as employees see it
    try:
        navigate(page, 'schedule')
        page.get_by_role('button', name='Schedule tools', exact=True).click()  # tap 1
        page.get_by_role('menu', name='Schedule tools').get_by_role('menuitem', name='Subscribe in my calendar…', exact=True).click()  # tap 2
        dialog = page.get_by_role('dialog', name='Calendar subscription', exact=True)
        subscribe = dialog.get_by_role('button', name='Subscribe in my calendar', exact=True)
        expect(subscribe).to_be_focused()  # the window opens on its one action, not on Close
        subscribe.click()
        link = dialog.get_by_label('Your private calendar link', exact=True)
        expect(link).to_have_value(re.compile(r'/calendar/[\w-]+\.ics$'))
        expect(link).to_be_focused()
        assert h.get('staff', '/api/calendar-feed')['active'] is True
        detail = dialog.get_by_role('radio', name='Event and date', exact=True)
        held = []
        page.route('**/api/commands', lambda route: held.append(route))
        with page.expect_request('**/api/commands'):
            detail.click()
        wait_held(page, held)
        [save] = held
        assert save.request.post_data_json['kind'] == 'calendar_feed.settings'
        expect(dialog.get_by_role('radio', name='Generic', exact=True)).to_have_attribute('aria-checked', 'true')
        save.continue_()
        page.unroute('**/api/commands')
        expect(detail).to_have_attribute('aria-checked', 'true')
        assert h.get('staff', '/api/calendar-feed')['detail'] == 'event_date'
        dialog.get_by_role('button', name='Close dialog', exact=True).click()
        expect(dialog).to_have_count(0)
        for word in ('calendar', 'subscribe', 'sync'):
            search_for(page, word, tap=viewport['width'] < 720).get_by_role('option', name='Subscribe in my calendar', exact=True).click()
            expect(dialog).to_be_visible()
            expect(dialog.get_by_role('button', name='More link actions', exact=True)).to_be_visible()  # the same subscription
            dialog.get_by_role('button', name='Close dialog', exact=True).click()
            expect(dialog).to_have_count(0)
    finally:
        context.close()


def test_calendar_detail_reports_committed_settings_when_status_read_fails(browser, live_server, h):
    me = h.get('staff', '/api/me')['person_id']
    h.publish(h.shift(h.workspace('Subscribed rota'), people=[me])['workspace'])
    feed = h.command('staff', 'calendar_feed.create', {})
    initial = h.command('staff', 'calendar_feed.settings', {'detail': 'event_date'}, revision=feed['revision'])
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        shows = page.get_by_role('radiogroup', name='Shows', exact=True)
        generic = shows.get_by_role('radio', name='Generic', exact=True)
        detailed = shows.get_by_role('radio', name='Event and date', exact=True)
        expect(detailed).to_have_attribute('aria-checked', 'true')
        status_path = '**/api/calendar-feed'
        page.route(status_path, lambda route: route.fulfill(status=500, content_type='application/json',
                   body='{"error":{"code":"READ_FAILED","message":"Cannot load calendar settings."}}'))

        def failed_read(response):
            return response.url.endswith('/api/calendar-feed') and response.status == 500

        with page.expect_response(failed_read):
            generic.click()
        expect(generic).to_have_attribute('aria-checked', 'true')
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['detail'] == 'generic' and saved['revision'] == initial['revision'] + 1
        with page.expect_response(failed_read):
            page.get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Undone.', exact=True)).to_be_visible()
        expect(detailed).to_have_attribute('aria-checked', 'true')
        restored = h.get('staff', '/api/calendar-feed')
        assert restored['detail'] == 'event_date' and restored['revision'] == saved['revision'] + 1

        # A later write makes the displayed revision stale and the status endpoint is still unavailable.
        current = h.command('staff', 'calendar_feed.settings', {'detail': 'event'}, revision=restored['revision'])
        with page.expect_response(failed_read):
            generic.click()
        reload_button = page.get_by_role('button', name='Reload calendar settings')
        expect(reload_button).to_be_visible()
        expect(shows).to_have_count(0)
        page.unroute(status_path)
        reload_button.click()
        expect(shows.get_by_role('radio', name='Event', exact=True)).to_have_attribute('aria-checked', 'true')
        assert h.get('staff', '/api/calendar-feed')['revision'] == current['revision']
    finally:
        context.close()


@pytest.mark.parametrize('replace_link', [False, True], ids=['later-privacy-edit', 'replacement-at-same-revision'])
def test_calendar_detail_undo_refuses_a_superseded_change(browser, live_server, h, replace_link):
    me = h.get('staff', '/api/me')['person_id']
    h.publish(h.shift(h.workspace('Subscribed rota'), people=[me])['workspace'])
    feed = h.command('staff', 'calendar_feed.create', {})
    h.command('staff', 'calendar_feed.settings', {'detail': 'event_date'}, revision=feed['revision'])
    hidden = [event_type(h)['id']] if replace_link else []
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        shows = page.get_by_role('radiogroup', name='Shows', exact=True)
        shows.get_by_role('radio', name='Event', exact=True).click()
        expect(page.get_by_text('Calendar shows: Event.', exact=True)).to_be_visible()
        undo_button = page.get_by_role('button', name='Undo', exact=True)
        undo_button.focus()
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['detail'] == 'event'
        if replace_link:
            replacement = h.command('staff', 'calendar_feed.create', {})
            # The replacement reaches the same revision as the edit whose Undo is still on screen.
            replacement = h.command('staff', 'calendar_feed.settings', {'hidden_event_type_ids': hidden},
                                    revision=replacement['revision'])
            assert replacement['feed_id'] != saved['feed_id']
            current = h.command('staff', 'calendar_feed.settings', {'detail': 'generic'}, revision=replacement['revision'])
            assert current['revision'] == saved['revision']
        else:
            current = h.command('staff', 'calendar_feed.settings', {'detail': 'generic'}, revision=saved['revision'])

        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json['kind'] == 'calendar_feed.settings') as undo:
            undo_button.click()
        assert undo.value.status == 409 and undo.value.json()['error']['code'] == 'STALE_REVISION'
        attempted = undo.value.request.post_data_json
        assert (attempted['target_id'], attempted['expected_revision'], attempted['payload']) == (
            saved['feed_id'], saved['revision'], {'detail': 'event_date'})
        expect(page.get_by_text('This record changed while you were working. Your change was not saved.', exact=True)).to_be_visible()
        expect(shows.get_by_role('radio', name='Generic', exact=True)).to_have_attribute('aria-checked', 'true')
        stored = h.get('staff', '/api/calendar-feed')
        assert all(stored[k] == current[k] for k in ('feed_id', 'revision', 'detail', 'hidden_event_type_ids'))
    finally:
        context.close()


def hold_calendar_reply(page, kind):
    """Commit the real command, then let the test deliver its reply after navigation or another confirmed write."""
    held = []
    page.evaluate("""kind => {
        window.calendarCommitted = false;
        window.calendarSettled = false;
        const saved = e => {if (e.detail.kind === kind) {
            window.removeEventListener('rota-saved', saved);
            setTimeout(() => {window.calendarSettled = true;}, 0);
        }};
        window.addEventListener('rota-saved', saved);
    }""", kind)

    def hold(route):
        if route.request.post_data_json['kind'] != kind or held:
            route.continue_()
            return
        response = route_fetch(route)
        assert response.ok
        held.append((route, response))
        page.evaluate('window.calendarCommitted = true')

    page.route('**/api/commands', hold)

    def release():
        [(route, response)] = held
        route.fulfill(response=response)
        page.wait_for_function('() => window.calendarSettled')  # command callbacks have returned to the event loop

    return release


def reopen_calendar(page, later_visit):
    if later_visit:
        navigate(page, 'requests')
        navigate(page, 'insights/exports')
    else:
        panel = page.locator('#main .subscription')
        panel.evaluate("n => n.dataset.previousPanel = 'true'")
        with page.expect_response(lambda r: r.url.endswith('/api/calendar-feed')):
            page.evaluate("window.dispatchEvent(new Event('rota-recheck'))")
        expect(page.locator('#main .subscription[data-previous-panel]:not([inert])')).to_be_visible()
    expect(page.get_by_role('radiogroup', name='Shows', exact=True)).to_be_visible()


@pytest.mark.parametrize('later_visit', [False, True], ids=['same-visit-redraw', 'later-visit'])
def test_delayed_creation_shows_private_link_only_in_its_own_visit(browser, live_server, h, later_visit):
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        release = hold_calendar_reply(page, 'calendar_feed.create')
        page.get_by_role('button', name='Subscribe in my calendar', exact=True).click()
        page.wait_for_function('() => window.calendarCommitted')
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['active']
        reopen_calendar(page, later_visit)
        link = page.get_by_label('Your private calendar link', exact=True)
        expect(link).to_have_count(0)
        release()
        if later_visit:
            reopen_calendar(page, False)  # a redraw in the new visit must not resurrect the old bearer
            expect(link).to_have_count(0)
            expect(page.locator('.subscription-apps')).to_have_count(0)
        else:
            expect(link).to_be_visible()
            assert page.request.get(link.input_value()).ok
        assert h.get('staff', '/api/calendar-feed')['feed_id'] == saved['feed_id']
    finally:
        context.close()


@pytest.mark.parametrize(('later_visit', 'replace'), [(False, False), (True, False), (False, True)],
                         ids=['same-visit-newer-revision', 'later-visit-newer-revision', 'replacement-link'])
def test_delayed_privacy_reply_preserves_more_recent_status(browser, live_server, h, later_visit, replace):
    feed = h.command('staff', 'calendar_feed.create', {})
    h.command('staff', 'calendar_feed.settings', {'detail': 'event'}, feed['feed_id'], feed['revision'])
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        release = hold_calendar_reply(page, 'calendar_feed.settings')
        page.get_by_role('radio', name='Generic', exact=True).click()
        page.wait_for_function('() => window.calendarCommitted')
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['detail'] == 'generic'
        target = h.command('staff', 'calendar_feed.create', {}) if replace else saved
        current = h.command('staff', 'calendar_feed.settings', {'detail': 'event_date'}, target['feed_id'], target['revision'])
        assert (current['feed_id'] != saved['feed_id']) == replace
        assert (current['revision'] < saved['revision']) == replace
        reopen_calendar(page, later_visit)
        detailed = page.get_by_role('radio', name='Event and date', exact=True)
        expect(detailed).to_have_attribute('aria-checked', 'true')
        path = '**/api/calendar-feed'
        page.route(path, lambda route: route.fulfill(status=500, content_type='application/json',
                   body='{"error":{"code":"READ_FAILED","message":"Cannot load calendar settings."}}'))
        release()
        expect(page.get_by_text('Calendar shows: Generic.', exact=True)).to_have_count(0)
        expect(detailed).to_have_attribute('aria-checked', 'true')
        # Even a fresh panel whose status GET fails keeps the newer status it already read this visit.
        with page.expect_response(lambda r: r.url.endswith('/api/calendar-feed') and r.status == 500):
            reopen_calendar(page, False)
        expect(page.get_by_text('Calendar shows: Generic.', exact=True)).to_have_count(0)
        expect(detailed).to_have_attribute('aria-checked', 'true')
        stored = h.get('staff', '/api/calendar-feed')
        assert (stored['feed_id'], stored['revision'], stored['detail']) == (current['feed_id'], current['revision'], 'event_date')
    finally:
        context.close()


@pytest.mark.parametrize('stale_edit', [True, False], ids=['rejected-revision', 'delayed-newer-status'])
def test_calendar_accepts_only_confirmed_privacy_evidence(browser, live_server, h, stale_edit):
    feed = h.command('staff', 'calendar_feed.create', {})
    h.command('staff', 'calendar_feed.settings', {'detail': 'event'}, feed['feed_id'], feed['revision'])
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        release = hold_calendar_reply(page, 'calendar_feed.settings')
        generic = page.get_by_role('radio', name='Generic', exact=True)
        generic.click()
        page.wait_for_function('() => window.calendarCommitted')
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['detail'] == 'generic'
        reopen_calendar(page, False)
        expect(generic).to_have_attribute('aria-checked', 'true')
        current = h.command('staff', 'calendar_feed.settings', {'detail': 'event_date'}, saved['feed_id'], saved['revision'])
        path = '**/api/calendar-feed'
        held = []

        def status(route):
            if not stale_edit and not held:
                response = route_fetch(route)
                assert response.ok and response.json()['revision'] == current['revision']
                held.append((route, response))
                page.evaluate('window.newerStatusHeld = true')
            else:
                route.fulfill(status=500, content_type='application/json',
                              body='{"error":{"code":"READ_FAILED","message":"Cannot load calendar settings."}}')

        page.route(path, status)
        def failed_read(r):
            return r.url.endswith('/api/calendar-feed') and r.status == 500

        reload_settings = page.get_by_role('button', name='Reload calendar settings')
        detailed = page.get_by_role('radio', name='Event and date', exact=True)
        if stale_edit:
            with page.expect_response(failed_read), page.expect_response(
                    lambda r: r.url.endswith('/api/commands') and r.status == 409) as refused:
                page.get_by_role('radio', name='Event', exact=True).click()
            assert refused.value.json()['error']['details']['current_revision'] == current['revision']
            expect(reload_settings).to_be_visible()
        else:
            page.evaluate("window.dispatchEvent(new Event('rota-recheck'))")
            page.wait_for_function('() => window.newerStatusHeld')
        with page.expect_response(failed_read):
            release()
        if stale_edit:
            expect(reload_settings).to_be_visible()
            expect(generic).to_have_count(0)
        else:
            route, response = held[0]
            route.fulfill(response=response)
            expect(detailed).to_have_attribute('aria-checked', 'true')
        expect(page.get_by_text('Calendar shows: Generic.', exact=True)).to_have_count(0)
        expect(page.get_by_role('button', name='Undo', exact=True)).to_have_count(0)
        if stale_edit:
            page.unroute(path)
            reload_settings.click()
            expect(detailed).to_have_attribute('aria-checked', 'true')
        stored = h.get('staff', '/api/calendar-feed')
        assert (stored['feed_id'], stored['revision'], stored['detail']) == (saved['feed_id'], saved['revision'] + 1, 'event_date')
    finally:
        context.close()


@pytest.mark.parametrize('hold_status', [False, True], ids=['replacement-before-receipt', 'replacement-after-failed-refresh'])
def test_delayed_stop_does_not_report_a_replacement_link_stopped(browser, live_server, h, hold_status):
    first = h.command('staff', 'calendar_feed.create', {})
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        release = hold_calendar_reply(page, 'calendar_feed.revoke')
        page.get_by_role('button', name='More link actions', exact=True).click()
        page.get_by_role('menuitem', name='Stop sharing', exact=True).click()
        page.get_by_role('menuitem', name='Confirm? Stop sharing', exact=True).click()
        page.wait_for_function('() => window.calendarCommitted')
        assert not h.get('staff', '/api/calendar-feed')['active']
        replacement = h.command('staff', 'calendar_feed.create', {})
        assert replacement['feed_id'] != first['feed_id']
        if hold_status:
            held = []

            def status(route):
                if held:
                    route.fulfill(status=500, json={'error': {'code': 'READ_FAILED', 'message': 'Cannot load calendar settings.'}})
                    return
                response = route_fetch(route)
                assert response.ok and response.json()['feed_id'] == replacement['feed_id']
                held.append((route, response))
                page.evaluate('window.replacementHeld = true')

            page.route('**/api/calendar-feed', status)
            page.evaluate("window.dispatchEvent(new Event('rota-recheck'))")
            page.wait_for_function('() => window.replacementHeld')
            with page.expect_response(lambda r: r.url.endswith('/api/calendar-feed') and r.status == 500):
                release()
            expect(page.get_by_role('button', name='Reload calendar settings')).to_be_visible()
            expect(page.get_by_role('button', name='Subscribe in my calendar')).to_have_count(0)
            expect(page.get_by_text('Calendar link stopped.', exact=True)).to_have_count(0)
            route, response = held[0]
            route.fulfill(response=response)
        else:
            reopen_calendar(page, False)
            with page.expect_response(lambda r: r.url.endswith('/api/calendar-feed') and r.ok):
                release()
            reopen_calendar(page, False)
        expect(page.get_by_text('Calendar link stopped.', exact=True)).to_have_count(0)
        expect(page.get_by_role('button', name='More link actions', exact=True)).to_be_visible()
        assert h.get('staff', '/api/calendar-feed')['feed_id'] == replacement['feed_id']
    finally:
        context.close()


def test_subscribe_from_two_inactive_visits_keeps_the_first_installed_link(browser, live_server, h):
    first_context, first = sign_in(browser, live_server, 'staff')
    next_context, other = sign_in(browser, live_server, 'staff')
    try:
        for page in (other, first):
            navigate(page, 'insights/exports')
            expect(page.get_by_role('button', name='Subscribe in my calendar')).to_be_visible()
        first.get_by_role('button', name='Subscribe in my calendar').click()
        link = first.get_by_label('Your private calendar link', exact=True)
        expect(link).to_be_visible()
        installed = h.get('staff', '/api/calendar-feed')
        with other.expect_response(lambda r: r.url.endswith('/api/commands') and r.status == 409) as refused:
            other.get_by_role('button', name='Subscribe in my calendar').click()
        assert refused.value.request.post_data_json['payload'] == {
            'expected_feed_id': None, 'expected_person_id': installed['person_id']}
        expect(other.get_by_role('button', name='More link actions')).to_be_visible()
        expect(other.get_by_label('Your private calendar link')).to_have_count(0)
        assert h.get('staff', '/api/calendar-feed')['feed_id'] == installed['feed_id']
        assert first.request.get(link.input_value()).ok
    finally:
        next_context.close()
        first_context.close()


@pytest.mark.parametrize('discover_before_loss', [False, True], ids=['reload-during-replay', 'status-before-replay'])
def test_undelivered_subscribe_cannot_reverse_a_confirmed_stop(browser, live_server, h, discover_before_loss):
    context, page = sign_in(browser, live_server, 'staff')
    peer_context, peer = sign_in(browser, live_server, 'staff')
    try:
        for tab in (page, peer):
            navigate(tab, 'insights/exports')
            expect(tab.get_by_role('button', name='Subscribe in my calendar')).to_be_visible()
        before = h.get('staff', '/api/calendar-feed')
        held = []
        def hold(route):
            if route.request.post_data_json['kind'] != 'calendar_feed.create':
                return route.continue_()
            held.append(route)
            page.evaluate('n => window.heldSubscribe = n', len(held))

        page.route('**/api/commands', hold)
        page.get_by_role('button', name='Subscribe in my calendar').click()
        page.wait_for_function('() => window.heldSubscribe === 1')
        if not discover_before_loss:
            held[0].abort('failed')
            expect(page.get_by_role('button', name='Reload calendar settings')).to_be_visible()
        with peer.expect_response(lambda r: r.url.endswith('/api/commands') and r.ok) as installed:
            peer.get_by_role('button', name='Subscribe in my calendar').click()
        link = peer.get_by_label('Your private calendar link', exact=True)
        expect(link).to_be_visible()
        path = link.input_value()
        peer_id = installed.value.json()['feed_id']
        if discover_before_loss:
            reopen_calendar(page, False)
            held[0].abort('failed')
        else:
            page.get_by_role('button', name='Reload calendar settings').click()
        expect(page.get_by_role('radio', name='Generic', exact=True)).to_have_attribute('aria-checked', 'true')
        # The landed visit holds other link actions until its in-flight Subscribe settles.
        expect(page.get_by_role('button', name='More link actions')).to_be_disabled()
        peer.get_by_role('button', name='More link actions').click()
        peer.get_by_role('menuitem', name='Stop sharing', exact=True).click()
        with peer.expect_response(lambda r: r.url.endswith('/api/commands') and r.ok) as stop:
            peer.get_by_role('menuitem', name='Confirm? Stop sharing', exact=True).click()
        assert stop.value.request.post_data_json['payload']['expected_feed_id'] == peer_id
        expect(peer.get_by_text('Calendar link stopped.', exact=True)).to_be_visible()
        stopped = h.get('staff', '/api/calendar-feed')
        assert not stopped['active'] and stopped['binding_revision'] > before['binding_revision']
        page.wait_for_function('() => window.heldSubscribe >= 2')
        delayed = held[1]
        assert held[0].request.headers['idempotency-key'] == delayed.request.headers['idempotency-key']
        assert delayed.request.headers['idempotency-key'] != installed.value.request.headers['idempotency-key']
        assert held[0].request.post_data_json == delayed.request.post_data_json
        assert delayed.request.post_data_json['expected_revision'] == before['binding_revision']
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.status == 409) as stale:
            delayed.continue_()
        assert stale.value.json()['error']['code'] == 'STALE_CALENDAR_FEED'
        expect(page.get_by_role('button', name='Subscribe in my calendar')).to_be_visible()
        assert h.get('staff', '/api/calendar-feed') == stopped and peer.request.get(path).status == 404
    finally:
        peer_context.close()
        context.close()


@pytest.mark.parametrize(('action', 'newer'), [('subscribe', False), ('rotate', False), ('stop', False), ('not-applied', False),
                                              ('settings', False), ('undo', False), ('settings', True)])
def test_unknown_calendar_write_waits_for_current_evidence(browser, live_server, h, action, newer):
    if action != 'subscribe':
        h.command('staff', 'calendar_feed.create', {})
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        if action == 'undo':
            page.get_by_role('radio', name='Event and date', exact=True).click()
            expect(page.get_by_text('Calendar shows: Event and date.', exact=True)).to_be_visible()
        before = h.get('staff', '/api/calendar-feed')
        kind = 'calendar_feed.' + {'subscribe': 'create', 'rotate': 'create', 'stop': 'revoke',
                                   'settings': 'settings', 'undo': 'settings', 'not-applied': 'settings'}[action]
        requests, snapshots = [], []
        page.evaluate("""() => {
            window.addEventListener('rota-save-checking', () => window.checkingCalendar = true, {once:true});
            window.addEventListener('rota-save-failed', e => window.calendarFailure = e.detail.code, {once:true});
        }""")

        def write(route):
            if route.request.post_data_json['kind'] != kind:
                return route.continue_()
            requests.append(route)
            if len(requests) == 1:
                page.evaluate('window.calendarWriteHeld = true')
            elif len(requests) > 2:
                route.abort('failed')

        def status(route):
            if snapshots:
                return route.fulfill(status=500, json={'error': {'code': 'READ_FAILED', 'message': 'Cannot confirm settings.'}})
            response = route_fetch(route)
            assert response.ok
            snapshots.append((route, response))
            page.evaluate('window.calendarReadHeld = true')

        page.route('**/api/commands', write)
        if action == 'subscribe':
            page.get_by_role('button', name='Subscribe in my calendar').click()
        elif action in ('rotate', 'stop'):
            words = 'New link' if action == 'rotate' else 'Stop sharing'
            page.get_by_role('button', name='More link actions').click()
            page.get_by_role('menuitem', name=words, exact=True).click()
            page.get_by_role('menuitem', name='Confirm? ' + words, exact=True).click()
        elif action in ('settings', 'not-applied'):
            page.get_by_role('radio', name='Event and date', exact=True).click()
        else:
            page.get_by_role('button', name='Undo', exact=True).click()
        page.wait_for_function('() => window.calendarWriteHeld')
        route = requests[0]
        if newer:
            assert route_fetch(route).ok
        page.route('**/api/calendar-feed', status)
        panel = page.locator('#main .subscription')
        panel.evaluate("n => n.dataset.originalPanel = 'true'")
        page.evaluate("window.dispatchEvent(new Event('rota-recheck'))")
        page.wait_for_function('() => window.calendarReadHeld')
        delayed, reply = snapshots[0]
        assert reply.json()['revision'] == (before['revision'] + 1 if newer else before['revision'])
        if not newer and action != 'not-applied':
            assert route_fetch(route).ok
        current = h.get('staff', '/api/calendar-feed')
        route.abort('failed')
        page.wait_for_function('() => window.checkingCalendar')
        # Keep a replay in flight before advancing past the confirmation window.
        wait_held(page, requests, count=2)
        with page.expect_response(lambda r: r.url.endswith('/api/calendar-feed') and r.status == 500):
            page.clock.set_system_time(page.evaluate('new Date(Date.now() + 181_000).toISOString()'))
            requests[1].abort('failed')
        page.wait_for_function("() => window.calendarFailure === 'SAVE_UNCONFIRMED'")
        assert len(requests) >= 2 and len({r.request.headers['idempotency-key'] for r in requests}) == 1
        reload_settings = page.get_by_role('button', name='Reload calendar settings', exact=True)
        expect(reload_settings).to_be_visible()
        delayed.fulfill(response=reply)
        expect(page.locator('#main .subscription[data-original-panel]:not([inert])')).to_be_visible()
        if not newer:
            expect(reload_settings).to_be_visible()
            expect(page.get_by_role('radio', name='Generic', exact=True)).to_have_count(0)
            expect(page.get_by_role('button', name='Subscribe in my calendar')).to_have_count(0)
            expect(page.get_by_role('button', name='More link actions')).to_have_count(0)
            page.unroute('**/api/calendar-feed')
            reload_settings.click()
        if current['active']:
            expect(page.get_by_role('button', name='More link actions')).to_be_visible()
            label = 'Event and date' if action == 'settings' else 'Generic'
            expect(page.get_by_role('radio', name=label, exact=True)).to_have_attribute('aria-checked', 'true')
        else:
            expect(page.get_by_role('button', name='Subscribe in my calendar')).to_be_visible()
        assert current['active'] == (action != 'stop')
        assert (current['feed_id'] != before['feed_id']) == (action in ('subscribe', 'rotate', 'stop'))
        assert h.get('staff', '/api/calendar-feed')['revision'] == current['revision']
        if action == 'subscribe':
            # This create committed, but every reply was lost and the client retained its operation key.
            page.unroute('**/api/commands', write)
            page.get_by_role('button', name='More link actions').click()
            page.get_by_role('menuitem', name='Stop sharing', exact=True).click()
            page.get_by_role('menuitem', name='Confirm? Stop sharing', exact=True).click()
            expect(page.get_by_text('Calendar link stopped.', exact=True)).to_be_visible()
            stopped = h.get('staff', '/api/calendar-feed')
            assert not stopped['active'] and stopped['binding_revision'] > before['binding_revision']
            with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.ok) as fresh:
                page.get_by_role('button', name='Subscribe in my calendar').click()
            assert fresh.value.request.headers['idempotency-key'] != requests[0].request.headers['idempotency-key']
            assert fresh.value.request.post_data_json['expected_revision'] == stopped['binding_revision']
            link = page.get_by_label('Your private calendar link', exact=True)
            expect(link).to_be_visible()
            active = h.get('staff', '/api/calendar-feed')
            assert active['feed_id'] == fresh.value.json()['feed_id'] != current['feed_id']
            assert active['active'] and page.request.get(link.input_value()).ok
    finally:
        context.close()


def test_an_account_without_a_person_is_not_offered_a_calendar_subscription(browser, live_server, h):
    identity(h, 'unlinked', ['staff'])  # no person: the API refuses a feed (PERSON_REQUIRED)
    context, page = sign_in(browser, live_server, 'unlinked')
    try:
        palette = search_for(page, 'theme')
        expect(palette.get_by_role('option', name=re.compile('mode$'))).to_have_count(1)  # Actions are listed for this account
        palette.get_by_role('combobox').fill('subscribe')
        expect(palette.get_by_role('listbox')).not_to_have_attribute('aria-busy', 'true')
        expect(palette.get_by_role('option', name='Subscribe in my calendar', exact=True)).to_have_count(0)
        page.keyboard.press('Escape')
        expect(palette).to_have_count(0)
        # Schedule tools leaves it out too (issue 2360), beside what it does offer.
        h.publish(h.shift(h.workspace('No person entry'))['workspace'])
        navigate(page, 'schedule')
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        tools = page.get_by_role('menu', name='Schedule tools')
        expect(tools.get_by_role('menuitem', name='Print or export…', exact=True)).to_be_visible()
        expect(tools.get_by_role('menuitem', name='Subscribe in my calendar…', exact=True)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [{'width': 390, 'height': 844}, {'width': 1440, 'height': 1000}], ids=['phone', 'desktop'])
def test_a_subscribed_person_opens_the_calendar_window_on_its_only_control(browser, live_server, h, viewport):
    """Issue 2360: subscribed, with no link on show, the window's only control is the ⋯ button: it opens on that, never
    on Close."""
    me = h.get('staff', '/api/me')['person_id']
    h.publish(h.shift(h.workspace('Subscribed entry'), people=[me])['workspace'])
    h.command('staff', 'calendar_feed.create')
    context, page = sign_in(browser, live_server, 'staff', viewport, phone_notice=True)
    try:
        navigate(page, 'schedule')
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        page.get_by_role('menu', name='Schedule tools').get_by_role('menuitem', name='Subscribe in my calendar…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Calendar subscription', exact=True)
        expect(dialog.get_by_text('Ready to add · No calendar request yet.', exact=True)).to_be_visible()  # no link on show
        expect(dialog.get_by_label('Your private calendar link', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('button', name='More link actions', exact=True)).to_be_focused()
    finally:
        context.close()


def test_a_window_closed_while_subscribing_leaves_the_focus_off_the_page_behind(browser, live_server, h):
    """Issue 2360: the window's Subscribe answers after the window closed: the focus stays put, never on the subscription
    panel of the page behind it (Insights › Exports)."""
    me = h.get('staff', '/api/me')['person_id']
    h.publish(h.shift(h.workspace('Closed window entry'), people=[me])['workspace'])
    context, page = sign_in(browser, live_server, 'staff')
    held = []
    try:
        navigate(page, 'insights/exports')
        behind = page.locator('#main .subscription')
        expect(behind.get_by_role('button', name='Subscribe in my calendar', exact=True)).to_be_visible()
        search_for(page, 'subscribe').get_by_role('option', name='Subscribe in my calendar', exact=True).click()
        dialog = page.get_by_role('dialog', name='Calendar subscription', exact=True)
        expect(dialog.get_by_role('button', name='Subscribe in my calendar', exact=True)).to_be_focused()
        page.route('**/api/commands', lambda route: held.append(route))  # the request waits until the window is closed
        with page.expect_request(lambda r: r.url.endswith('/api/commands')):
            dialog.get_by_role('button', name='Subscribe in my calendar', exact=True).click()
        dialog.get_by_role('button', name='Close dialog', exact=True).click()
        expect(dialog).to_have_count(0)
        assert len(held) == 1 and held[0].request.post_data_json['kind'] == 'calendar_feed.create'
        assert page.evaluate("() => !document.activeElement?.closest('#main .subscription')")
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'):
            held[0].continue_()
        expect(behind.get_by_text('Your new link cannot be shown again. Choose ⋯ › New link to make a fresh one.', exact=True)).to_be_visible()
        page.evaluate('() => new Promise(done => requestAnimationFrame(() => setTimeout(done)))')  # its focus step has run
        assert h.get('staff', '/api/calendar-feed')['active'] is True
        assert page.evaluate("() => !document.activeElement?.closest('#main .subscription')")
    finally:
        context.close()


def test_calendar_link_lost_response_retries_without_disclosing_secret(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'staff')
    lost = []

    def lose_first_create(route):
        if route.request.post_data_json['kind'] == 'calendar_feed.create' and not lost:
            response = route_fetch(route)
            assert response.status == 200
            lost.append(route.request.headers['idempotency-key'])
            route.abort('failed')  # the write committed; only its response was lost
        else:
            route.continue_()

    page.route('**/api/commands', lose_first_create)
    try:
        navigate(page, 'insights/exports')
        create = page.get_by_role('button', name='Subscribe in my calendar', exact=True)
        create.click()  # maintenance: sent again with the same key, it recovers the original committed outcome (one feed)
        expect(page.get_by_text('Your previous link cannot be shown again. Choose ⋯ › New link to replace it.', exact=True)).to_be_visible()
        expect(page.get_by_label('Your private calendar link', exact=True)).to_have_count(0)
        with transaction(h.app.state.engine) as db:
            assert len(list(db.scalars(select(m.CalendarFeed)))) == 1
        # Replacing the link stops the old one: it asks with the same-button confirm.
        page.get_by_role('button', name='More link actions', exact=True).click()
        page.get_by_role('menuitem', name='New link', exact=True).click()
        page.get_by_role('menuitem', name='Confirm? New link', exact=True).click()
        link = page.get_by_label('Your private calendar link', exact=True)
        expect(link).to_have_value(re.compile(r'/calendar/[\w-]+\.ics$'))
        assert page.request.get(link.input_value()).status == 200
        with transaction(h.app.state.engine) as db:
            feeds = list(db.scalars(select(m.CalendarFeed)))
            assert len(feeds) == 2 and sum(not feed.revoked for feed in feeds) == 1
    finally:
        context.close()


def test_setup_guide_lists_what_is_missing_with_a_fix(browser, live_server, h):
    h.configure('people', {'display_name': 'Unranked Newcomer'})
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page,'configuration/setup')
        health = page.locator('.setup-health')
        expect(health).to_contain_text('People without a current rank')
        expect(health).to_contain_text('Unranked Newcomer')
        health.locator('li').filter(has_text='without a current rank').get_by_role('button', name='Show them').click()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'people')
        # Opens People filtered to exactly those people.
        expect(page.locator('.dt-table tbody tr')).to_have_count(1)
        expect(page.locator('.dt-table tbody')).to_contain_text('Unranked Newcomer')
    finally:
        context.close()


def test_add_a_rule_for_this_rota_only(browser, live_server, h):
    from .test_browser import save_dialog
    w = h.shift(h.workspace('Own rules rota'))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_rota(page, w['id'])
        planner_tool(page, 'Rules in this rota')
        page.get_by_role('button', name='Add a rule for this rota', exact=True).click()
        form = page.get_by_role('dialog')
        expect(form.get_by_label('Rule title', exact=True)).to_have_value('Own rules rota · ')
        form.get_by_label('Rule title', exact=True).fill('Own rules rota · rest')
        form.get_by_label('Source or departmental decision', exact=True).fill('Agreed for this period only')
        form.get_by_role('radio', name='Minimum rest', exact=True).check()
        save_dialog(form, 'Propose rule')
        rule = next(p for p in h.get('coordinator', '/api/catalogues')['policies'] if p['name'] == 'Own rules rota · rest')
        assert rule['definition']['workspace_id'] == w['id'] and rule['starts_on'] == w['starts_on']
    finally:
        context.close()


PHONE_CUT_OFF = """() => [...document.querySelectorAll('.topbar *, main *')].filter(e => {
  const r = e.getBoundingClientRect(), s = getComputedStyle(e);
  return r.width && r.height && s.visibility !== 'hidden' && (r.right > innerWidth + 1 || r.left < -1)
    && !e.closest('[class*=scroll],.wk-grid,.month-grid,.dt-table,table,.rule-tabs,.rotation-grid,details:not([open]),.page-planner .view-legend');  // the schedule's key scrolls sideways by design
}).slice(0, 3).map(e => e.tagName + '.' + String(e.className).slice(0, 40) + ' ' + (e.textContent || '').trim().slice(0, 30))"""


@pytest.mark.parametrize('role', ['coordinator', 'staff'])
def test_nothing_is_cut_off_on_a_phone(browser, live_server, h, role):
    me = h.get('staff', '/api/me')['person_id']
    h.publish(h.shift(h.workspace('Phone rota'), people=[me] if me else None)['workspace'])
    h.shift(h.workspace('Phone draft', '2026-10-11', '2026-10-18'), start='2026-10-11T08:00:00+02:00', end='2026-10-11T12:00:00+02:00', people=[])
    pages = {'coordinator': ['overview', 'today', 'planner', 'timeline', 'published', 'people', 'directory', 'rules', 'availability', 'swaps', 'reports', 'data', 'calendar'],
             'staff': ['overview', 'today', 'timeline', 'published', 'availability', 'swaps', 'reports', 'calendar']}[role]
    context, page = sign_in(browser, live_server, role)
    try:
        page.set_viewport_size({'width': 375, 'height': 812})
        cut = {}
        for view in pages:
            navigate(page, view)
            page.wait_for_timeout(500)
            found = page.evaluate(PHONE_CUT_OFF)
            if found:
                cut[view] = found
        assert not cut, cut
    finally:
        context.close()


def test_leaving_the_planner_quickly_keeps_the_new_pages_top_bar(browser, live_server, h):
    h.shift(h.workspace('Race rota'))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.set_viewport_size({'width': 390, 'height': 844})
        # Straight to the planner and away again before its data arrives.
        page.evaluate("location.hash='planner'; setTimeout(() => location.hash = 'overview', 0)")
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        page.wait_for_timeout(1500)
        expect(page.locator('.topbar .planner-bar')).to_have_count(0)
        expect(page.locator('.topbar h1')).to_contain_text('Good')
    finally:
        context.close()


def test_messages_about_a_page_clear_when_you_leave_it(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        # A plain message, then a message that offers Undo.
        page.evaluate("""() => { const tray = document.querySelector('#toast-tray') || document.body.appendChild(Object.assign(document.createElement('div'), {id: 'toast-tray'}));
          tray.append(Object.assign(document.createElement('div'), {className: 'toast success', textContent: 'Saved on rules'}));
          tray.append(Object.assign(document.createElement('div'), {className: 'toast success with-action', textContent: 'Undo me'})); }""")
        navigate(page,'home')
        expect(page.locator('.toast', has_text='Saved on rules')).to_have_count(0)
        expect(page.locator('.toast', has_text='Undo me')).to_have_count(1)
    finally:
        context.close()


def test_empty_calendar_week_offers_the_next_scheduled_day(browser, live_server, h):
    """The schedule is one continuous timeline: the Year view shows where the next published day is and opens its week."""
    h.publish(h.shift(h.workspace('Later rota', '2026-11-29', '2026-12-06'), start='2026-12-01T08:00:00+02:00', end='2026-12-01T12:00:00+02:00')['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'schedule/week/2026-11-15?edit=none')
        expect(page.get_by_text('No sessions', exact=False).first).to_be_visible()
        navigate(page, 'schedule/year/2026-11-15?edit=none')
        day = page.locator('.sd-yday[aria-label^="1 Dec 2026:"]')
        expect(day).to_have_attribute('aria-label', re.compile('Later rota, published, 1 session'))
        expect(page.locator('.sd-yday[aria-label^="15 Nov 2026:"]')).to_have_attribute('aria-label', re.compile('not planned'))
        day.click()
        page.locator('.sd-panel').get_by_role('button', name='Open in Week').click()
        expect(page).to_have_url(re.compile('#schedule/week/2026-12-01'))
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', 'Week view')
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [{'width': 1440, 'height': 900}, {'width': 390, 'height': 844}], ids=['desktop', 'phone'])
def test_calendar_subscription_initial_state_explains_what_it_does_and_shares(browser, live_server, h, viewport):
    """W-14: before subscribing, Calendar subscription explains in plain English what Subscribe creates and shares."""
    context, page = sign_in(browser, live_server, 'staff', viewport, phone_notice=True)
    try:
        navigate(page, 'schedule')
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        page.get_by_role('menu', name='Schedule tools').get_by_role('menuitem', name='Subscribe in my calendar…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Calendar subscription', exact=True)
        expect(dialog.get_by_role('button', name='Subscribe in my calendar', exact=True)).to_be_visible()
        expect(dialog).to_contain_text('Creates a private read-only calendar link with your published duties and events.')
        expect(dialog).to_contain_text('Your calendar app updates it automatically; you can replace or stop the link at any time.')
        assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')
        dialog.get_by_role('button', name='Close dialog', exact=True).click()
        expect(dialog).to_have_count(0)
        if viewport['width'] >= 1024:
            navigate(page, 'insights/exports')
            panel = page.locator('#main .subscription')
            expect(panel).to_contain_text('Creates a private read-only calendar link with your published duties and events.')
            assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')
    finally:
        context.close()
