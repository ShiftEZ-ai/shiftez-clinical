"""The reads a start asks for before the app's code is here (startup.ts) are used only while nothing can have changed since."""
from datetime import timedelta
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, bundle_file, expect_loaded, live_server, new_context, reads_settled, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_access_pages import Reader
from .test_browser_published_changes import local_today, published
from .test_browser_others_changes import SEND
from .test_browser_published_currency import RELOADED

pytestmark = pytest.mark.browser
KNOWN = "() => location.hash in (JSON.parse(localStorage.getItem('rota.first-reads'))?.reads || {})"
# The early reads not taken yet, and whether each is answered.
LEFT = "() => Object.fromEntries([...(globalThis.rotaEarly?.replies ?? [])].map(([path, r]) => [path, !!r.answered || path === '/api/publications']))"
PUBLICATIONS = re.compile(r'/api/publications$')
REPORTS = re.compile(r'/api/fairness/(?:distribution|exposure)\?')


def opened_before(page, address, name):
    page.evaluate('a => {location.hash = a;}', address)
    expect_loaded(page, name)
    page.reload()
    expect_loaded(page, name)
    page.wait_for_function(KNOWN)


def test_retry_after_a_failed_start_asks_again(browser, live_server, h):
    """The lists fail, a rota is published, then Retry: the week shows it, not what was read before."""
    day = local_today() + timedelta(days=1)
    context, page = sign_in(browser, live_server, 'coordinator')
    scripts, done = [], []
    try:
        opened_before(page, f'#schedule/week/{day.isoformat()}', 'schedule')
        lists = re.compile(r'/api/(catalogues|leave-types)')
        page.route(lists, lambda route: route.fulfill(status=503, json={'error': {'code': 'X', 'message': 'Synthetic failure.'}}))
        page.route(bundle_file('app.js'), lambda route: scripts.append(route))
        page.on('response', lambda r: done.append(r.url))
        page.reload(wait_until='commit')
        wait_until(page, lambda: scripts and any('/api/schedule/sessions?' in url for url in done), lambda: str(done))
        scripts.pop().continue_()
        retry = page.get_by_role('button', name='Retry', exact=True).first
        expect(retry).to_be_visible(timeout=15000)
        published(h)
        page.unroute(lists)
        done.clear()
        retry.click()
        expect_loaded(page, 'schedule')
        expect(page.locator('#schedule-view .pchip').first).to_be_visible()
        assert any('/api/schedule/sessions?' in url for url in done), done
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def slow_fairness(page):
    """Fairness starting with its reports answered early, its first drawing held at the list of published rotas."""
    opened_before(page, '#insights/fairness', 'insights')
    scripts, held, asked, live = [], [], [], []
    page.route(PUBLICATIONS, lambda route: held.append(route))
    page.route(bundle_file('app.js'), lambda route: scripts.append(route))
    page.on('request', lambda r: asked.append(r.url) if REPORTS.search(r.url) else None)
    page.reload(wait_until='commit')
    page.on('request', lambda r: live.append(r) if '/api/events' in r.url else None)
    wait_until(page, lambda: scripts and (early := page.evaluate(LEFT)) and all(early.values()) and any(map(REPORTS.search, early)), lambda: str(page.evaluate(LEFT)))
    early = set(filter(REPORTS.search, page.evaluate(LEFT)))
    scripts.pop().continue_()
    # The app has taken over all that comes before the reports, and listens for changes.
    wait_until(page, lambda: held and live and '/api/publications' not in page.evaluate(LEFT), lambda: str(page.evaluate(LEFT)))
    assert early <= set(page.evaluate(LEFT))
    asked.clear()
    return early, held, asked


def sections_drawn(page):
    """Every read has its reply and every section shows it: a skeleton that has appeared stays for a moment (loading.ts
    MIN_SHOWN), so on a slow machine the replies are all here while it still says "Loading…"."""
    reads_settled(page)
    expect(page.locator('#main [aria-busy=true]')).to_have_count(0)


@pytest.mark.parametrize('since', ['published elsewhere', 'own save', 'too old', 'nothing'])
def test_a_first_page_never_uses_what_was_read_before_a_change(browser, live_server, h, since):
    w = h.workspace('Later rota', '2026-10-18', '2026-10-25')
    at = {'start': '2026-10-20T13:00:00+02:00', 'end': '2026-10-20T16:00:00+02:00'}
    h.publish(h.shift(w, **at, people=[{'person_id': h.seed['people'][0], **at}])['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        early, held, asked = slow_fairness(page)
        if since == 'published elsewhere':
            with page.expect_response(re.compile(r'/api/(me|catalogues)'), timeout=60000):  # the refresh after its live update
                published(h)
        elif since == 'own save':
            page.evaluate(SEND, ['availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'private_reason': 'Synthetic',
                                                         'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00'}])
        elif since == 'too old':
            page.evaluate('() => {for (const r of rotaEarly.replies.values()) r.at -= 60000;}')
        for route in held:
            route.continue_()
        page.unroute(PUBLICATIONS)
        page.unroute(bundle_file('app.js'))
        expect_loaded(page, 'insights')
        sections_drawn(page)
        again = early & {url.removeprefix(live_server) for url in asked}  # the page may also ask for what was not read early
        assert again == (set() if since == 'nothing' else early)
        shown = page.locator('#main').inner_text()
        page.reload()
        expect_loaded(page, 'insights')
        sections_drawn(page)
        assert page.locator('#main').inner_text() == shown
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_fairness_built_twice_shows_its_figures_whichever_build_is_drawn_last(browser, live_server, h):
    """A live update builds Fairness again while its first build still waits for the published versions. The first build
    gets them last and is never shown; the page on screen still fills every part."""
    published(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    versions, figures = [], []
    try:
        page.route(PUBLICATIONS, lambda route: versions.append(route))
        page.evaluate("() => {location.hash = '#insights/fairness';}")
        wait_held(page, versions)
        h.publish(h.shift(h.workspace('Later rota', '2026-11-08', '2026-11-15'), start='2026-11-09T13:00:00+02:00',
                          end='2026-11-09T16:00:00+02:00')['workspace'])
        wait_held(page, versions, count=2)
        page.route(re.compile(r'/api/fairness/'), lambda route: figures.append(route))
        versions[1].continue_()
        wait_held(page, figures)
        expect(page.locator('.fx-page [aria-busy=true]')).not_to_have_count(0)
        versions[0].continue_()
        reads_settled(page, figures)
        page.unroute(PUBLICATIONS)
        page.unroute(re.compile(r'/api/fairness/'))  # lets the held ones through
        sections_drawn(page)
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_role_lost_before_the_first_page_drops_what_was_read_with_it(browser, live_server, h):
    published(h)
    reader = Reader(browser, live_server, h, 'staff', 'coordinator')
    page = reader.page
    try:
        early, held, asked = slow_fairness(page)
        reader.lose('coordinator')
        expect(page.get_by_role('button', name=re.compile('^Account menu, .*Coordinator'))).to_have_count(0, timeout=RELOADED)
        assert page.evaluate(LEFT) == {}
        for route in held:
            route.continue_()
        page.unroute(PUBLICATIONS)
        page.unroute(bundle_file('app.js'))
        expect_loaded(page, 'insights')
        reads_settled(page)
        assert asked
    finally:
        page.unroute_all(behavior='ignoreErrors')
        reader.context.close()


def test_a_page_drawn_without_a_start_ends_the_early_reads(browser, live_server, h):
    context = new_context(browser)
    page = context.new_page()
    try:
        page.goto(live_server + '/#agent-consent?error=invalid')
        expect(page.locator('.login-form')).to_be_visible()
        reads_settled(page)
        assert page.evaluate('() => rotaEarly.replies.size') == 0
    finally:
        context.close()


def test_a_read_only_a_draft_has_is_never_asked_for_ahead(browser, live_server, h):
    """What changed in the department since a draft began is refused once the draft is submitted or published (409)."""
    draft = h.workspace('Early draft', '2026-10-04', '2026-10-11')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.evaluate('a => {location.hash = a;}', f"#schedule/week/2026-10-04?edit={draft['id']}")
        expect_loaded(page, 'schedule')
        with page.expect_response(re.compile('/baseline/refresh-preview$')):
            page.reload()
        expect_loaded(page, 'schedule')
        page.wait_for_function(KNOWN)
        reads = page.evaluate("() => JSON.parse(localStorage.getItem('rota.first-reads')).reads[location.hash]")
        assert any(draft['id'] in path for path in reads)
        assert not [path for path in reads if path.endswith('/baseline/refresh-preview')]
    finally:
        context.close()
