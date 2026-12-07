"""Hosted inventory of the configurations the role coverage contract can open."""
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import uuid

import httpx
import pytest
from playwright.sync_api import expect

from apps.api.db import transaction
from packages.contracts.schemas import ROLE_NAMES
from .browser_seed import seeded
from .conftest import TEST_PASSWORD, sqlite_harness
from .governance_support import identity
from .test_browser import (  # noqa: F401
    PAGE_LOAD_MS, ROOT, _live_server_env, _live_server_event, _wait_for_live_server,
    browser, expect_loaded, live_server, navigate, new_context, open_app,
)
from .test_browser_operator_role_coverage import NAV_HIDDEN, PAGES, ROLE_PAGES, ROLE_TABS, unread_item
from .test_browser_requests import leave
from .ui_coverage import DESKTOP_WIDTH, PHONE_WIDTH

pytestmark = pytest.mark.browser
WIDTHS = (DESKTOP_WIDTH, PHONE_WIDTH)
ROLE_SCREENS = [(role, key) for role in ROLE_NAMES for key in PAGES if key in ROLE_PAGES[role]]
TOOLBAR = '.page-actions button,.dt-toolbar button'
ROW_ITEMS = '[role=menuitem]:not(.danger)'
LOCAL_GROUPS = '[role=tablist]:not(:has(> [id^=page-tab-])):visible'
# These POSTs compute results or previews without applying a change.
READ_POSTS = re.compile(r'/api/(?:'
    r'(?:account-onboarding|catalogue|commands|fairness|series|timeline|tags/[^/]+)/preview|'
    r'planner/(?:preview|continuation-preview|issues/replace-preview|fill-options|staffing-suggestions|why)|'
    r'rotation-board/reference-preview|people/properties|time/resolve|eligibilities/[^/]+/published-impact|'
    r'workspaces/[^/]+/(?:adjustment-effect|lead-context|readiness|observations/[^/]+/evidence)|'
    r'rules/catalogue/[^/]+/(?:check|effect)|policies/(?:check|[^/]+/(?:review|relax|promote-adjustment))|'
    r'bulk/(?:resolve|rows)|conditions/(?:resolve-operands?|parse-date))')


def viewport(width):
    return {'width': width, 'height': 900}


WRITE_BLOCKED_BODY = '{"error":{"code":"READ_ONLY_PROBE","message":"Writes are blocked during read-only inventory probes."}}'


def read_request(method, path):
    return method in {'GET', 'HEAD', 'OPTIONS'} or method == 'POST' and bool(READ_POSTS.fullmatch(path))


def prevent_writes(context):
    def guard(route):
        if read_request(route.request.method, urlsplit(route.request.url).path):
            route.fallback()
        else:
            # A definite 4xx refusal stops api.ts immediately instead of entering its 150 s
            # network-uncertainty confirmation loop (e.g. Mark all as read on Inbox).
            route.fulfill(status=405, content_type='application/json', body=WRITE_BLOCKED_BODY)
    context.route('**/*', guard)


@seeded
def seed_inventory(h):
    h.publish(h.shift(h.workspace('Fictional published inventory rota'))['workspace'])
    h.shift(h.workspace('Fictional draft inventory rota'))
    leave(h, kind='meeting')


@pytest.fixture(scope='module')
def inventory_server(tmp_path_factory, database_template):
    """One read-only seeded SQLite server and cached role cookies for the module's inventory walks."""
    import logging
    import multiprocessing
    import socket
    import threading
    import uvicorn
    from starlette.responses import JSONResponse
    from apps.api.main import create_app
    from apps.api.settings import Settings

    tmp_dir = tmp_path_factory.mktemp('inventory')
    for harness in sqlite_harness(tmp_dir, database_template):
        seed_inventory(harness)
        for extra_role in ('programme_lead', 'installation_admin'):
            identity(harness, extra_role, [extra_role])
        with transaction(harness.app.state.engine, write=True) as db:
            for role_name in ROLE_NAMES:
                unread_item(db, harness, harness.seed['identities'][role_name], 'Fictional inventory item')
        harness.app.state.engine.dispose()

        log_dir = Path(os.getenv('PW_API_LOG_DIR', str(tmp_dir)))
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f'inventory-server-{uuid.uuid4().hex[:8]}.log'
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
        forked = 'fork' in multiprocessing.get_all_start_methods()
        backend = 'process' if forked else 'thread'

        def server():
            _live_server_event(log_path, 'before_create_app', backend=backend, pid=os.getpid())
            app = create_app(Settings.from_env())

            def without_job_worker(inner):
                async def serve(scope, receive, send):
                    if scope['type'] == 'http' and scope['path'] == '/health/service':
                        await JSONResponse({'status': 'unavailable'}, status_code=503)(scope, receive, send)
                    else:
                        await inner(scope, receive, send)
                return serve

            app.add_middleware(without_job_worker)
            _live_server_event(log_path, 'app_constructed', backend=backend, pid=os.getpid())
            instance = uvicorn.Server(uvicorn.Config(
                app, log_level='warning', access_log=False, timeout_graceful_shutdown=1,
                headers=[('connection', 'close')]))
            _live_server_event(log_path, 'server_start', backend=backend, pid=os.getpid())
            logging.getLogger('rota.test_server').info('api_server_start', extra={'pid': os.getpid()})
            return instance

        process = None
        stop = None
        mp = pytest.MonkeyPatch()
        for env_key, env_value in _live_server_env(harness, origin).items():
            mp.setenv(env_key, env_value)
        try:
            if forked:
                process = multiprocessing.get_context('fork').Process(
                    target=lambda: server().run(sockets=[sock]), daemon=True)
                process.start()
                alive = process.is_alive

                def stop():
                    process.terminate()
                    process.join(15)
                    if process.is_alive():
                        process.kill()
                        process.join()
            else:
                instance = server()
                thread = threading.Thread(
                    target=instance.run, kwargs={'sockets': [sock]}, name='inventory-live-server', daemon=True)
                thread.start()
                alive = thread.is_alive

                def stop():
                    instance.should_exit = True
                    thread.join(15)
                    instance.config.app.state.engine.dispose()
            _wait_for_live_server(origin, alive, log_path, process=process)
        except BaseException:
            mp.undo()
            if stop is not None:
                stop()
            sock.close()
            raise
        mp.undo()

        try:
            cookies = {}
            for role_name in ROLE_NAMES:
                with httpx.Client(base_url=origin, timeout=15) as client:
                    reply = client.post(
                        '/auth/login',
                        json={'username': role_name, 'password': TEST_PASSWORD},
                        headers={'origin': origin},
                    )
                    assert reply.status_code < 400, f'Sign-in failed for {role_name} (HTTP {reply.status_code})'
                    cookies[role_name] = dict(client.cookies)
            yield origin, cookies
        finally:
            stop()
            sock.close()


def open_inventory_screen(browser, inventory_server, role, width, key, *, phone_notice=False):
    origin, cookies = inventory_server
    context = new_context(browser, viewport(width), coverage_inventory=True,
                          phone_notice=phone_notice, reduced_motion='reduce')
    try:
        context.add_init_script("try{localStorage.setItem('rota.prefs', JSON.stringify({forms:'all'}))}catch(e){}")
        context.add_cookies([{'name': name, 'value': value, 'url': origin} for name, value in cookies[role].items()])
        prevent_writes(context)
        page = open_app(context, f'{origin}/#{key}')
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible(timeout=20000)
        return context, page
    except BaseException:
        context.close()
        raise


def snapshot(browser, page, role):
    page.wait_for_function('() => window.__uiCoverage.surface() !== null')
    state = page.evaluate('''() => {
        const ui = window.__uiCoverage;
        return {surface:ui.surface(), tabs:ui.tabs(), ...ui.inventory()};
    }''')
    assert state['surface'], 'The inventory reached a screen without a loaded address'
    assert not state['missed'], f"Visible controls missing from {state['surface']}: {state['missed']}"
    assert state['controls'], state['surface']
    if browser.coverage is not None:
        browser.coverage.add('inventory', {**state['surface'], 'role': role,
                                           'controls': state['controls'], 'tabs': state['tabs']})
    return state


def opener_keys(page, extra='', popup=False):
    return page.evaluate('''([extra, popup]) => {
        const ui = window.__uiCoverage;
        const root = popup ? ui.popups().at(-1) : document;
        return root ? [...new Set(ui.openers(root, extra).map(ui.key))] : [];
    }''', [extra, popup])


def open_popup(page, key, extra='', popup=False):
    return page.evaluate('''async ([key, extra, popup]) => {
        const ui = window.__uiCoverage;
        const root = popup ? ui.popups().at(-1) : document;
        const node = root && ui.openers(root, extra).find(node => ui.key(node) === key);
        if (!node) return false;
        return !!(await ui.probe(node));
    }''', [key, extra, popup])


def walk_tabs(scope, capture):
    for group in scope.locator(LOCAL_GROUPS).all():
        selected = group.locator('[role=tab][aria-selected=true]').get_attribute('id')
        for tab in group.locator('[role=tab]:enabled').all():
            if tab.get_attribute('id') == selected:
                continue
            tab.click()
            expect(tab).to_have_attribute('aria-selected', 'true')
            capture()
        if selected:
            group.locator(f'[id="{selected}"]').click()


def walk_popups(browser, page, role):
    # Unmarked toolbar buttons and row actions can open forms too. Keep these probes read-only.
    address = page.url
    current = page.locator('#main').get_attribute('data-loaded-view')

    def capture():
        snapshot(browser, page, role)
        walk_tabs(page.locator('dialog[open],.popover'), lambda: snapshot(browser, page, role))

    def restore():
        for _ in range(page.evaluate('window.__uiCoverage.popups().length')):
            page.keyboard.press('Escape')
        if page.url != address:
            page.goto(address, wait_until='domcontentloaded')
        if page.evaluate('window.__uiCoverage.popups().length'):
            page.reload(wait_until='domcontentloaded')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', current)

    for key in opener_keys(page, TOOLBAR):
        if not open_popup(page, key, TOOLBAR):
            if page.url != address:
                restore()
            continue
        capture()
        row_items = ROW_ITEMS if page.get_by_role('menu', name='Row actions', exact=True).count() else ''
        children = opener_keys(page, row_items, popup=True)
        restore()
        for child in children:
            if open_popup(page, key, TOOLBAR) and open_popup(page, child, row_items, popup=True):
                capture()
            restore()


def walk_local_tabs(browser, page, role):
    def capture():
        snapshot(browser, page, role)
        walk_popups(browser, page, role)

    capture()
    walk_tabs(page.locator('#main'), capture)


def test_inventory_page_contract_lists_every_route():
    source = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    declarations = source.split('const paths:', 1)[1].split('const permits=', 1)[0]
    assert set(PAGES) == set(re.findall(r'''^  ['"]?([\w-]+)['"]?\s*:\s*\{\s*title:''', declarations, re.M))
    assert set(ROLE_PAGES) == set(ROLE_NAMES)


@pytest.mark.parametrize('width', WIDTHS)
@pytest.mark.parametrize('role,key', ROLE_SCREENS)
def test_inventory_role_screen_and_controls(browser, inventory_server, role, width, key):
    context, page = open_inventory_screen(browser, inventory_server, role, width, key)
    try:
        expect_loaded(page, key)
        expect(page.locator('#main [role=alert]')).to_have_count(0)
        if key == 'home':
            nav = set(page.locator('#department-nav [data-route]').evaluate_all('nodes => nodes.map(n => n.dataset.route)'))
            required = ROLE_PAGES[role] - {'inbox'} - {hidden for held, hidden in NAV_HIDDEN if held == role}
            assert required <= nav <= ROLE_PAGES[role]
        tabs = page.locator('#main [role=tab][id^=page-tab-]')
        names = tabs.evaluate_all('nodes => nodes.map(window.__uiCoverage.describe).map(n => n.name)')
        if key in ROLE_TABS.get(role, {}):
            assert names == ROLE_TABS[role][key]
        addresses = tabs.evaluate_all('nodes => nodes.map(n => n.id.slice("page-tab-".length))')
        if addresses:
            for tab in addresses:
                navigate(page, f'{key}/{tab}')
                walk_local_tabs(browser, page, role)
        elif key == 'configuration':
            sections = page.locator('.config-nav [data-section]')
            for section in sections.evaluate_all('nodes => nodes.map(n => n.dataset.section)'):
                control = sections.and_(page.locator(f'[data-section="{section}"]'))
                control.click()
                expect(page.locator('.config-pane')).to_have_attribute('data-kind', section)
                expect(page.locator('#main')).to_have_attribute('data-loaded-view', key)
                walk_local_tabs(browser, page, role)
        else:
            walk_local_tabs(browser, page, role)
    finally:
        context.close()


@pytest.mark.parametrize('role,key', ROLE_SCREENS)
def test_inventory_employee_phone_view(browser, inventory_server, role, key):
    context, page = open_inventory_screen(browser, inventory_server, role, PHONE_WIDTH, key, phone_notice=True)
    try:
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-view', re.compile(f'^(?:{key}|desktop-only)$'), timeout=PAGE_LOAD_MS)
        if main.get_attribute('data-loaded-view') == 'desktop-only':
            expect(page.get_by_role('button', name='Continue anyway', exact=True)).to_be_visible()
            snapshot(browser, page, role)
        else:
            walk_local_tabs(browser, page, role)
    finally:
        context.close()


@pytest.mark.parametrize('width', WIDTHS)
def test_inventory_sign_in(browser, live_server, width):
    context = new_context(browser, viewport(width), coverage_inventory=True)
    try:
        page = open_app(context, live_server)
        page.get_by_label('Username or email', exact=True).fill('staff')
        snapshot(browser, page, 'signed-out')
        page.get_by_role('button', name='Continue', exact=True).click()
        expect(page.get_by_label('Password', exact=True)).to_be_visible()
        snapshot(browser, page, 'signed-out')
    finally:
        context.close()


def test_inventory_discovers_new_controls_in_a_toolbar_popup(browser):
    context = new_context(browser, coverage_inventory=True)
    try:
        page = context.new_page()
        page.set_content('''<main id="main" data-loaded-view="example"><header class="page-actions">
            <button onclick="document.querySelector('dialog').showModal()">New control</button>
            </header><button hidden>Hidden</button><span tabindex="0" aria-label="Scroll area">Scroll area</span>
            <span data-action="details" aria-label="Row details">Row details</span>
            <span id="callback" aria-label="Callback">Callback</span></main><dialog aria-label="Example form">
            <label for="choice">Choice</label><select id="choice"><option>First</option></select>
            <a href="#example">Details</a></dialog>''')
        page.locator('#callback').evaluate('node => {node.onclick = () => {}; }')
        discovered = page.evaluate('window.__uiCoverage.inventory()')
        assert not discovered['missed']
        assert [(c['control_role'], c['name']) for c in discovered['controls']] == [
            ('button', 'New control'), ('generic', 'Scroll area'), ('generic', 'Row details'), ('generic', 'Callback')]
        key, = opener_keys(page, TOOLBAR)
        assert open_popup(page, key, TOOLBAR)
        discovered = page.evaluate('window.__uiCoverage.inventory()')
        assert not discovered['missed']
        assert {(c['control_role'], c['name']) for c in discovered['controls'] if c['region'] == 'Example form'} == {
            ('combobox', 'Choice'), ('link', 'Details')}
    finally:
        context.close()


def test_recorder_follows_new_controls_and_page_transitions(monkeypatch, tmp_path, request, live_server):
    monkeypatch.setenv('UI_COVERAGE_DIR', str(tmp_path))
    browser = request.getfixturevalue('browser')
    context = new_context(browser, viewport(420))
    try:
        page = context.new_page()
        page.route('**/api/me', lambda route: route.fulfill(json={'roles': ['staff']}))
        page.route(live_server + '/', lambda route: route.fulfill(content_type='text/html', body='''
            <main id="main" data-loaded-view="first"><button aria-labelledby="word"
            onclick="document.querySelector('main').dataset.loadedView='second'; this.remove()">
            <span id="word">Next screen</span></button>
            <label for="choice">Choice</label><select id="choice"><option value="first">First</option>
            <option value="second">Second</option></select>
            <label for="entry">Entry</label><input id="entry" type="search">
            <button>Keyboard</button><div role="tablist" aria-label="Views">
            <button role="tab" aria-selected="true">Summary</button>
            <button role="tab" aria-selected="false">Details</button></div></main>'''))
        page.goto(live_server)
        assert page.evaluate("Function.prototype.toString.call(window.fetch).includes('[native code]')")
        with page.expect_event('requestfinished', predicate=lambda req: urlsplit(req.url).path == '/api/me'):
            page.evaluate("async () => { await (await fetch('/api/me')).json(); }")
        page.evaluate('window.__uiCoverage.flush()')
        page.get_by_role('button', name='Next screen').click()
        page.get_by_role('combobox', name='Choice').select_option('second')
        entry = page.get_by_role('searchbox', name='Entry')
        assert entry.evaluate('''node => {
            const visibility = Element.prototype.checkVisibility, style = window.getComputedStyle;
            let reads = 0;
            Element.prototype.checkVisibility = (...args) => { reads++; return true; };
            window.getComputedStyle = (...args) => { reads++; return style(...args); };
            try {
                node.dispatchEvent(new Event('input', {bubbles:true}));
                return reads;
            } finally {
                Element.prototype.checkVisibility = visibility;
                window.getComputedStyle = style;
            }
        }''') == 0
        entry.fill('Synthetic value')
        # Leaving the field fires change, so finish the phone edit before resizing.
        entry.blur()
        page.set_viewport_size(viewport(1024))
        page.get_by_role('button', name='Keyboard').press('Tab')
        page.evaluate('window.__uiCoverage.flush()')
        coverage = browser.coverage
        assert {(r['page'], r['role'], r['width'], r['control_role'], r['name']) for r in coverage.rows['actions'].values()} == {
            ('first', 'staff', PHONE_WIDTH, 'button', 'Next screen'),
            ('second', 'staff', PHONE_WIDTH, 'combobox', 'Choice'),
            ('second', 'staff', PHONE_WIDTH, 'searchbox', 'Entry'),
            ('second', 'staff', DESKTOP_WIDTH, 'button', 'Keyboard'),
        }
        assert {r['page'] for r in coverage.rows['visits'].values()} == {'first', 'second'}
        page.get_by_role('tab', name='Summary').evaluate("node => node.setAttribute('aria-selected', 'false')")
        page.get_by_role('tab', name='Details').evaluate("node => node.setAttribute('aria-selected', 'true')")
        page.evaluate('window.__uiCoverage.flush()')
        assert ('second', 'Details') in {
            (row['page'], tab['name']) for row in coverage.rows['visits'].values() for tab in row['tabs']}
        page.evaluate("document.querySelector('main').dataset.loadedView = 'last'")
    finally:
        context.close()
    assert {r['page'] for r in coverage.rows['visits'].values()} == {'first', 'second', 'last'}


def test_inventory_probes_allow_reads_and_block_writes():
    assert read_request('GET', '/api/feedback')
    assert read_request('POST', '/api/commands/preview')
    assert read_request('POST', '/api/tags/example/preview')
    assert read_request('POST', '/api/bulk/rows')
    assert not any(read_request('POST', path) for path in (
        '/api/commands', '/auth/logout', '/api/feedback', '/api/admin/auth-config/undo', '/api/account-onboarding/apply'))
    assert not any(read_request(method, '/api/commands/preview') for method in ('PUT', 'PATCH', 'DELETE'))

    handlers = []

    class FakeContext:
        def route(self, pattern, handler):
            handlers.append((pattern, handler))

    class FakeRoute:
        def __init__(self, method, url):
            self.request = type('Request', (), {'method': method, 'url': url})()
            self.calls = []

        def fallback(self):
            self.calls.append(('fallback',))

        def fulfill(self, **kw):
            self.calls.append(('fulfill', kw))

        def abort(self):
            self.calls.append(('abort',))

    prevent_writes(FakeContext())
    assert len(handlers) == 1 and handlers[0][0] == '**/*'
    guard = handlers[0][1]

    read_route = FakeRoute('GET', 'http://127.0.0.1:8000/api/notifications')
    guard(read_route)
    assert read_route.calls == [('fallback',)]

    write_route = FakeRoute('POST', 'http://127.0.0.1:8000/api/commands')
    guard(write_route)
    assert len(write_route.calls) == 1 and write_route.calls[0][0] == 'fulfill'
    assert write_route.calls[0][1]['status'] == 405
    assert write_route.calls[0][1]['content_type'] == 'application/json'
