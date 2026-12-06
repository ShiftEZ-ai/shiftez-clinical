"""Live audit findings LIVE-50…57 (full audit, 24 Oct 2026): one focused check each. LIVE-55 ("was rejected" in the
inbox) is worded by the worker (apps/worker/main.py) and is checked there."""
import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api.db import transaction
from apps.api.models import CalendarFeed

from .governance_support import identity
from .test_browser import browser, live_server, sign_in, navigate, fill_sign_in  # noqa: F401
from .test_browser import reconnect, whole_list
from .test_browser_requests import PHONE, day, leave, published, new_request, rows
from .test_identity_person_link import link as link_person

pytestmark = pytest.mark.browser


def sign_out_and_in(page, username):
    page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
    page.get_by_role('menuitem', name='Sign out', exact=True).click()
    expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
    kept = page.evaluate("Object.keys(localStorage).filter(k => k.startsWith('rota.') && k !== 'rota.account')")
    another = page.get_by_role('button', name='Use another account', exact=True)
    if another.count():
        another.click()
    fill_sign_in(page, username)
    expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible(timeout=20000)
    return kept


def test_live_50_the_next_account_never_inherits_the_remembered_week(browser, live_server, h):
    published(h)
    far = '2027-06-06'
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f'schedule/week/{far}')
        page.evaluate("localStorage.setItem('rota.board.view', JSON.stringify({months: 3}))")  # an unscoped layout key
        kept = sign_out_and_in(page, 'staff')
        assert kept == [], kept  # sign-out leaves nothing of the first account on this device
        assert far not in page.url
        navigate(page, 'schedule')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        assert far not in page.url, page.url
    finally:
        context.close()


def test_live_51_swap_offer_names_no_colleague_and_closes_the_day_before(browser, live_server, h):
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    published(h, days=2)  # the staff duty is day() 08:00
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        expect(dialog.get_by_label('Swap with', exact=True)).to_have_value('')  # one colleague, still chosen by hand
        # The shared date-and-time field: dateValue (date_picker.dateTimeInput) is the local ISO the request sends.
        assert dialog.locator('input[name="Offer open until"]').evaluate(
            "async i => (await window.importBundle('date_picker.js')).dateValue(i)") == f'{day(-1)}T08:00'
        dialog.get_by_label('Message to them', exact=True).fill('Could we swap?')
        dialog.get_by_role('button', name='Send offer', exact=True).click()
        assert h.get('staff', '/api/requests/all?type=swap')['items'] == []  # refused until a colleague is chosen
        dialog.get_by_label('Swap with', exact=True).select_option(h.seed['people'][1])
        dialog.get_by_role('button', name='Send offer', exact=True).click()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()


def test_live_52_add_to_calendar_stays_and_toggles_the_subscription(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE)
    try:
        navigate(page, 'home')
        add = page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True)
        add.click()
        panel = page.locator('#main .subscription')
        expect(panel.get_by_role('heading', name='Calendar subscription', exact=True)).to_be_visible()
        expect(add).to_be_visible()
        expect(add).to_have_attribute('aria-expanded', 'true')
        expect(panel).not_to_contain_text('The link is private to you')  # no helper paragraph
        panel.get_by_role('button', name='Subscribe in my calendar', exact=True).click()
        ready = panel.get_by_text('Ready to add · No calendar request yet.', exact=True)
        expect(ready).to_be_visible()
        panel.get_by_label('Your private calendar link', exact=True).evaluate("i => { window.originalFeed = i.value; }")
        fetch_original = "() => fetch(window.originalFeed, {cache:'no-store'}).then(r => r.status).catch(() => 0)"
        add.click()
        expect(panel).to_have_count(0)
        expect(add).to_have_attribute('aria-expanded', 'false')
        add.click()
        expect(ready).to_be_visible()

        assert page.evaluate(fetch_original) == 200
        add.click()
        add.click()
        fetched = re.compile(r'^Fetched by a calendar app · last \d{1,2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}\.$')
        expect(panel.get_by_text(fetched)).to_be_visible()

        panel.get_by_role('button', name='More link actions', exact=True).click()
        page.get_by_role('menuitem', name='New link', exact=True).click()
        page.get_by_role('menuitem', name='Confirm? New link', exact=True).click()
        expect(ready).to_be_visible()
        add.click()
        add.click()
        expect(ready).to_be_visible()

        assert page.evaluate(fetch_original) == 404
        add.click()
        add.click()
        expect(ready).to_be_visible()
    finally:
        context.close()


def hold_calendar_reply(page, path, click):
    """Hold a real server response before the product resumes its read or command."""
    page.evaluate("""path => {
        const fetchNow = window.fetch;
        window.fetch = async (...args) => {
            const response = await fetchNow(...args);
            if (args[0] === path && (path !== '/api/commands' || JSON.parse(args[1].body).kind === 'calendar_feed.create')) {
                window.fetch = fetchNow;
                await new Promise(resolve => { window.releaseHomeFeed = resolve; });
            }
            return response;
        };
    }""", path)
    click()
    page.wait_for_function("() => typeof window.releaseHomeFeed === 'function'")


def redraw_home(page, add):
    add.evaluate("button => { window.previousCalendarButton = button; }")
    reconnect(page)
    page.wait_for_function("() => !window.previousCalendarButton.isConnected")
    expect(add).to_be_visible()


def foreground_refresh(page, view):
    # Unlike a background pulse, the foreground recheck also runs with a menu open or a save awaiting confirmation.
    # Its redraw either replaces #main (app.ts shell) or replaces #main's body in place (Schedule keep=true) and
    # marks #main loaded once drawn. The render's performance measure cannot show it: the context's installed clock
    # (new_context) fakes `performance`, whose entry lists stay empty.
    page.evaluate("""() => {
        window.mainBeforeRefresh = document.querySelector('#main');
        window.mainChildBeforeRefresh = window.mainBeforeRefresh?.firstElementChild || null;
        dispatchEvent(new Event('rota-recheck'));
    }""")
    page.wait_for_function("""view => {
        const main = document.querySelector('#main');
        const replaced = main !== window.mainBeforeRefresh
            || (window.mainChildBeforeRefresh && !window.mainChildBeforeRefresh.isConnected);
        return Boolean(replaced) && main?.getAttribute('data-loaded-view') === view;
    }""", arg=view)


def feed_rows(h):
    with transaction(h.app.state.engine) as db:
        return dict(db.execute(select(CalendarFeed.id, CalendarFeed.revoked).where(
            CalendarFeed.identity_id == h.seed['identities']['staff'],
            CalendarFeed.department_id == h.seed['department_id'])).all())


@pytest.fixture
def private_feed_browser(browser, monkeypatch):
    # These tests create a bearer link. Keep its DOM and command response out of retained diagnostics.
    monkeypatch.setattr(browser, 'trace_folder', None)
    monkeypatch.setattr(browser, 'screenshot_folder', None)
    return browser


def test_home_calendar_survives_refresh_before_and_after_the_read(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True, color_scheme='dark')
    creates = []
    page.on('request', lambda r: creates.append(1) if r.method == 'POST' and r.url.endswith('/api/commands')
            and r.post_data_json.get('kind') == 'calendar_feed.create' else None)
    try:
        add = page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True)
        hold_calendar_reply(page, '/api/calendar-feed', add.click)
        redraw_home(page, add)
        page.evaluate("window.releaseHomeFeed()")
        panel = page.locator('#main .subscription')
        create = panel.get_by_role('button', name='Subscribe in my calendar', exact=True)
        expect(create).to_be_visible()
        expect(add).to_have_attribute('aria-expanded', 'true')
        create.focus()
        redraw_home(page, add)
        expect(panel).to_have_count(1)
        expect(create).to_be_focused()
        assert h.get('staff', '/api/calendar-feed')['active'] is False
        create.click()
        # Only a boolean leaves the page. Locator diagnostics can serialize an input's value.
        page.wait_for_function("() => !!document.querySelector('#main .subscription input[data-private]')?.value")
        assert len(creates) == 1
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['active'] is True and feed_rows(h) == {saved['feed_id']: False}
        h.command('staff', 'calendar_feed.revoke', {})
        redraw_home(page, add)
        expect(create).to_be_visible()
        assert page.evaluate("!document.querySelector('#main .subscription input[data-private], #main .subscription-apps a')")
        add.click()
        assert panel.count() == 0
        assert add.get_attribute('aria-expanded') == 'false'
        expect(add).to_be_focused()
    finally:
        context.close()


@pytest.mark.parametrize('boundary', ['navigation', 'person binding'])
def test_home_calendar_discards_a_late_reply_from_a_previous_visit(browser, live_server, h, boundary):
    published(h)
    context, page = sign_in(browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        main = page.locator('#main')
        hero = main.locator('.home-hero')
        add = main.get_by_role('button', name='Add to calendar', exact=True)
        expect(hero).to_be_visible()
        hold_calendar_reply(page, '/api/calendar-feed', add.click)
        if boundary == 'navigation':
            navigate(page, 'requests')
            navigate(page, 'home')
        else:
            account = h.seed['identities']['staff']
            link_person(h, account, None)
            reconnect(page)
            expect(main.locator('.home-unlinked')).to_be_visible()
            expect(add).to_have_count(0)
            link_person(h, account, h.seed['people'][0])
            reconnect(page)
        expect(hero).to_be_visible()
        expect(add).to_have_count(1)
        page.evaluate("async () => { window.releaseHomeFeed(); await new Promise(requestAnimationFrame); }")
        expect(page.locator('#main .subscription')).to_have_count(0)
        expect(add).to_have_attribute('aria-expanded', 'false')
        add.click()
        expect(page.get_by_role('button', name='Subscribe in my calendar', exact=True)).to_be_visible()
        assert h.get('staff', '/api/calendar-feed')['active'] is False
    finally:
        context.close()


def test_home_calendar_does_not_show_a_previous_visits_create_reply(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        add = page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True)
        add.click()
        hold_calendar_reply(page, '/api/commands', page.get_by_role('button', name='Subscribe in my calendar').click)
        navigate(page, 'requests')
        navigate(page, 'home')
        add.click()
        more = page.get_by_role('button', name='More link actions', exact=True)
        expect(more).to_be_visible()  # the server committed, but the previous visit still holds the one-time reply
        page.evaluate("""() => {
            addEventListener('rota-saved', e => {
                if (e.detail.kind === 'calendar_feed.create') requestAnimationFrame(() => { window.feedSaved = true; });
            });
            window.releaseHomeFeed();
        }""")
        page.wait_for_function('() => window.feedSaved === true')
        expect(page.get_by_text(LATE_LINK, exact=True)).to_be_visible()  # the open panel stops saying "Ready to add"
        add.click()
        add.click()
        expect(more).to_be_visible()
        expect(page.get_by_text(LATE_LINK, exact=True)).to_be_visible()
        assert page.evaluate("!document.querySelector('#main .subscription input[data-private]')")
        assert h.get('staff', '/api/calendar-feed')['active'] is True
    finally:
        context.close()


LATE_LINK = 'Your new link cannot be shown again. Choose ⋯ › New link to make a fresh one.'


def test_home_calendar_says_a_link_made_after_leaving_cannot_be_shown(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        add = page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True)
        add.click()
        hold_calendar_reply(page, '/api/commands', page.get_by_role('button', name='Subscribe in my calendar').click)
        navigate(page, 'requests')
        page.evaluate("""() => {
            addEventListener('rota-saved', e => {
                if (e.detail.kind === 'calendar_feed.create') requestAnimationFrame(() => { window.feedSaved = true; });
            });
            window.releaseHomeFeed();
        }""")
        page.wait_for_function('() => window.feedSaved === true')
        navigate(page, 'home')
        add.click()
        expect(page.get_by_text(LATE_LINK, exact=True)).to_be_visible()
        expect(page.get_by_text('Ready to add · No calendar request yet.', exact=True)).to_have_count(0)
        assert page.evaluate("!document.querySelector('#main .subscription input[data-private]')")
        expect(page.get_by_role('button', name='More link actions', exact=True)).to_be_visible()
    finally:
        context.close()


def test_home_calendar_says_a_saved_subscribe_whose_reply_failed_cannot_be_shown(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        add = page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True)
        add.click()
        # The server saves the Subscribe; its reply is lost to a server fault, so the page never learns the link.
        page.evaluate("""() => {
            const fetchNow = window.fetch;
            window.fetch = async (...args) => {
                const response = await fetchNow(...args);
                if (args[0] === '/api/commands' && JSON.parse(args[1].body).kind === 'calendar_feed.create') {
                    window.fetch = fetchNow;
                    return new Response(JSON.stringify({error: {code: 'INTERNAL_ERROR', message: 'Reply lost'}}),
                        {status: 500, headers: {'content-type': 'application/json'}});
                }
                return response;
            };
        }""")
        page.get_by_role('button', name='Subscribe in my calendar').click()
        expect(page.get_by_text(LATE_LINK, exact=True)).to_be_visible()
        expect(page.get_by_text('Ready to add · No calendar request yet.', exact=True)).to_have_count(0)
        assert page.evaluate("!document.querySelector('#main .subscription input[data-private]')")
        assert h.get('staff', '/api/calendar-feed')['active'] is True
    finally:
        context.close()


def test_home_calendar_refresh_observes_another_clients_create(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        add = page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True)
        add.click()
        panel = page.locator('#main .subscription')
        create = panel.get_by_role('button', name='Subscribe in my calendar', exact=True)
        create.evaluate("""b => {
            window.oldSubscribe = b;
            window.feedWrites = 0;
            addEventListener('rota-saving', e => { if (e.detail.kind.startsWith('calendar_feed.')) window.feedWrites++; });
        }""")
        hold_calendar_reply(page, '/api/calendar-feed', lambda: foreground_refresh(page, 'home'))
        h.command('staff', 'calendar_feed.create', {})
        saved = h.get('staff', '/api/calendar-feed')
        redraw_home(page, add)
        more = panel.get_by_role('button', name='More link actions')
        expect(more).to_be_visible()
        page.evaluate("async () => { window.releaseHomeFeed(); await new Promise(requestAnimationFrame); }")
        expect(create).to_have_count(0)
        page.evaluate("window.oldSubscribe.click()")
        page.wait_for_function("() => !window.oldSubscribe.disabled")
        assert page.evaluate("window.feedWrites") == 0
        assert page.evaluate("!document.querySelector('#main .subscription input[data-private]')")
        assert feed_rows(h) == {saved['feed_id']: False}
        more.click()
        page.get_by_role('menuitem', name='Stop sharing', exact=True).click()
        confirm = page.get_by_role('menuitem', name='Confirm? Stop sharing', exact=True)
        expect(confirm).to_be_focused()
        h.command('staff', 'calendar_feed.create', {})
        replacement = h.get('staff', '/api/calendar-feed')
        foreground_refresh(page, 'home')
        expect(confirm).to_have_count(0)
        more.click()
        expect(page.get_by_role('menuitem', name='Stop sharing', exact=True)).to_be_visible()
        assert feed_rows(h) == {saved['feed_id']: True, replacement['feed_id']: False}
    finally:
        context.close()


def test_exports_discards_a_create_reply_across_unlink_and_relink(private_feed_browser, live_server, h):
    context, page = sign_in(private_feed_browser, live_server, 'staff')
    try:
        navigate(page, 'insights/exports')
        panel = page.locator('#main .subscription')
        hold_calendar_reply(page, '/api/commands', panel.get_by_role('button', name='Subscribe in my calendar').click)
        account = h.seed['identities']['staff']
        link_person(h, account, None)
        foreground_refresh(page, 'insights')
        expect(panel).to_have_count(0)
        link_person(h, account, h.seed['people'][0])
        foreground_refresh(page, 'insights')
        expect(panel.get_by_role('button', name='More link actions')).to_be_visible()
        page.evaluate("""() => {
            window.sawPrivateField = false;
            new MutationObserver(records => {
                if (records.some(r => [...r.addedNodes].some(n => n.nodeType === 1 &&
                    (n.matches('input[data-private]') || n.querySelector('input[data-private]'))))) window.sawPrivateField = true;
            }).observe(document.body, {childList:true, subtree:true});
            addEventListener('rota-saved', e => {
                if (e.detail.kind === 'calendar_feed.create') window.feedSaved = true;
            });
            window.releaseHomeFeed();
        }""")
        page.wait_for_function('() => window.feedSaved === true')
        foreground_refresh(page, 'insights')
        expect(panel.get_by_role('button', name='More link actions')).to_be_visible()
        assert page.evaluate('window.sawPrivateField') is False
        assert page.evaluate("!document.querySelector('#main .subscription input[data-private], #main .subscription-apps a')")
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['active'] is True and feed_rows(h) == {saved['feed_id']: False}
    finally:
        context.close()


def test_subscription_dialog_discards_a_create_reply_across_unlink_and_relink(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff')
    try:
        navigate(page, 'schedule')
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        page.get_by_role('menu', name='Schedule tools').get_by_role('menuitem', name='Subscribe in my calendar…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Calendar subscription', exact=True)
        hold_calendar_reply(page, '/api/commands', dialog.get_by_role('button', name='Subscribe in my calendar', exact=True).click)
        account = h.seed['identities']['staff']
        link_person(h, account, None)
        foreground_refresh(page, 'schedule')
        expect(dialog).to_have_count(0)
        link_person(h, account, h.seed['people'][0])
        foreground_refresh(page, 'schedule')
        page.evaluate("""() => {
            window.sawPrivateField = false;
            new MutationObserver(records => {
                if (records.some(r => [...r.addedNodes].some(n => n.nodeType === 1 &&
                    (n.matches('input[data-private]') || n.querySelector('input[data-private]'))))) window.sawPrivateField = true;
            }).observe(document.body, {childList:true, subtree:true});
            addEventListener('rota-saved', e => {
                if (e.detail.kind === 'calendar_feed.create') window.feedSaved = true;
            });
            window.releaseHomeFeed();
        }""")
        page.wait_for_function('() => window.feedSaved === true')
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        page.get_by_role('menu', name='Schedule tools').get_by_role('menuitem', name='Subscribe in my calendar…', exact=True).click()
        expect(dialog.get_by_text(LATE_LINK, exact=True)).to_be_visible()
        assert page.evaluate('window.sawPrivateField') is False
        assert page.evaluate("!document.querySelector('dialog .subscription input[data-private], dialog .subscription-apps a')")
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['active'] is True and feed_rows(h) == {saved['feed_id']: False}
    finally:
        context.close()


def test_home_calendar_holds_stop_while_a_committed_create_awaits_its_reply(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    revokes = []
    page.on('request', lambda r: revokes.append(1) if r.method == 'POST' and r.url.endswith('/api/commands')
            and r.post_data_json.get('kind') == 'calendar_feed.revoke' else None)
    try:
        add = page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True)
        add.click()
        hold_calendar_reply(page, '/api/commands', page.get_by_role('button', name='Subscribe in my calendar').click)
        add.click()
        add.click()  # reopened: its read shows the committed row while the create's reply is still held
        more = page.get_by_role('button', name='More link actions', exact=True)
        expect(more).to_be_disabled()
        more.click(force=True)
        expect(page.get_by_role('menuitem', name='Stop sharing', exact=True)).to_have_count(0)
        page.evaluate("window.releaseHomeFeed()")
        expect(more).to_be_enabled()
        assert revokes == []
        saved = h.get('staff', '/api/calendar-feed')
        assert saved['active'] is True and feed_rows(h) == {saved['feed_id']: False}
        more.click()
        page.get_by_role('menuitem', name='Stop sharing', exact=True).click()
        page.get_by_role('menuitem', name='Confirm? Stop sharing', exact=True).click()
        expect(page.get_by_role('button', name='Subscribe in my calendar', exact=True)).to_be_visible()
        assert len(revokes) == 1 and feed_rows(h) == {saved['feed_id']: True}
    finally:
        context.close()


def test_home_calendar_ends_the_visit_when_its_own_read_sees_an_unlink(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        main = page.locator('#main')
        hero = main.locator('.home-hero')
        add = main.get_by_role('button', name='Add to calendar', exact=True)
        panel = main.locator('.subscription')
        expect(hero).to_be_visible()
        expect(add).to_have_count(1)
        add.click()
        panel.get_by_role('button', name='Subscribe in my calendar', exact=True).click()
        page.wait_for_function("() => !!document.querySelector('#main .subscription input[data-private]')?.value")
        # Keep the account snapshot linked so the feed read has to discover the unlink itself.
        account = page.evaluate("fetch('/api/me', {cache:'no-store'}).then(r => r.json())")
        page.route('**/api/me', lambda route: route.fulfill(json=account))
        expect(add).to_have_attribute('aria-expanded', 'true')
        add.click()
        expect(panel).to_have_count(0)
        expect(add).to_have_attribute('aria-expanded', 'false')
        staff = h.seed['identities']['staff']
        link_person(h, staff, None)
        # The refused duty read leaves the disclosure in Coming up while the account snapshot is still linked.
        foreground_refresh(page, 'home')
        coming_up = main.get_by_role('region', name='Coming up', exact=True)
        expect(coming_up.get_by_text('Not available for your role.', exact=True)).to_be_visible()
        expect(add).to_have_count(1)
        with page.expect_response(lambda r: r.request.method == 'GET' and r.url.endswith('/api/calendar-feed')) as read:
            add.click()
        reply = read.value
        assert reply.status == 200  # Status reads report the lost binding in the body.
        state = reply.json()
        assert state['linked'] is False and state['person_id'] is None
        expect(panel).to_have_count(0)
        expect(add).to_have_attribute('aria-expanded', 'false')
        link_person(h, staff, h.seed['people'][0])
        page.unroute('**/api/me')
        foreground_refresh(page, 'home')
        expect(hero).to_be_visible()
        expect(add).to_have_count(1)
        absent = "!document.querySelector('#main .subscription input[data-private], #main .subscription-apps a')"
        assert page.evaluate(absent)
        add.click()
        expect(panel.get_by_role('button', name='More link actions', exact=True)).to_be_visible()
        assert page.evaluate(absent)
        assert h.get('staff', '/api/calendar-feed')['active'] is True
    finally:
        context.close()


def test_home_calendar_says_a_saved_subscribe_whose_retry_was_refused_cannot_be_shown(private_feed_browser, live_server, h):
    published(h)
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True).click()
        # The server saves the Subscribe but its answer is lost; the retry is refused and its receipt cannot be read.
        page.evaluate("""() => {
            const fetchNow = window.fetch;
            let step = 0;
            window.fetch = async (...args) => {
                const [path, init] = args;
                if (path === '/api/commands' && JSON.parse(init.body).kind === 'calendar_feed.create') {
                    step += 1;
                    if (step === 1) { await fetchNow(...args); throw new TypeError('Failed to fetch'); }
                    return new Response(JSON.stringify({error: {code: 'STALE_REVISION', message: 'Changed meanwhile'}}),
                        {status: 409, headers: {'content-type': 'application/json'}});
                }
                if (step === 2 && typeof path === 'string' && path.startsWith('/api/commands/')) {
                    window.fetch = fetchNow;
                    throw new TypeError('Failed to fetch');
                }
                return fetchNow(...args);
            };
        }""")
        page.get_by_role('button', name='Subscribe in my calendar').click()
        expect(page.get_by_text(LATE_LINK, exact=True)).to_be_visible(timeout=15000)
        expect(page.get_by_text('Ready to add · No calendar request yet.', exact=True)).to_have_count(0)
        assert page.evaluate("!document.querySelector('#main .subscription input[data-private]')")
        assert h.get('staff', '/api/calendar-feed')['active'] is True
    finally:
        context.close()


def test_calendar_unsure_subscribe_never_reaches_the_next_account(private_feed_browser, live_server, h):
    published(h, days=2)  # the second person's duty keeps Add to calendar on the next account's Home
    # The next account has its own working link, never fetched yet: its panel must say so.
    link_person(h, h.seed['identities']['coordinator'], h.seed['people'][1])
    h.command('coordinator', 'calendar_feed.create', {})
    context, page = sign_in(private_feed_browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True).click()
        # Staff's Subscribe is saved, but its reply fails only after the account changed on this page.
        page.evaluate("""() => {
            const fetchNow = window.fetch;
            window.fetch = async (...args) => {
                const response = await fetchNow(...args);
                if (args[0] === '/api/commands' && JSON.parse(args[1].body).kind === 'calendar_feed.create') {
                    window.fetch = fetchNow;
                    await new Promise(resolve => { window.releaseHomeFeed = resolve; });
                    return new Response(JSON.stringify({error: {code: 'INTERNAL_ERROR', message: 'Reply lost'}}),
                        {status: 500, headers: {'content-type': 'application/json'}});
                }
                return response;
            };
        }""")
        page.get_by_role('button', name='Subscribe in my calendar').click()
        page.wait_for_function("() => typeof window.releaseHomeFeed === 'function'")
        page.evaluate("() => { window.releaseLostReply = window.releaseHomeFeed; }")
        sign_out_and_in(page, 'coordinator')
        page.evaluate("async () => { window.releaseLostReply(); await new Promise(requestAnimationFrame); }")
        page.locator('#main').get_by_role('button', name='Add to calendar', exact=True).click()
        expect(page.get_by_text('Ready to add · No calendar request yet.', exact=True)).to_be_visible()
        expect(page.get_by_text(LATE_LINK, exact=True)).to_have_count(0)
    finally:
        context.close()


def test_live_53_coming_up_lists_more_duties_with_whole_names(browser, live_server, h):
    w = h.workspace('Coming up rota', day(), day(7))
    for n in range(6):
        w = h.shift(w, f'{day(n)}T08:00:00+03:00', f'{day(n)}T12:00:00+03:00', people=[h.seed['people'][0]])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 1368, 'height': 900})
    try:
        navigate(page, 'home')
        items = page.locator('#main .home-duty-list li')
        expect(items).to_have_count(5)  # the hero is the first; the five after it, not three
        expect(items.locator('.truncate')).to_have_count(0)
        clipped = items.locator('.home-clinic').evaluate_all('els => els.filter(e => e.scrollWidth > e.clientWidth + 1).length')
        assert clipped == 0
    finally:
        context.close()


def test_live_54_phone_schedule_toolbar_has_no_lone_view_settings_row(browser, live_server, h):
    published(h, days=2)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        navigate(page, 'schedule')
        bar = page.locator('#main .planner-toolbar')
        saved = bar.locator('.dt-saved').bounding_box()
        settings = bar.locator('.dt-glyph').bounding_box()
        assert saved and settings
        assert abs((saved['y'] + saved['height'] / 2) - (settings['y'] + settings['height'] / 2)) < 4, (saved, settings)
    finally:
        context.close()


def test_live_56_self_approval_actions_stay_in_their_table(browser, live_server, h):
    actions = [a['key'] for a in h.get('admin', '/api/self-approval')['actions']]
    h.command('admin', 'self_approval.grant', {'role': 'admin', 'actions': actions, 'starts_on': '2020-01-01',
                                               'reason': 'Too few approvers this quarter'})
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'access/routes')
        table = page.locator('[data-table="self-approval"]')
        cell = table.locator('td[data-col="actions"]').first
        expect(cell.locator('.pill-more')).to_have_text(re.compile(r'^\+\d+$'))
        scroll = table.locator('.table-scroll').first
        assert scroll.evaluate('s => s.scrollWidth <= s.clientWidth + 1')
    finally:
        context.close()


def test_live_57_decline_dialog_guards_and_closes_once_saved(browser, live_server, h):
    leave(h)
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'requests')
        whole_list(page)  # the whole list, not the decider's Waiting for you
        rows(page).first.get_by_role('button', name='Decline', exact=True).click()
        dialog = page.get_by_role('dialog').filter(has=page.get_by_label('Reason', exact=True))
        dialog.get_by_label('Reason', exact=True).fill('No cover that day')
        page.keyboard.press('Escape')
        page.keyboard.press('Escape')  # a repeated Escape: the browser may close a modal by itself
        expect(dialog.get_by_text('Not saved.', exact=False)).to_be_visible()
        dialog.get_by_role('button', name='Keep editing', exact=True).click()
        page.mouse.click(4, 4)  # the backdrop
        expect(dialog.get_by_text('Not saved.', exact=False)).to_be_visible()
        dialog.get_by_role('button', name='Keep editing', exact=True).click()
        held = []
        page.route('**/api/requests/all*', lambda route: held.append(route))
        dialog.get_by_role('button', name='Decline', exact=True).click()
        expect(dialog).to_have_count(0)  # closed while the list still reloads behind it
        for route in held:
            route.continue_()
        page.unroute('**/api/requests/all*')
    finally:
        context.close()
