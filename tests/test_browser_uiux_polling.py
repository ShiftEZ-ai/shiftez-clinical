"""Inbox background checks keep unchanged UI stable and notice equal-count changes."""
import re
import time
import uuid
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import route_fetch, browser, live_server, sign_in, navigate, fill_sign_in, reconnect, wait_until, wait_held, expect_loaded  # noqa: F401
from .test_browser_uiux_sessions import switch_account

pytestmark = pytest.mark.browser


def notification(db, h, recipient, title):
    event = m.Outbox(department_id=h.seed['department_id'], event_key=str(uuid.uuid4()),
                     kind='announcement', payload={}, state='available_in_app', next_attempt_at=m.now())
    db.add(event)
    db.flush()
    item = m.Notification(outbox_id=event.id, identity_id=recipient, title=title, message='Fictional polling check')
    db.add(item)
    db.flush()
    return item.id


def test_idle_inbox_preserves_ui_and_receives_changed_payload_with_same_unread_count(browser, live_server, h):
    recipient = h.get('coordinator', '/api/me')['identity_id']
    with transaction(h.app.state.engine, write=True) as db:
        original = notification(db, h, recipient, 'Original polling notice')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        # Sign-in can already have received the first pulse. A heartbeat on the real stream
        # comes after that pulse and starts a fresh live window regardless of startup timing.
        cdp = context.new_cdp_session(page)
        cdp.send('Network.enable')
        pinged = []
        cdp.on('Network.eventSourceMessageReceived', lambda event: pinged.append(event) if event['eventName'] == 'ping' else None)
        reading = set()

        def started(request):
            path = urlsplit(request.url).path
            if request.method == 'GET' and path.startswith('/api/') and path != '/api/events':
                reading.add(request)

        page.on('request', started)
        page.on('requestfinished', lambda request: reading.discard(request))
        page.on('requestfailed', lambda request: reading.discard(request))
        navigate(page, 'inbox')
        wait_until(page, lambda: pinged and not reading, 'Live stream heartbeat or inbox reads did not settle')
        cdp.detach()
        expect(page.get_by_text('Original polling notice', exact=True)).to_be_visible()

        # With the stream live, two idle timer ticks must not repeatedly fetch or replace the inbox.
        original_node = page.locator('.note-item').first.element_handle()
        reads = []
        page.on('request', lambda request: reads.append(urlsplit(request.url).path) if request.method == 'GET' else None)
        page.clock.run_for(20_000)
        page.wait_for_function('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))')
        wait_until(page, lambda: not reading, 'Idle inbox reads did not settle')
        periodic = [path for path in reads if path != '/api/events']
        assert periodic.count('/api/notifications') <= 1 and periodic.count('/api/pulse') <= 1, periodic
        assert '/api/me' not in reads and '/api/catalogues' not in reads, reads
        assert original_node.evaluate('(node) => node.isConnected'), 'An idle check replaced the inbox'

        # Equal unread counts do not mean equal inboxes: another client acknowledges one and receives another. The
        # minute's check (not a pushed pulse) still reads the inbox and shows it.
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Notification, original).acknowledged_at = m.now()
            notification(db, h, recipient, 'Replacement polling notice')
        with page.expect_request_finished(lambda request: urlsplit(request.url).path == '/api/pulse', timeout=15000):
            page.clock.run_for(60_000)
        expect(page.get_by_text('Replacement polling notice', exact=True)).to_be_visible(timeout=15000)
        expect(page.get_by_text('Original polling notice', exact=True)).to_have_count(0)
    finally:
        context.close()


def test_pending_badges_release_their_loading_slot_after_same_account_refresh(browser, live_server, h):
    recipient = h.get('coordinator', '/api/me')['identity_id']
    context, page = sign_in(browser, live_server, 'coordinator')
    held = []
    try:
        navigate(page,'home')
        # The inbox read follows a RISE in the unread count, measured from the count the app's first pulse gave it. On
        # a loaded runner that pulse may not have come yet, so the first notice would only set the count: take one now
        # and let the refresh it brings finish (a state, not a time).
        before = page.locator('#main').element_handle()
        with page.expect_response(lambda response: urlsplit(response.url).path == '/api/pulse'):
            reconnect(page)
        page.wait_for_function('old => !old.isConnected', arg=before)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        # Hold an actual server reply, then let another ordinary reconnect refresh replace /api/me.
        page.route('**/api/notifications', lambda route: held.append((route, route_fetch(route))))
        previous = page.locator('#main').element_handle()
        # The reconnect reads the inbox badge when the pulse moved (as the third reconnect below): a notice arrives first.
        # The live stream's own re-check can see the new count before the reconnect does, so the badge read is awaited
        # from the write on, whichever of the two asks first.
        with page.expect_request(lambda request: urlsplit(request.url).path == '/api/notifications'):
            with transaction(h.app.state.engine, write=True) as db:
                notification(db, h, recipient, 'Notice before the first badge refresh')
            reconnect(page)
        page.wait_for_function('old => !old.isConnected', arg=previous)
        # Overview awaits the same non-notification reads as the badge loader.
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        # Receiving the request does not mean route.fetch has finished under concurrent load.
        deadline = time.monotonic() + 10
        while not held and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        assert len(held) == 1
        previous = page.locator('#main').element_handle()
        with page.expect_response(lambda response: urlsplit(response.url).path == '/api/me'):
            reconnect(page)
        page.wait_for_function('old => !old.isConnected', arg=previous)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        route, response = held.pop()
        with page.expect_response(lambda reply: urlsplit(reply.url).path == '/api/notifications') as delivered:
            route.fulfill(response=response)
        delivered.value.finished()
        page.unroute('**/api/notifications')
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        # A third reconnect must start a fresh badge read, rather than leave badgesLoading locked forever (awaited from the
        # write on, as above).
        with page.expect_request(lambda request: urlsplit(request.url).path == '/api/notifications', timeout=5000):
            with transaction(h.app.state.engine, write=True) as db:
                notification(db, h, recipient, 'Notice after overlapping badge refresh')
            reconnect(page)
        expect(page.locator('.topbar .bell')).to_have_attribute('aria-label', 'Inbox · 2 unread')  # the unread count sits on the top-bar bell
    finally:
        context.close()


def test_a_deferred_inbox_pulse_does_not_reboot_the_next_accounts_page(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        page.get_by_role('button', name='New announcement', exact=True).click()
        dialog = page.get_by_role('dialog')
        expect(dialog).to_be_visible()
        # The timer can replay a deferred stream pulse. Reconnect explicitly to read a new pulse while the form is open.
        with page.expect_response(lambda response: urlsplit(response.url).path == '/api/pulse', timeout=15000) as pulse:
            reconnect(page)
        assert pulse.value.ok
        expect(page.locator('#connection')).to_have_accessible_name('Connected')
        expect(dialog).to_be_visible()
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        switch_account(page, 'staff')
        reads = []
        page.on('request', lambda request: reads.append(urlsplit(request.url).path) if request.method == 'GET' else None)
        navigate(page, 'inbox')  # the inbox reads the pulse on every timer tick
        current = page.locator('#main').element_handle()
        # Wait for the next real timer tick (its pulse read) instead of a fixed sleep: a stale deferred pulse would
        # have been applied on that tick instead of reading a new one.
        with page.expect_response(lambda response: urlsplit(response.url).path == '/api/pulse', timeout=25000):
            page.clock.run_for(71_000)  # past the next minute's check of the app's 10 s timer
        assert '/api/me' not in reads, 'The former account pulse rebooted the staff session: ' + repr(reads)
        assert current.evaluate('(node) => node.isConnected'), 'The old account replaced the current page'
    finally:
        context.close()


def test_a_page_asked_for_while_signing_in_is_drawn_once_by_the_start(browser, live_server):
    """A link followed before the start has read the live baseline is drawn by the start, not drawn and then replaced."""
    context, page = sign_in(browser, live_server, 'coordinator')
    held, order, holding = [], [], [True]

    def release():
        # Each held read is continued once, here; later reads pass straight through. Unrouting first instead would let
        # Playwright continue the held routes itself, and continuing them again raises "Route is already handled!".
        holding.clear()
        while held:
            held.pop(0).continue_()
    try:
        page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
        page.get_by_role('menuitem', name='Sign out', exact=True).click()
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        # The start's baseline read waits until released.
        page.route('**/api/pulse', lambda route: held.append(route) if holding else route.continue_())
        page.on('request', lambda request: order.append(urlsplit(request.url).path))
        with page.expect_request(lambda request: urlsplit(request.url).path == '/api/pulse', timeout=10000):
            fill_sign_in(page, 'staff')
            expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible()
        page.evaluate("location.hash = 'inbox'")
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert held, 'the start did not read the live baseline'
        released = len(order)
        release()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'inbox')
        drawn = page.locator('#main').element_handle()
        assert '/api/notifications' not in order[:released], 'the inbox was drawn before the start finished: ' + repr(order)
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        assert drawn.evaluate('(node) => node.isConnected'), 'the start replaced the page it had just drawn'
    finally:
        release()
        context.close()


def test_a_reconnect_while_a_live_update_is_applied_still_refreshes_the_page(browser, live_server):
    """A reconnect that comes while a live update is still being applied is kept, not dropped: once that update finishes,
    the app reads the pulse and, having been offline since that update began, refreshes the page (app.ts onPulse)."""
    context, page = sign_in(browser, live_server, 'coordinator')
    held, holding = [], [True]
    try:
        navigate(page, 'home')
        # A reconnect refreshes the page in full: its account read waits here, so that live update is being applied.
        page.route('**/api/me', lambda route: held.append(route) if holding else route.continue_())
        reconnect(page)
        wait_held(page, held)
        holding.clear()
        reads = []
        page.on('request', lambda request: reads.append(urlsplit(request.url).path))
        # The connection drops and comes back again meanwhile; the answer started before the drop does not stand for it.
        reconnect(page)
        with page.expect_request(lambda request: urlsplit(request.url).path == '/api/me', timeout=10000):
            held.pop().continue_()
        assert '/api/pulse' in reads, reads
        expect(page.locator('#connection')).to_have_accessible_name('Connected')
    finally:
        holding.clear()
        while held:
            held.pop().continue_()
        context.close()


def test_a_stream_pulse_while_a_live_update_is_applied_still_reads_the_new_message(browser, live_server, h):
    """A stream pulse without changes (a new unread count) that comes while a live update is still being applied is kept:
    once that update finishes, the rise in the count reads the newest message."""
    recipient = h.get('coordinator', '/api/me')['identity_id']
    context, page = sign_in(browser, live_server, 'coordinator')
    held, holding = [], [True]
    try:
        navigate(page, 'home')
        cdp = context.new_cdp_session(page)
        cdp.send('Network.enable')
        pulses = []
        cdp.on('Network.eventSourceMessageReceived', lambda event: pulses.append(event) if event['eventName'] == 'pulse' else None)
        # The reconnect reads the unread count the rise is measured from, then refreshes: its account read waits here.
        page.route('**/api/me', lambda route: held.append(route) if holding else route.continue_())
        reconnect(page)
        wait_held(page, held)
        holding.clear()
        with transaction(h.app.state.engine, write=True) as db:
            notification(db, h, recipient, 'Notice during a live update')
        # The stream stops and the 10 s check opens it again: its first pulse carries the new count and no changes.
        page.evaluate("dispatchEvent(new Event('offline'))")
        pulses.clear()
        page.clock.run_for(10_000)
        wait_until(page, lambda: pulses, 'The reopened stream sent no pulse')
        # The rise's own read of the newest message (the badge's reads carry a limit).
        with page.expect_response(lambda r: urlsplit(r.url).path == '/api/notifications' and not urlsplit(r.url).query,
                                  timeout=10000) as read:
            held.pop().continue_()
        assert read.value.ok
        expect(page.get_by_text('Notice during a live update', exact=True)).to_be_visible()
        expect(page.locator('#connection')).to_have_accessible_name('Connected')
    finally:
        holding.clear()
        while held:
            held.pop().continue_()
        context.close()


@pytest.mark.parametrize(
    'viewport,scheme',
    [
        pytest.param({'width': 1440, 'height': 900}, 'light', id='desktop-light'),
        pytest.param({'width': 390, 'height': 844}, 'dark', id='phone-dark'),
    ],
)
def test_notification_arriving_between_startup_and_first_stream_pulse_shows_one_toast(
    browser, live_server, h, viewport, scheme,
):
    """Issue 2427: start-up records the unread baseline from its pulse read, so a notification arriving before
    the live stream's first pulse still counts as a rise and shows one toast without re-toasting earlier unread rows."""
    recipient = h.get('coordinator', '/api/me')['identity_id']
    with transaction(h.app.state.engine, write=True) as db:
        notification(db, h, recipient, 'Earlier unread notice')
    context, page = sign_in(browser, live_server, 'coordinator', viewport, color_scheme=scheme)
    held_events, hold_events = [], [True]

    def release_events():
        hold_events.clear()
        while held_events:
            held_events.pop(0).continue_()

    try:
        # Sign out and sign back in so boot() runs from a clean unread baseline with /api/events held before its first pulse.
        page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
        page.get_by_role('menuitem', name='Sign out', exact=True).click()
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()

        page.route('**/api/events*', lambda route: held_events.append(route) if hold_events else route.continue_())
        fill_sign_in(page, 'coordinator')
        expect_loaded(page, 'home')
        wait_held(page, held_events)
        toasts = page.locator('#toast-tray .toast')
        expect(toasts).to_have_count(0)
        expect(page.locator('.topbar .bell')).to_have_attribute('aria-label', 'Inbox · 1 unread')

        with transaction(h.app.state.engine, write=True) as db:
            notification(db, h, recipient, 'Arrival before first stream pulse')
        with page.expect_response(
            lambda r: urlsplit(r.url).path == '/api/notifications' and not urlsplit(r.url).query,
            timeout=10000,
        ) as read:
            release_events()
        assert read.value.ok
        new_toast = toasts.filter(has_text='Arrival before first stream pulse')
        expect(new_toast).to_have_count(1)
        expect(new_toast).to_be_visible()
        expect(new_toast.get_by_role('button', name='Open inbox', exact=True)).to_be_visible()
        expect(toasts.filter(has_text='Earlier unread notice')).to_have_count(0)
        expect(page.locator('.topbar .bell')).to_have_attribute('aria-label', 'Inbox · 2 unread')
    finally:
        release_events()
        context.close()


@pytest.mark.parametrize(
    'order,viewport,scheme',
    [
        pytest.param('first-finishes-first', {'width': 1440, 'height': 900}, 'light', id='in-order-desktop-light'),
        pytest.param('second-finishes-first', {'width': 390, 'height': 844}, 'dark', id='out-of-order-phone-dark'),
    ],
)
def test_back_to_back_notification_arrivals_while_first_read_is_in_flight_show_both_toasts(
    browser, live_server, h, order, viewport, scheme,
):
    """Issue 2427: a second unread rise while the first /api/notifications read is still in flight starts a fresh
    read rather than reusing the older one, showing each arrival's toast once regardless of response order."""
    recipient = h.get('coordinator', '/api/me')['identity_id']
    context, page = sign_in(browser, live_server, 'coordinator', viewport, color_scheme=scheme)
    held, holding = [], [True]
    notifications_exact = re.compile(r'/api/notifications$')

    def intercept(route):
        if not holding:
            route.continue_()
            return
        held.append((route, route_fetch(route)))

    def release_all():
        holding.clear()
        while held:
            route, resp = held.pop(0)
            route.fulfill(response=resp)

    try:
        navigate(page, 'home')
        # Switch cleanly to the 10 s pulse fallback so two consecutive rises occur 10 s apart (well inside READ_TIMEOUT)
        # without triggering reconnect/readAfresh.
        page.route('**/api/events*', lambda route: route.abort())
        page.evaluate("dispatchEvent(new Event('offline'))")
        with page.expect_response(lambda r: urlsplit(r.url).path == '/api/pulse', timeout=15000):
            page.clock.run_for(50_000)
        expect(page.locator('#connection')).to_have_accessible_name('Connected')

        page.route(notifications_exact, intercept)

        with transaction(h.app.state.engine, write=True) as db:
            notification(db, h, recipient, 'First close arrival')
        with page.expect_response(lambda r: urlsplit(r.url).path == '/api/pulse', timeout=15000):
            page.clock.run_for(10_000)
        wait_until(page, lambda: len(held) >= 1, 'First notification rise did not request /api/notifications')
        assert len(held) == 1

        # Second arrival and pulse 10 s later while the first /api/notifications read is still held in flight.
        with transaction(h.app.state.engine, write=True) as db:
            notification(db, h, recipient, 'Second close arrival')
        with page.expect_response(lambda r: urlsplit(r.url).path == '/api/pulse', timeout=15000):
            page.clock.run_for(10_000)
        wait_until(
            page,
            lambda: len(held) >= 2,
            'Second rise reused the in-flight /api/notifications read instead of starting a fresh read',
            seconds=10,
        )
        assert len(held) == 2

        first_route, first_resp = held.pop(0)
        second_route, second_resp = held.pop(0)
        holding.clear()

        toasts = page.locator('#toast-tray .toast')
        if order == 'first-finishes-first':
            first_route.fulfill(response=first_resp)
            expect(toasts.filter(has_text='First close arrival')).to_have_count(1)
            second_route.fulfill(response=second_resp)
        else:
            second_route.fulfill(response=second_resp)
            expect(toasts.filter(has_text='First close arrival')).to_have_count(1)
            expect(toasts.filter(has_text='Second close arrival')).to_have_count(1)
            first_route.fulfill(response=first_resp)
            page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        page.unroute(notifications_exact)

        first_toast = toasts.filter(has_text='First close arrival')
        second_toast = toasts.filter(has_text='Second close arrival')
        expect(first_toast).to_have_count(1)
        expect(first_toast).to_be_visible()
        expect(second_toast).to_have_count(1)
        expect(second_toast).to_be_visible()
        expect(second_toast.get_by_role('button', name='Open inbox', exact=True)).to_be_visible()
        expect(page.locator('.topbar .bell')).to_have_attribute('aria-label', 'Inbox · 2 unread')
    finally:
        release_all()
        context.close()
