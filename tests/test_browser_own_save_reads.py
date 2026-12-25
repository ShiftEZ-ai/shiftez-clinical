"""What the open Schedule reads for its own ordinary saves: each save, its check on a worker, and the checked rota; and
that a colleague's change around such a save is still shown."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one

from .test_be18_command_latency import worker_up
from .test_browser import browser, live_server, pause_clock, reads_settled, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_others_changes import PULSES
from .test_home import identity

# PostgreSQL: the worker's word reaches the page's server through its real LISTEN connection.
pytestmark = [pytest.mark.browser, pytest.mark.postgres]
ON_POSTGRES = pytest.mark.parametrize('h', ['postgresql'], indirect=True)

SAVES, SAVE, WHOLE = 8, 'the save is sent', 'the whole rota'
OPENING = re.compile(r'/api/events\?.*job_id=')  # a stream that follows a check


class Week:
    """A planner's open week of `sessions` staffed sessions, and what the page asks the server for."""
    def __init__(self, browser, live_server, h, sessions):
        rota = h.workspace('Synthetic rota', end='2026-10-18')
        for n in range(sessions):
            day, hour = f'2026-10-{4 + n // 2:02}', 8 + 6 * (n % 2)
            rota = h.shift(rota, f'{day}T{hour:02}:00:00+02:00', f'{day}T{hour + 2:02}:00:00+02:00', people=[h.seed['people'][n % 2]])['workspace']
        self.engine, self.id, self.reads, self.streams = h.app.state.engine, rota['id'], [], []
        worker_up(h)
        h.live_worker = True
        self.work()
        self.context, self.page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1700, 'height': 1000})
        self.context.add_init_script(PULSES)
        self.page.on('request', self.sent)
        self.page.goto(f'{live_server}/#schedule/week/2026-10-04?edit={self.id}')
        self.page.reload()
        self.page.wait_for_function('() => window.live.seen.length > 0', timeout=30_000)
        self.chips = self.page.locator('#schedule-view button.pchip.draggable')
        expect(self.chips).to_have_count(sessions)
        self.settle()

    def sent(self, request):
        url = urlsplit(request.url)
        if url.path == '/api/events':
            self.streams.append(parse_qs(url.query).get('job_id', []))
        elif url.path == '/api/commands':
            self.reads.append(SAVE)
        elif request.method == 'GET' and url.path.startswith('/api/') and url.path != '/api/pulse':
            whole = url.path == f'/api/workspaces/{self.id}' and parse_qs(url.query).get('view') == ['schedule']
            self.reads.append(WHOLE if whole else url.path.replace(self.id, '{rota}'))

    def work(self):
        while process_one(self.engine):
            pass

    def settle(self):
        for _ in range(3):  # a pulse that came while another was being applied is applied after it
            self.page.clock.run_for(500)
            reads_settled(self.page)

    def remove_first(self):
        self.chips.first.click(button='right')
        self.page.get_by_role('menuitem', name=re.compile('^Remove')).click()

    def checked(self, reply):
        """The save's check runs once its new stream is open; until the page shows its end."""
        assert reply.ok, reply.text()
        job = reply.json()['delta']['validation_job_id']
        wait_until(self.page, lambda: [job] in self.streams, 'the check was never watched')
        self.page.wait_for_function('() => window.live.heard === window.live.streams', timeout=30_000)
        before = self.page.evaluate('() => window.live.seen.length')
        self.work()
        # Its end is here: named, or (a stream opened anew) as a pulse that names nothing.
        self.page.wait_for_function("""([n, job]) => window.live.seen.slice(n).some(p => p.changes === null || p.changes.some(
            c => c.job_id === job))""", arg=[before, job], timeout=30_000)
        expect(self.page.locator('.app-footer [data-check-line]')).to_have_count(0, timeout=30_000)
        self.settle()


@pytest.fixture
def week(browser, live_server, h):
    opened = []
    yield lambda sessions: opened.append(Week(browser, live_server, h, sessions)) or opened[-1]
    for one in opened:
        one.context.close()


@ON_POSTGRES
def test_ordinary_saves_and_their_checks_never_read_the_account_again(week):
    """Each save watches its own check and lets it go again: the live stream stays continuous, so nothing is read twice."""
    w = week(SAVES)
    costs = []
    for _ in range(SAVES):
        w.reads.clear()
        w.streams.clear()
        with w.page.expect_response(lambda r: r.url.endswith('/api/commands')) as reply:
            w.remove_first()
        w.checked(reply.value)
        after = w.reads[w.reads.index(SAVE) + 1:]  # (the first touch of a page just opened loads the draft behind its window)
        costs.append((after.count('/api/me'), after.count(WHOLE), len(after), len(w.streams)))
    print('READS (account, whole rota, all, streams)', costs, 'last', sorted(after))
    assert [cost[0] for cost in costs] == [0] * SAVES
    assert [cost[3] for cost in costs] == [1] * SAVES
    assert [cost[1] for cost in costs] == [0] * SAVES


@ON_POSTGRES
@pytest.mark.parametrize('order', ['heard_before_my_reply', 'heard_with_my_reply'])
def test_a_colleagues_new_draft_shows_beside_my_save_and_its_check(week, h, order):
    """Created while my save is on its way: the check that lands in place reads nothing, and must not hide it either."""
    identity(h, 'second', ['coordinator', 'approver', 'admin'])
    w = week(2)
    page, held = w.page, []
    footer = page.locator('.app-footer')
    expect(footer).not_to_contain_text('other draft')
    page.route('**/api/commands', lambda route: held.append(route))
    w.remove_first()
    wait_held(page, held)
    if order == 'heard_with_my_reply':  # the page's 300 ms in which updates are merged end only after the reply
        pause_clock(page)
    draft = h.command('second', 'workspace.create', {'name': 'Colleague rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                                                     'base_publication_id': None})['workspace']['id']
    page.wait_for_function("""id => window.live.seen.some(p => (p.changes || []).some(c => c.scope === 'workspace' && c.id === id))""",
                           arg=draft, timeout=15_000)
    if order == 'heard_before_my_reply':
        page.clock.run_for(500)
    with page.expect_response(lambda r: r.url.endswith('/api/commands')) as reply:
        held[0].continue_()
    page.unroute('**/api/commands')
    if order == 'heard_with_my_reply':
        page.clock.run_for(50)
        page.clock.resume()
    w.checked(reply.value)
    page.clock.run_for(11_000)  # an update kept while saving is applied at the page's 10 s check
    w.settle()
    expect(footer).to_contain_text('1 other draft')


@ON_POSTGRES
def test_a_check_that_ends_before_its_new_stream_answers_reads_nothing_again(week):
    """The page changes streams to follow its save's check. What happened in between is named by the new stream."""
    w = week(SAVES)
    costs, held = [], []
    for _ in range(3):
        w.reads.clear()
        w.streams.clear()
        w.page.route(OPENING, lambda route: held.append(route))
        with w.page.expect_response(lambda r: r.url.endswith('/api/commands')) as reply:
            w.remove_first()
        assert reply.value.ok
        wait_held(w.page, held)
        w.work()
        pulses = w.page.evaluate('() => window.live.seen.length')
        held.pop().continue_()
        w.page.unroute(OPENING)
        w.page.wait_for_function('n => window.live.seen.length > n', arg=pulses, timeout=30_000)
        expect(w.page.locator('.app-footer [data-check-line]')).to_have_count(0, timeout=30_000)
        w.settle()
        after = w.reads[w.reads.index(SAVE) + 1:]
        costs.append((after.count('/api/me'), after.count(WHOLE)))
    print('READS', costs, 'last', sorted(after))
    assert costs == [(0, 0)] * 3
