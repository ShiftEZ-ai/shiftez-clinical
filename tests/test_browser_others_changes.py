"""What somebody else changed is read by the open page, whatever the page's own person saved around that moment.

A page may skip only what a live pulse names as its own change. Every order is forced: the page's pulses are held back
and let go again, or its own save is."""
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction

from .api_command_cases import CASES
from .governance_support import retirement_vote
from .test_browser import browser, close_popover, live_server, navigate, open_rota, reads_settled, reconnect, route_fetch, run_checks, sign_in, toolbar, wait_held  # noqa: F401
from .test_browser_live_scopes import command
from .test_browser_person_profile import open_person, person
from .test_browser_rule_catalogue import flag, rule_action
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_duty_relative_dates import NEVER, cover, store, where  # noqa: F401
from .test_home import identity

pytestmark = pytest.mark.browser

# Every pulse the event stream delivers (`came`), as the app receives it (`seen`); while `held`, it waits.
PULSES = """(() => {const add = EventSource.prototype.addEventListener, live = window.live = {held: false, came: [], waiting: [], seen: [], app: null, streams: 0, heard: 0};
  EventSource.prototype.addEventListener = function (type, listener, options) {
    if (type !== 'pulse') return add.call(this, type, listener, options);
    live.app = data => {live.seen.push(JSON.parse(data)); listener({data});};
    const stream = ++live.streams;  // `heard`: the newest one that has said something
    return add.call(this, type, e => {live.heard = stream; live.came.push(...(JSON.parse(e.data).changes || [])); if (live.held) live.waiting.push(e.data); else live.app(e.data);}, options);};
  live.release = () => {live.held = false; live.waiting.splice(0).forEach(live.app);};})()"""
# A command of the page's own, sent by the page's own code.
SEND = """async args => (await import(document.querySelector('script[type=module]').src.replace(/app\\.js.*$/, 'api.js'))).command(...args)"""
CLOSE = SEND.replace('command(...args)', 'reconcileClosures(args[0], new URLSearchParams({expected_revision: args[1]}))')
RULE, ABSENCE, DRAFT = 'a_rule_retired', 'an_absence', 'a_new_draft'


class Desk:
    """A planner's open rota, and a colleague at work in the same department."""
    def __init__(self, browser, live_server, h, store):
        flag(h, legacy=False)
        identity(h, 'second', ['coordinator', 'approver', 'admin'])
        self.h, first = h, h.seed['people'][0]
        self.rule = store('policy.create', {**cover(NEVER), 'definition': {  # it never applies: the footer says so
            'scope': {'conditions': where('duty_week', NEVER)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}})
        rota = h.shift(h.workspace('Synthetic rota'), people=[first])['workspace']
        for day in (5, 6, 7):
            rota = h.shift(rota, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00')['workspace']
        self.id = rota['id']
        self.context, self.page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
        self.other, self.colleague = sign_in(browser, live_server, 'second')
        self.context.add_init_script(PULSES)
        self.reads, self.checks, self.keys = [], 0, []
        self.page.on('request', self.sent)
        self.page.reload()
        open_rota(self.page, self.id)
        self.page.wait_for_function('() => window.live.seen.length > 0', timeout=15_000)
        self.settle()
        expect(self.pill).to_have_count(1)
        expect(self.page.locator('.app-footer')).not_to_contain_text(re.compile('must fix|Needs a check|other draft'))

    def close(self):
        self.context.close()
        self.other.close()

    @property
    def pill(self):
        return self.page.locator('.app-footer .health-pill.rule-problem')

    def sent(self, request):
        url = urlsplit(request.url)
        self.checks += url.path == '/api/pulse'
        if request.method == 'GET' and url.path.startswith('/api/') and url.path not in ('/api/events', '/api/pulse'):
            self.reads.append(url.path.replace(self.id, '{rota}') if hasattr(self, 'id') else url.path)

    def settle(self, held=()):
        """The pulse of every own save is here, past the 300 ms in which pulses are merged, and every read is answered and
        drawn. (A colleague's named change is here already: `change` waits for it.)"""
        self.page.wait_for_function('keys => keys.every(k => window.live.came.some(c => c.command === k))', arg=self.keys, timeout=15_000)
        for _ in range(3):  # a pulse that came while another was being applied is applied after it
            self.page.clock.run_for(500)
            reads_settled(self.page, held)

    def hold(self):
        self.page.evaluate('() => {window.live.held = true;}')

    def release(self, counters=()):
        """`counters`: read after the change they announce, as the server does (a moment after the save)."""
        self.page.evaluate("""counters => {const live = window.live;
            live.waiting = live.waiting.map(data => JSON.stringify({...JSON.parse(data), ...counters})); live.release();}""", dict(counters))

    def saves(self, act):
        with self.page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST') as reply:
            act()
        assert reply.value.ok, reply.value.text()
        self.keys.append(reply.value.request.headers['idempotency-key'])

    def undo(self):
        self.saves(lambda: self.page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click())

    def colleague_saves(self, scope, kind, payload, *target):
        """Until the page has been sent the pulse that names it (held back or not)."""
        came = self.page.evaluate('() => window.live.came.length')
        command(self.colleague, kind, payload, *target)
        self.page.wait_for_function('([n, scope]) => window.live.came.slice(n).some(c => c.scope === scope && !c.command)',
                                    arg=[came, scope], timeout=15_000)

    def change(self, what, named=True):
        """The colleague's change; not `named`: made by another process, which this server does not announce."""
        kind, payload, *target = {
            RULE: ('policy.retire', {'reason': 'It never applied'}, self.rule['id'], self.rule['revision']),
            ABSENCE: ('availability.record', {'person_id': self.h.seed['people'][0], 'kind': 'recorded_leave', 'private_reason': 'Synthetic',
                                              'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00'}),
            DRAFT: ('workspace.create', {'name': 'Colleague rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None}),
        }[what]
        self.colleague_saves(SCOPE[what], kind, payload, *target) if named else self.h.command('second', kind, payload, *target)

    def shows(self, what, checked=False):
        """`checked`: my own save came after the change, so the check it ran on the server counts it already."""
        self.settle()
        expect(self.page.locator('.app-footer .health-pill').first).to_be_visible()
        if what == RULE:
            expect(self.pill).to_have_count(0)
            outdated = expect(self.page.locator('.app-footer'))  # never a check that looks current and is not
            outdated.not_to_contain_text('Needs a check') if checked else outdated.to_contain_text('Needs a check')
        elif what == ABSENCE:
            expect(self.page.locator('.app-footer')).to_contain_text('1 must fix' if checked else 'Needs a check')
            expect(self.page.locator('#main')).to_contain_text(re.compile('leave', re.I))
        else:  # it covers the same days
            expect(self.page.locator('.app-footer')).to_contain_text('1 other draft')


@pytest.fixture
def desk(browser, live_server, h, store):
    opened = []
    yield lambda: opened.append(Desk(browser, live_server, h, store)) or opened[-1]
    for one in opened:
        one.close()


SCOPE = {RULE: 'rules', ABSENCE: 'availability', DRAFT: 'workspace'}


@pytest.mark.parametrize('what', [RULE, ABSENCE, DRAFT])
@pytest.mark.parametrize('order', ['no_edit_of_mine', 'long_after_my_edit', 'before_my_undo', 'during_my_undo', 'after_my_undo'])
def test_a_colleagues_named_change_is_read_around_an_edit_of_ones_own(desk, order, what):
    d = desk()
    if order == 'no_edit_of_mine':
        d.change(what)
    elif order == 'long_after_my_edit':
        d.undo()
        d.settle()
        d.page.clock.run_for(61_000)
        d.settle()
        d.change(what)
    elif order == 'during_my_undo':  # sent, not yet taken: the colleague's pulse reaches the page while it saves
        held = []
        d.page.route('**/api/commands', lambda route: held.append(route))
        d.page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()
        wait_held(d.page, held)
        d.change(what)
        with d.page.expect_response(lambda r: r.url.endswith('/api/commands')):
            held[0].continue_()
        d.keys.append(held[0].request.headers['idempotency-key'])
        d.page.unroute('**/api/commands')
        d.settle()
        d.page.clock.run_for(11_000)  # a pulse kept while saving is applied at the page's 10 s check
    else:  # its pulse reaches the page only after the reply of my own Undo
        d.hold()
        if order == 'after_my_undo':
            d.undo()
        d.change(what)
        if order == 'before_my_undo':
            d.undo()
        d.release()
    d.shows(what, checked=order in {'before_my_undo', 'during_my_undo'})


def rota_reads(d):
    return re.compile(r'/api/workspaces/' + d.id + r'(/parts.*|\?.*)?$')


def refusal(status, code):
    return {'status': status, 'json': {'error': {'code': code, 'message': 'Synthetic failure.'}}}


ROTA_LIST = re.compile(r'/api/workspaces\?')


def unlisted(d):
    """The list of rotas no longer names the open one, as when it is not this person's to read any more."""
    def reply(route):
        answer = route_fetch(route)
        body = answer.json()
        route.fulfill(response=answer, json={**body, 'workspaces': [w for w in body['workspaces'] if w['id'] != d.id]})
    d.page.route(ROTA_LIST, reply)


def types(d):
    d.page.get_by_role('button', name='Send feedback', exact=True).click()
    d.page.locator('dialog[open] textarea').first.press_sequentially('My own words')


def given_back(d):
    """The words someone typed, and no other window."""
    given = d.page.get_by_role('dialog', name='What you typed', exact=True)
    expect(given.get_by_role('textbox')).to_have_value('My own words')
    expect(d.page.locator('dialog[open]')).to_have_count(1)


def nothing_stays(d):
    expect(d.page.locator('#schedule-view .pchip')).to_have_count(0)
    expect(d.page.locator('#main > .stale-banner')).to_have_count(0)
    expect(d.page.locator('.rota-decisions [data-step]')).to_have_count(0)
    expect(d.page.locator('.app-footer .health-pill')).to_have_count(0)
    expect(d.page.locator('body')).not_to_contain_text('Synthetic rota')


def unreadable(d, status, code):
    """Every read of the open rota is refused from now on, then a colleague's change asks for one."""
    d.page.route(rota_reads(d), lambda route: route.fulfill(**refusal(status, code)))
    d.change(ABSENCE)
    d.settle()
    return lambda: d.page.unroute(rota_reads(d))


@pytest.mark.parametrize('status,code,then', [(503, 'DATABASE_UNAVAILABLE', 'periodic_check'), (500, 'INTERNAL_ERROR', 'retry'),
                                              (500, 'INTERNAL_ERROR', 'next_change')])
def test_a_rota_that_cannot_be_read_again_stays_on_screen_as_possibly_old(desk, status, code, then):
    """The rota shown stays usable under "Couldn't refresh", never an empty page beside a footer that still counts. The footer
    says the same, and Submit waits. A server that was only unavailable is asked again by the page itself."""
    d = desk()
    grid = d.page.locator('#main .planner-main').element_handle()
    chips = d.page.locator('#schedule-view .pchip').count()
    submit, footer = d.page.locator('.rota-decisions [data-step]'), d.page.locator('.app-footer')
    expect(submit).not_to_have_attribute('aria-disabled', 'true')
    readable = unreadable(d, status, code)
    banner = d.page.locator('#main > .stale-banner')
    expect(banner).to_contain_text('Couldn’t refresh · showing data from')
    assert grid.evaluate("g => g === document.querySelector('#main .planner-main:not([inert])')")
    assert chips and d.page.locator('#schedule-view .pchip').count() == chips
    expect(footer).to_contain_text('May be out of date')
    expect(submit).to_have_attribute('aria-disabled', 'true')
    expect(submit).to_have_attribute('data-tip', 'Couldn’t refresh this rota. Retry first.')
    readable()
    if then == 'periodic_check':
        d.page.clock.run_for(61_000)
    elif then == 'retry':
        banner.get_by_role('button', name='Retry', exact=True).click()
    else:
        d.change(RULE)
    d.shows(ABSENCE)
    expect(banner).to_have_count(0)
    expect(footer).not_to_contain_text('May be out of date')


@pytest.mark.parametrize('status,code,then', [(500, 'INTERNAL_ERROR', 'retry'), (500, 'INTERNAL_ERROR', 'reconnect'),
                                              (503, 'DATABASE_UNAVAILABLE', 'periodic_check')])
def test_a_refresh_that_finds_nothing_new_lifts_what_the_failed_one_held(desk, status, code, then):
    """Nobody changed anything: the page is read again all the same, and nobody stays locked out of Submit."""
    d = desk()
    submit, footer = d.page.locator('.rota-decisions [data-step]'), d.page.locator('.app-footer')
    said, read = footer.locator('.page-status').inner_text(), []
    d.page.route(rota_reads(d), lambda route: route.fulfill(**refusal(status, code)))
    reconnect(d.page)
    d.settle()
    expect(footer).to_contain_text('May be out of date')
    expect(submit).to_have_attribute('aria-disabled', 'true')
    d.page.unroute(rota_reads(d))
    d.page.on('response', lambda r: rota_reads(d).search(r.url) and read.append(r.status))
    if then == 'periodic_check':
        d.page.clock.run_for(61_000)
    elif then == 'retry':
        d.page.locator('#main > .stale-banner').get_by_role('button', name='Retry', exact=True).click()
    else:
        reconnect(d.page)  # within five seconds of the last try: the read is put off till then (read_again.ts), never dropped
        d.page.clock.run_for(5_000)
    d.settle()
    assert read and set(read) <= {200, 304}
    expect(d.page.locator('#main > .stale-banner')).to_have_count(0)
    expect(submit).not_to_have_attribute('aria-disabled', 'true')
    expect(submit).not_to_have_attribute('data-tip', re.compile('refresh this rota'))
    assert footer.locator('.page-status').inner_text() == said


def test_the_fix_list_kept_after_a_failed_refresh_holds_submit_too(desk):
    d = desk()
    navigate(d.page, f'schedule/issues?draft={d.id}')
    submit, footer = d.page.locator('.fix-bar [data-step]'), d.page.locator('.app-footer')
    expect(submit).not_to_have_attribute('aria-disabled', 'true')
    d.settle()
    reads = re.compile(r'/api/(me|catalogues|workspaces/.*)(\?.*)?$')  # every read of the refresh
    d.page.route(reads, lambda route: route.fulfill(**refusal(500, 'INTERNAL_ERROR')))
    reconnect(d.page)
    d.settle()
    expect(footer).to_contain_text('May be out of date')
    expect(submit).to_have_attribute('aria-disabled', 'true')
    expect(submit).to_have_attribute('data-tip', 'Couldn’t refresh this rota. Retry first.')
    d.page.unroute(reads)
    d.page.locator('#main > .stale-banner').get_by_role('button', name='Retry', exact=True).click()
    d.settle()
    expect(d.page.locator('#main > .stale-banner')).to_have_count(0)
    expect(submit).not_to_have_attribute('aria-disabled', 'true')
    expect(footer).not_to_contain_text('May be out of date')


@pytest.mark.parametrize('status,code', [(403, 'FORBIDDEN'), (404, 'NOT_FOUND')])
@pytest.mark.parametrize('typing', [False, True], ids=['reading', 'typing'])
def test_nothing_stays_of_a_rota_that_may_no_longer_be_read(desk, status, code, typing):
    """Not even while someone types: the words are theirs and are given back alone, without the rota."""
    d = desk()
    assert d.page.locator('#schedule-view .pchip').count()
    if typing:
        held = []
        d.page.route(rota_reads(d), lambda route: held.append(route))
        d.change(ABSENCE)
        d.page.clock.run_for(500)
        wait_held(d.page, held)
        types(d)
        d.page.route(rota_reads(d), lambda route: route.fulfill(**refusal(status, code)))
        for route in held:
            route.fulfill(**refusal(status, code))
        given_back(d)
    else:
        unreadable(d, status, code)
    nothing_stays(d)


def test_a_window_opened_after_the_rota_was_refused_does_not_keep_it(desk):
    d = desk()
    held, later = [], re.compile(r'/api/schedule/sessions')  # read after the rota
    d.page.route(later, lambda route: held.append(route))
    unlisted(d)
    d.page.route(rota_reads(d), lambda route: route.fulfill(**refusal(403, 'FORBIDDEN')))
    d.change(ABSENCE)
    d.page.clock.run_for(500)
    wait_held(d.page, held)
    types(d)
    d.page.route(later, lambda route: route.continue_())
    for route in held:
        route.continue_()
    given_back(d)
    nothing_stays(d)


def open_again(d, way, *reads):
    """The rota's page left and opened again: shown at once from the replies kept, which are asked for again (`reads`: held)."""
    navigate(d.page, 'home')
    d.settle()
    d.page.clock.run_for(6_000)  # a reply checked in the last 5 s is shown without asking again
    def hold(read):
        at = []
        d.page.route(read, lambda route: at.append(route))
        return at
    held = [hold(read) for read in reads]
    if way == 'back':
        d.page.go_back()
    else:
        d.page.locator('nav [data-route="schedule"]').click()
    expect(d.page.locator('#schedule-view .pchip').first).to_be_visible()
    for at in held:
        wait_held(d.page, at)
    return held


@pytest.mark.parametrize('status,code,way,typing', [
    (403, 'FORBIDDEN', 'link', False), (404, 'NOT_FOUND', 'back', False), (403, 'FORBIDDEN', 'back', True), (404, 'NOT_FOUND', 'link', True)])
def test_nothing_stays_of_a_kept_rota_refused_when_its_page_opens_again(desk, status, code, way, typing):
    """A list that fails after the refusal does not hide it, and neither Back nor a reload brings the rota again."""
    d = desk()
    rota, lists = open_again(d, way, rota_reads(d), ROTA_LIST)
    if typing:
        types(d)
    d.page.route(rota_reads(d), lambda route: route.fulfill(**refusal(status, code)))
    d.page.route(ROTA_LIST, lambda route: route.continue_()) if way == 'back' else unlisted(d)
    for route in rota:
        with d.page.expect_response(route.request.url):
            route.fulfill(**refusal(status, code))
    for route in lists:
        route.fulfill(**refusal(500, 'INTERNAL_ERROR'))
    if typing:
        given_back(d)
        d.page.keyboard.press('Escape')
    nothing_stays(d)
    navigate(d.page, 'home')
    d.settle()
    d.page.go_back()
    d.settle()
    nothing_stays(d)
    d.page.reload()
    d.settle()
    nothing_stays(d)


def test_a_list_refused_beside_a_kept_rota_is_not_the_rota(desk):
    """The refusal is said on the page, and what someone types stays with it (#4263)."""
    d = desk()
    lists, = open_again(d, 'back', ROTA_LIST)
    types(d)
    d.page.route(ROTA_LIST, lambda route: route.fulfill(**refusal(403, 'FORBIDDEN')))
    for route in lists:
        route.fulfill(**refusal(403, 'FORBIDDEN'))
    expect(d.page.locator('#main > .redraw-failed')).to_be_visible()
    expect(d.page.locator('dialog[open] textarea').first).to_have_value('My own words')
    assert d.page.locator('#schedule-view .pchip').count()


@pytest.mark.parametrize('what,order', [(RULE, 'before'), (RULE, 'after'), (ABSENCE, 'before'), (DRAFT, 'after')])
def test_a_change_nobody_names_is_read_beside_an_edit_of_ones_own(desk, order, what):
    """The pulse of my own edit names only that edit, yet carries the newest counters."""
    d = desk()
    if order == 'before':
        d.change(what, named=False)
    d.undo()
    if order == 'after':
        d.change(what, named=False)
    d.settle()
    d.page.clock.run_for(61_000)  # at the latest the page's own periodic check hears it
    d.shows(what, checked=order == 'before')


@pytest.mark.parametrize('order', ['after_my_undo', 'before_the_command'])
def test_a_rule_change_nobody_names_is_read_beside_a_notice_confirmed(desk, h, order):
    """Confirming a notice does not move the rules: rules that moved beside it are somebody's."""
    with transaction(h.app.state.engine, write=True) as db:
        event = m.Outbox(department_id=h.seed['department_id'], event_key='synthetic', kind='request', payload={},
                         state='available_in_app', next_attempt_at=m.now())
        db.add(event)
        db.flush()
        notice = m.Notification(outbox_id=event.id, identity_id=h.seed['identities']['coordinator'], title='Synthetic notice',
                                message='Synthetic')
        db.add(notice)
        db.flush()
        confirm = ['notification.ack', {'reason': 'Read'}, notice.id, notice.revision]
    d = desk()
    if order == 'after_my_undo':  # after its reply, before its pulse read the counters
        d.saves(lambda: d.page.evaluate(SEND, confirm))
        d.settle()
        d.hold()
        d.undo()
        d.settle()
        d.change(RULE, named=False)
        pulse = h.get('coordinator', '/api/pulse')
        d.release({key: pulse[key] for key in ('input_revision', 'availability_revision')})
    else:
        d.change(RULE, named=False)
        d.saves(lambda: d.page.evaluate(SEND, confirm))
    d.settle()
    d.page.clock.run_for(61_000)
    d.shows(RULE)


@pytest.mark.parametrize('what', [None, DRAFT])
def test_a_periodic_check_answered_before_my_edit_and_heard_after_it(desk, what):
    """It is older than the page: it reads nothing again, unless it says somebody else saved before me."""
    d, late, answers = desk(), [], []
    if what:
        d.change(what, named=False)

    def first_is_late(route):
        if late:
            route.continue_()
        else:
            late.append(route)
            answers.append(route_fetch(route))

    d.page.route('**/api/pulse', first_is_late)
    for _ in range(7):  # no further than that check: held for a minute, the page would give it up
        if not late:
            run_checks(d.page, 1, held=late)
    wait_held(d.page, answers)
    d.undo()
    d.settle(held=late)
    d.reads.clear()
    late[0].fulfill(response=answers[0])
    d.settle()
    checks = d.checks
    run_checks(d.page)
    d.settle()
    assert d.checks > checks
    if what:
        d.shows(what)
    else:
        assert not d.reads


def test_a_new_draft_is_shown_after_a_dialog_was_opened_while_it_was_read(desk):
    d, held, lists = desk(), [], re.compile(r'/api/workspaces\?')
    d.page.route(lists, lambda route: held.append(route))
    d.change(DRAFT)
    d.page.clock.run_for(500)
    wait_held(d.page, held)
    d.page.keyboard.press('Control+k')
    expect(d.page.locator('dialog[open]')).to_be_visible()
    for route in held:
        route.continue_()
    d.page.unroute(lists)
    d.settle()
    expect(d.page.locator('.app-footer')).not_to_contain_text('other draft')
    d.page.keyboard.press('Escape')
    expect(d.page.locator('dialog[open]')).to_have_count(0)
    d.page.clock.run_for(11_000)  # what a dialog held back is applied at the page's 10 s check
    d.shows(DRAFT)


@pytest.mark.parametrize('second', ['while_the_menu_is_open', 'just_after_it_closed'])
def test_changes_of_two_kinds_held_back_by_an_open_menu_are_both_read(desk, h, second):
    d = desk()
    toolbar(d.page.locator('#main'), 'Filter')
    d.reads.clear()
    department = h.get('admin', '/api/me')['department']
    d.colleague_saves('settings', 'department.display', {'names_default': 'short', 'reason': 'Synthetic'}, department['id'], department['revision'])
    d.settle()
    assert '/api/me' not in d.reads
    if second == 'just_after_it_closed':  # in one step, or the 10 s check would apply the first in between
        d.hold()
        d.change(RULE)
        d.page.evaluate("""() => {document.querySelector('button.dt-tool[aria-expanded=true]').click();
            if (document.querySelector('.popover')) throw Error('The menu is still open'); window.live.release();}""")
    else:
        d.change(RULE)
        d.settle()
        close_popover(d.page)
        d.page.clock.run_for(11_000)
    d.shows(RULE)
    assert '/api/me' in d.reads  # the settings
    assert '/api/catalogues' in d.reads  # the rules


def test_ones_own_edits_read_no_more_than_the_draft(desk):
    """No read for a pulse that names only what this page saved, however many saves follow each other or how often it comes."""
    d = desk()
    d.reads.clear()
    d.undo()
    d.settle()
    one = list(d.reads)
    print('READS one own edit', len(one), sorted(one))
    assert set(one) <= {'/api/workspaces/{rota}', '/api/workspaces/{rota}/parts', '/api/jobs', '/api/schedule/sessions'}
    d.reads.clear()
    d.hold()
    d.undo()
    d.undo()
    d.settle()  # both pulses are here, held back
    drawn, checks = len(d.reads), d.checks
    d.page.evaluate("""() => {const own = window.live.waiting.slice(); window.live.release(); own.reverse().forEach(window.live.app);}""")
    d.settle()
    run_checks(d.page)
    d.settle()
    assert d.checks > checks  # the page asked for a pulse after them and had its answer: nothing is still to come
    print('READS two quick own edits', drawn, 'then their pulses, twice and out of order', len(d.reads) - drawn, sorted(d.reads[drawn:]))
    assert not d.reads[drawn:]


@pytest.mark.parametrize('screen', ['rules', 'people'])
def test_ones_own_save_on_rules_or_people_is_read_once_more_at_most(browser, live_server, h, screen):
    """Such a save moves what the rules are judged by, and its pulse cannot say that nobody else moved it too."""
    flag(h, legacy=False)
    if screen == 'rules':
        retirement_vote(h, v2_rule(h, 'duty_spacing', [line({'min': {'value': 11, 'level': 'mandatory'}})]), 'No longer needed')
    context, page = sign_in(browser, live_server, 'approver' if screen == 'rules' else 'coordinator')
    reads = []
    try:
        context.add_init_script(PULSES)
        page.reload()
        if screen == 'rules':
            navigate(page, 'rules/duty_spacing')
            rule_action(page, 'Retire rule')
            form, save = page.get_by_role('dialog', name=re.compile('^Retire ')), 'Retire rule'
            form.get_by_label('Reason', exact=True).fill('No longer needed')
        else:
            one = person(h, 1)
            open_person(page, one).get_by_role('button', name=f"Edit {one['display_name']}", exact=True).click()
            form, save = page.get_by_role('dialog', name='Edit person', exact=True), 'Save version'
            form.get_by_label('Job title', exact=True).fill('Updated title')
        page.on('request', lambda r: reads.append(urlsplit(r.url).path) if r.method == 'GET' else None)
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST') as reply:
            form.get_by_role('button', name=save, exact=True).click()
        page.wait_for_function('key => window.live.came.some(c => c.command === key)',
                               arg=reply.value.request.headers['idempotency-key'], timeout=15_000)
        for _ in range(3):
            page.clock.run_for(500)
            reads_settled(page)
        print('READS own save on', screen, len(reads), sorted(reads))
        assert 1 <= reads.count('/api/me') <= 2
        reads.clear()
        with page.expect_response('**/api/pulse'):
            run_checks(page)
        assert '/api/me' not in reads
    finally:
        context.close()


def test_the_same_person_in_another_tab_is_somebody_else(desk):
    d = desk()
    other = d.context.new_page()
    other.goto(d.page.url)
    expect(other.locator('.app-footer .health-pill').first).to_be_visible(timeout=30_000)
    chips = d.page.locator('#schedule-view .pchip')
    d.undo()
    d.settle()
    before = chips.count()
    other.reload()
    expect(other.locator('.app-footer .health-pill').first).to_be_visible(timeout=30_000)
    with other.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'):
        other.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()
    d.settle()
    expect(chips).not_to_have_count(before)


def test_ten_colleagues_saving_together_are_read_together(desk):
    d = desk()
    d.undo()
    d.settle()
    d.hold()
    for n in range(10):
        d.colleague_saves('workspace', 'workspace.create', {'name': f'Colleague rota {n}', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18', 'base_publication_id': None})
    d.settle()
    assert d.page.evaluate("() => new Set(window.live.waiting.flatMap(p => JSON.parse(p).changes || []).map(c => c.scope + c.id)).size") == 10
    d.reads.clear()
    d.release()
    d.settle()
    print('READS ten colleagues', len(d.reads), sorted(d.reads))
    assert d.reads.count('/api/workspaces') <= 2


@pytest.mark.parametrize('kind', ['tag.members', 'catalogue.update:people', 'bulk.apply', 'policy.retire', 'department.settings',
                                  'publication.changes.prepare', 'request.decide', 'workspace.share', 'shift.create', 'reconcile-closures'])
def test_the_update_of_ones_own_save_does_not_draw_the_page_again(browser, live_server, h, kind):
    """The page has the reply already. A second draw under the person would take their place, focus or open field."""
    if kind == 'reconcile-closures':  # the one save beside the command endpoint
        rota = h.workspace()
        role, path, send, args = 'coordinator', '/reconcile-closures', CLOSE, [rota['id'], rota['revision']]
    else:
        change = CASES[kind](h, kind)
        role, path, send, args = change.role, '/api/commands', SEND, [kind.split(':')[0], change.payload, change.target, change.revision]
    context, page = sign_in(browser, live_server, role)
    reads, key = [], None
    try:
        context.add_init_script(PULSES)
        page.reload()
        navigate(page, 'people')
        page.wait_for_function('() => window.live.seen.length > 0', timeout=15_000)
        reads_settled(page)
        page.evaluate('() => {window.live.held = true;}')
        with page.expect_response(lambda r: urlsplit(r.url).path.endswith(path) and r.request.method == 'POST') as reply:
            page.evaluate(send, args)
        assert reply.value.ok, reply.value.text()
        key = reply.value.request.headers['idempotency-key']
        page.wait_for_function('key => window.live.came.some(c => c.command === key)', arg=key, timeout=15_000)
        reads_settled(page)
        page.evaluate("""() => {const main = document.querySelector('#main'), b = window.mine = main.querySelector('table button'); b.focus();
            window.draws = 0;  // every page drawn says so
            new MutationObserver(all => {window.draws += all.length;}).observe(document.body, {subtree: true, attributeFilter: ['data-loaded-tab']});}""")
        page.on('request', lambda r: reads.append(urlsplit(r.url).path) if r.method == 'GET' and '/api/' in r.url else None)
        page.evaluate('() => window.live.release()')
        for _ in range(3):
            page.clock.run_for(500)
            reads_settled(page)
        with page.expect_response('**/api/pulse'):  # nor at the page's periodic check
            run_checks(page)
        again = page.evaluate('() => window.draws')
        print('OWN', kind, 'redraws', again, 'reads', len([r for r in reads if r != '/api/pulse']))
        assert not again and '/api/me' not in reads and '/api/catalogues' not in reads
        assert page.evaluate('() => window.mine.isConnected && document.activeElement === window.mine')
    finally:
        context.close()
