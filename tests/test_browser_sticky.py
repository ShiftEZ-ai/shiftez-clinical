"""Sticky blocks: a page header, a toolbar, a tab bar, a grid's day header or a footer, once its scroll container scrolls,
is one opaque block with what it stacks against — nothing scrolled shows above, under or through it (owner, 21 Oct 2026:
"this happens a lot across many screens"). Every page, tab and first opened item of each role (the overflow sweep's
crawl), the Schedule's layouts with a draft open, the session editor and dialogs, at 1440 and 1280 (and 2000 for the
Schedule; 390 for staff), light and dark. The checks are tests/sticky_guard.js.
STICKY_REPORT=<file>: write every finding there and do not fail. STICKY_SHOTS=<folder>: a screenshot of each state."""
from .browser_seed import seeded
import os
import re
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect

from .test_browser import browser, live_server, sign_in, navigate, open_app, open_rota, pick_view, new_context, planner_tool, retained_grid_scroll_listeners, SCHEDULE_VIEWS  # noqa: F401
from .test_browser_overflow import adversarial, crawl, surfaces, settle

pytestmark = pytest.mark.browser
GUARD = Path(__file__).with_name('sticky_guard.js').read_text(encoding='utf-8')
# selector -> why it may let content show. Keep this short: fix the cause instead.
ALLOW = {}


class Sticky:
    """The overflow sweep's guard interface (check(state)) with the sticky checks."""
    def __init__(self, page, role, widths=(1440, 1280)):
        self.page, self.role, self.widths, self.found = page, role, widths, {}

    def check(self, state, widths=None, height=900, schemes=('light', 'dark'), also=None):
        """`also(page)`: more findings [{kind, where, detail}] in each state (the docked-panel sweep's head checks)."""
        page = self.page
        for width in widths or self.widths:
            page.set_viewport_size({'width': width, 'height': height})
            page.mouse.move(width // 2, 1)
            for scheme in schemes:
                page.emulate_media(color_scheme=scheme)
                settle(page)
                for f in page.evaluate(GUARD, {'allow': list(ALLOW)}) + (also(page) if also else []):
                    self.found.setdefault((state, f['kind'], f['where'], f['detail']), []).append(f'{width}{scheme[0]}')
                if os.getenv('STICKY_SHOTS') and scheme == 'light':
                    folder = Path(os.environ['STICKY_SHOTS']); folder.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(folder / f'{self.role}-{re.sub(r"[^\w]+", "_", state)}-{width}.png'))
        page.set_viewport_size({'width': 1440, 'height': 900})
        page.emulate_media(color_scheme='light')
        settle(page)

    def done(self):
        lines = [f'{self.role} | {state} | {kind} | {where} | {detail} | at {",".join(at)}' for (state, kind, where, detail), at in self.found.items()]
        if os.getenv('STICKY_REPORT'):
            with open(os.environ['STICKY_REPORT'], 'a', encoding='utf-8') as out:
                out.write('\n'.join(lines) + '\n')
            return
        assert not lines, '\n'.join(lines)


@seeded
def busy_draft(h):
    """The overflow sweep's draft (long and Arabic names) with enough sessions that every Schedule layout scrolls."""
    w = adversarial(h)
    people = h.seed['people']
    for day in range(4, 11):
        for k, hour in enumerate((7, 9, 11, 14, 16, 18)):
            w = h.shift(w, f'2026-10-{day:02}T{hour:02}:00:00+02:00', f'2026-10-{day:02}T{hour + 2:02}:00:00+02:00',
                        people=[people[(day + k) % len(people)]], service=k % 2, location=k % 2)['workspace']
    return w


def schedule(page, guard, w):
    """Each layout of the open draft, then the session editor opened from the List (its tabs over a scrolled form)."""
    open_rota(page, w['id'])
    expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
    for view in SCHEDULE_VIEWS:
        if view == 'Year':
            continue
        pick_view(page, view)
        guard.check(f'schedule {view}', widths=(1440, 1280, 2000))
    page.locator('tr.dt-open td strong').first.click()
    page.locator('.wk-panel').get_by_role('button', name='Edit session', exact=True).click()  # the one session panel (S-09)
    editor = page.locator('.dock-panel')
    expect(editor.get_by_role('heading', name='Edit session and participants')).to_be_visible()
    for _ in range(3):  # more people: the form is taller than the panel
        editor.get_by_role('button', name='Add participant', exact=True).click()
    guard.check('session editor')
    editor.get_by_role('button', name='Close panel').click()
    if page.get_by_role('button', name='Discard changes').count():
        page.get_by_role('button', name='Discard changes').click()
    expect(page.locator('.dock-panel')).to_have_count(0)
    # A modal form step by step (its stepper over the scrolling body), on a short window so the body scrolls.
    page.evaluate("localStorage.setItem('rota.prefs', JSON.stringify({forms:'steps'}))")
    navigate(page, 'rules')
    page.get_by_role('button', name='Add rule', exact=True).click()
    dialog = page.get_by_role('dialog', name='Add rule')
    expect(dialog.locator('.stepper-head')).to_be_visible()
    guard.check('add rule dialog, step by step', height=420)
    page.evaluate("localStorage.setItem('rota.prefs', JSON.stringify({forms:'all'}))")
    dialog.get_by_role('button', name='Close dialog').click()
    expect(dialog).to_have_count(0)


def test_the_guard_finds_a_gap_a_cover_and_a_lost_header(browser):
    """The guard itself: a tab bar under a scroll container's padding (on the page and in an open modal dialog), a row
    painted over a header, a header trapped in an inner overflow box, each reported; the same blocks done right are not."""
    context = new_context(browser)
    page = context.new_page()
    head = 'position:sticky;top:0;height:30px;background:#fff'
    rows = ''.join(f'<p style="margin:0;height:40px">row {k}</p>' for k in range(40))
    try:
        page.set_content(f'''<body style="margin:0">
            <div id=gap style="height:300px;overflow:auto;padding-top:16px"><div class=t1 style="{head}">tabs</div>{rows}</div>
            <div id=ok style="height:300px;overflow:auto;padding-top:16px"><div class=t2 style="{head};top:-16px">tabs</div>{rows}</div>
            <div id=cover style="height:300px;overflow:auto"><div class=t3 style="{head}">tabs</div><p style="position:relative;z-index:5;margin:0;height:900px;background:#eee">over</p></div>
            <div id=lost style="height:300px;overflow:auto"><div style="overflow-x:auto"><div class=t4 style="{head}">head</div>{rows}</div></div></body>''')
        found = {(f['kind'], f['where'].split('.')[-1]) for f in page.evaluate(GUARD, {'allow': []})}
        assert found == {('gap', 't1'), ('covered', 't3'), ('lost', 't4')}, found
        # The same gap inside an open modal dialog (its body scrolls under the dialog head) is reported too.
        page.set_content(f'''<body style="margin:0"><dialog style="padding:0;width:400px">
            <header style="height:40px">Head</header>
            <div id=body style="height:300px;overflow:auto;padding-top:16px"><div class=t5 style="{head}">steps</div>{rows}</div></dialog></body>''')
        page.evaluate("document.querySelector('dialog').showModal()")
        found = {(f['kind'], f['where'].split('.')[-1]) for f in page.evaluate(GUARD, {'allow': []})}
        assert found == {('gap', 't5')}, found
    finally:
        context.close()


# The initial fitting of a redraw has finished (or no put-back is active).
PUT_BACK_DONE = "() => !document.querySelector('#main[data-placing-scroll]')"
# Arms the next redraw: at the first animation frame after the swap, hide and show the grid in one script turn.
# Reading while hidden forces the clamp. The scroll event arrives after the grid's range has already returned.
CLAMP_AFTER_REDRAW = """() => { window.clampedAfterRedraw = new Promise(done => {
  const old = document.querySelector('.planner-main .wk-scroller');
  new MutationObserver((_, seen) => {
    const g = document.querySelector('.planner-main .wk-scroller');
    if (!g || g === old) return;
    seen.disconnect();
    requestAnimationFrame(() => { const grid = g.firstElementChild;
      grid.style.setProperty('display', 'none');
      const top = g.scrollTop;
      grid.style.removeProperty('display'); done(top); });
  }).observe(document.querySelector('#main'), {childList: true, subtree: true}); }); }"""
# Chromium can coalesce the layout clamp and its restoration before it queues a scroll event. Queue a trusted event
# with a native move and return to the original offset before clamping, bypassing the planner's explicit scroll handling.
CLAMP_WITH_QUEUED_SCROLL = """(g, key) => {
  const before = g.scrollTop, range = g.scrollHeight - g.clientHeight;
  const scroll = top => Element.prototype.scrollTo.call(g, {top, behavior: 'instant'});
  scroll(Math.floor(before / 2));
  const nudged = g.scrollTop;
  scroll(before);
  const child = g.firstElementChild;
  child.style.setProperty('display', 'none');
  const short = g.scrollTop;
  child.style.removeProperty('display');
  const regrown = g.scrollHeight - g.clientHeight;
  g.addEventListener('scroll', e => {
    window[key] = {before, nudged, range, short, regrown, deliveredRange: g.scrollHeight - g.clientHeight,
      trusted: e.isTrusted, placing: g.closest('#main').hasAttribute('data-placing-scroll')};
  }, {once: true});
}"""
# Clamp the replacement grid in the same callback that clears the put-back marker, before the queued event can run.
LATE_CLAMP = """() => {
  const clamp = """ + CLAMP_WITH_QUEUED_SCROLL + """;
  const main = document.querySelector('#main'), grid = () => main.querySelector('.wk-scroller'), old = grid();
  main.removeAttribute = function (name) {
    const g = grid();
    if (name === 'data-placing-scroll' && this.hasAttribute(name) && g && g !== old) {
      delete main.removeAttribute;
      clamp(g, 'lateClamp');
    }
    return Element.prototype.removeAttribute.call(this, name);
  };
}"""
# Every input that ends a put-back (app.ts plannerScroll), heard from here on, for a timeout's report.
HEAR_INPUT = """() => { window.inputsHeard = [];
  for (const type of ['wheel', 'pointerdown', 'keydown', 'touchstart'])
    document.addEventListener(type, e => window.inputsHeard.push([type, e.isTrusted, e.target?.className || e.target?.nodeName]), {capture: true}); }"""


def put_back(page, at):
    """Waits for the grid's scroll to be put back at `at` (within a pixel's rounding), then marks that grid. A timeout says
    what the page holds: whether the grid is the one last put back or a new one, where it is, the planner column's scroll
    (top, left and their ranges), the view shown and every input heard since the test began listening (HEAR_INPUT)."""
    try:
        page.wait_for_function("at => Math.abs((document.querySelector('.planner-main .wk-scroller')?.scrollTop ?? -9) - at) <= 1", arg=at)
    except PlaywrightTimeoutError:
        held = page.evaluate("""() => { const g = document.querySelector('.planner-main .wk-scroller'), m = document.querySelector('.planner-main');
          return g && m && {top: g.scrollTop, range: g.scrollHeight - g.clientHeight, same: g.hasAttribute('data-put-back'),
            column: [m.scrollTop, m.scrollLeft, m.scrollHeight - m.clientHeight, m.scrollWidth - m.clientWidth],
            view: document.querySelector('#schedule-view')?.dataset.viewKey, inputs: window.inputsHeard}; }""")
        raise AssertionError(f'the grid was not put back at {at}: {held}') from None
    page.locator('.planner-main .wk-scroller').evaluate("g => g.setAttribute('data-put-back', '')")


def move_during_fit(grid, start, move, arg=None):
    """Make a real move on the next grid as soon as both restored coordinates are visible."""
    grid.evaluate("""(old, [start, arg]) => {
      const move = """ + move + """;
      const main = document.querySelector('#main'), mounted = new MutationObserver(() => {
        const g = main.querySelector('.wk-scroller');
        if (!g || g === old) return;
        mounted.disconnect();
        function ready() {
          if (!main.hasAttribute('data-placing-scroll')) { window.fitMove = {missed: true}; return; }
          if (Math.abs(g.scrollLeft - start[0]) <= 1 && Math.abs(g.scrollTop - start[1]) <= 1) window.fitMove = move(g, arg);
          else requestAnimationFrame(ready);
        }
        ready();
      });
      mounted.observe(main, {childList: true, subtree: true});
    }""", [start, arg])


@pytest.mark.parametrize('view', ['Week', 'Month'])
def test_the_grid_keeps_its_scroll_across_a_redraw(browser, live_server, h, view):
    """The week and month grids scroll themselves (under the toolbar): a redraw (here a search) keeps where they were;
    another rota starts at the top."""
    w = busy_draft(h)
    other = h.workspace('Another rota', '2026-11-01', '2026-11-29')
    for day in range(1, 8):
        for k, hour in enumerate((7, 9, 11, 14, 16, 18)):
            other = h.shift(other, f'2026-11-{day:02}T{hour:02}:00:00+02:00', f'2026-11-{day:02}T{hour + 2:02}:00:00+02:00', service=k % 2, location=k % 2)['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        whole, windows = [], []
        if view == 'Month':
            workspace = '/api/workspaces/' + w['id']

            def record_read(request):
                url = urlsplit(request.url)
                if url.path not in (workspace, workspace + '/parts'):
                    return
                query = parse_qs(url.query)
                if url.path == workspace and query.get('view') == ['schedule']:
                    whole.append(url.path)
                if url.path.endswith('/parts') and query.get('part') == ['shifts'] and 'start' in query and 'end' in query:
                    windows.append((query['start'][0], query['end'][0]))

            page.on('request', record_read)
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        windows.clear()
        pick_view(page, view)
        grid = page.locator('.planner-main .wk-scroller')
        if view == 'Month':
            headers = grid.locator('.mo-wk > .wk-day[data-rk]')
            days = headers.evaluate_all("heads => heads.map(h => JSON.parse(h.dataset.rk).day)")
            assert len(days) > 7, 'the Month grid shows more than a week'
            month = days[0], (date.fromisoformat(days[-1]) + timedelta(days=1)).isoformat()
            assert month in windows, (month, windows)
        page.set_viewport_size({'width': 1440, 'height': 600})
        page.evaluate(HEAR_INPUT)
        page.wait_for_function(PUT_BACK_DONE)
        # The scroll position as the browser holds it (it may be fractional): compared within a pixel's rounding.
        at = grid.evaluate('g => { g.scrollTop = Math.floor((g.scrollHeight - g.clientHeight) / 2); return g.scrollTop; }')
        assert at > 40, 'the grid scrolls itself'
        old = grid.element_handle()
        page.get_by_role('searchbox').first.fill('Extended')
        page.wait_for_function('old => !old.isConnected', arg=old)
        expect(page.locator('.planner-main .wk-scroller')).to_have_count(1)
        # Put back once the redrawn grid has its height (its fitting runs a frame later): a state, waited for, within a
        # pixel's rounding (the browser may hold a fractional position).
        put_back(page, at)
        # Content growing above the place put back (a row the fitting makes taller) and shrinking again moves nothing: the
        # grid has no scroll anchoring, which moved it under the put-back and so ended it (first attempts lost it there).
        moved = page.locator('.planner-main .wk-scroller').evaluate("""g => new Promise(done => {
          const frames = (n, then) => n ? requestAnimationFrame(() => frames(n - 1, then)) : then();
          const above = document.createElement('div'); above.style.setProperty('height', '80px'); g.prepend(above);
          frames(2, () => { const grown = g.scrollTop; above.remove(); frames(2, () => done([grown, g.scrollTop])); });
        })""")
        assert all(abs(top - at) <= 1 for top in moved), moved
        # Move the enclosing column sideways without input. Its new position must survive the inner grid's collapse.
        column = page.locator('.planner-main')
        side = column.evaluate("""m => {
          const wide = document.createElement('div'); wide.dataset.wide = '';
          for (const [k, v] of [['flex', 'none'], ['width', `${m.clientWidth * 2}px`], ['height', '0']]) wide.style.setProperty(k, v);
          m.append(wide); m.scrollLeft = 40; return m.scrollLeft; }""")
        assert side > 1, 'the planner column scrolls'
        # A slower reflow (a loaded runner's fitting lands frames later) collapses the grid, clamping it to the top, and
        # then gives its height back: the scroll is put back again, however many frames later it comes (a size hook).
        clamped = page.locator('.planner-main .wk-scroller').evaluate("""g => new Promise(done => {
          const frames = (n, then) => n ? requestAnimationFrame(() => frames(n - 1, then)) : then();
          frames(6, () => { g.firstElementChild.style.setProperty('display', 'none');
            frames(2, () => { const top = g.scrollTop; g.firstElementChild.style.removeProperty('display'); done(top); }); });
        })""")
        assert clamped == 0, 'the collapsed grid clamps its scroll'
        put_back(page, at)
        assert abs(column.evaluate('m => m.scrollLeft') - side) <= 1
        column.locator(':scope > [data-wide]').evaluate('wide => wide.remove()')
        # The grid's own room grows (the page around it laid out later) while what it holds, the boxes around it and every
        # scrollbar keep their size (its layout clips it), clamping its scroll short of the place, and is then given back:
        # the scroll is put back (the scroller's own size is watched, not only what it holds).
        page.wait_for_function(PUT_BACK_DONE)
        roomy = page.locator('.planner-main .wk-scroller').evaluate("""g => new Promise(done => {
          const frames = (n, then) => n ? requestAnimationFrame(() => frames(n - 1, then)) : then();
          const room = g.closest('.wk-layout'), short = Math.floor(g.scrollTop / 2);
          room.style.setProperty('overflow', 'clip');
          g.style.setProperty('max-height', `${g.offsetHeight + g.scrollHeight - g.clientHeight - short}px`);
          frames(2, () => { const top = g.scrollTop; g.style.removeProperty('max-height');
            frames(2, () => { room.style.removeProperty('overflow'); done(top); }); });
        })""")
        assert roomy < at - 1, 'the roomier grid clamps its scroll'
        put_back(page, at)
        # Clearing the search redraws the grid. Hide and show its content within one frame, so a size observer sees
        # the grid only after the range has returned.
        page.evaluate(CLAMP_AFTER_REDRAW)
        page.get_by_role('searchbox').first.fill('')
        assert page.evaluate('window.clampedAfterRedraw') == 0, 'the grid hidden during the redraw clamps its scroll'
        put_back(page, at)
        # Queue a native scroll before landing. It arrives after the clamp and handoff, with the range already back.
        # A second redraw must carry the resting position even after this event.
        page.evaluate(LATE_CLAMP)
        page.get_by_role('searchbox').first.fill('Extended')
        page.wait_for_function('() => window.lateClamp')
        late = page.evaluate('window.lateClamp')
        assert abs(late['before'] - at) <= 1 and late['short'] == 0, late
        assert late['regrown'] == late['range'] and late['deliveredRange'] >= at, late
        assert 0 < late['nudged'] < late['before'] and late['trusted'] and not late['placing'], late
        put_back(page, at)
        grid.evaluate(CLAMP_WITH_QUEUED_SCROLL, 'settledClamp')
        page.wait_for_function('() => window.settledClamp')
        settled = page.evaluate('window.settledClamp')
        assert abs(settled['before'] - at) <= 1 and settled['short'] == 0 and settled['deliveredRange'] >= at, settled
        assert 0 < settled['nudged'] < settled['before'] and settled['trusted'] and not settled['placing'], settled
        put_back(page, at)
        old = grid.element_handle()
        page.get_by_role('searchbox').first.fill('')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, at)
        if view == 'Month':
            assert not whole, 'Month must stay on its date window throughout the redraws'
        # Another rota is another view: it starts at the top.
        old = page.locator('.planner-main .wk-scroller').element_handle()
        open_rota(page, other['id'])
        page.wait_for_function('old => !old.isConnected', arg=old)
        grid = page.locator('.planner-main .wk-scroller')
        assert grid.evaluate('g => g.scrollHeight - g.clientHeight') > at, 'it could be scrolled as far'
        assert grid.evaluate('g => g.scrollTop') == 0
    finally:
        context.close()


def test_the_grid_keeps_the_latest_scroll_around_a_redraw(browser, live_server, h):
    """The scroll put back is never older than the last one made: a scroll made while a redraw loads is the one kept,
    and a size change after a redraw does not undo a scroll made since (the page's own scrolls fire no input event).
    Leaving the Schedule and coming back to the same view does not bring an earlier visit's place back."""
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        page.set_viewport_size({'width': 1440, 'height': 600})
        page.wait_for_function(PUT_BACK_DONE)
        # Scrolled as a redraw starts (the page drops its loaded mark then), before the redrawn grid is swapped in.
        page.evaluate("""() => { window.scrolledAt = new Promise(done => new MutationObserver((_, seen) => {
          const main = document.querySelector('#main'), g = document.querySelector('.planner-main .wk-scroller');
          if (main.hasAttribute('data-loaded-view')) return;
          seen.disconnect(); window.scrolledGrid = g;
          g.scrollTop = Math.floor((g.scrollHeight - g.clientHeight) / 2); done(g.scrollTop);
        }).observe(document.querySelector('#main'), {attributes: true, attributeFilter: ['data-loaded-view']})); }""")
        page.get_by_role('searchbox').first.fill('Extended')
        at = page.evaluate('window.scrolledAt')
        assert at > 40, 'the grid scrolls itself'
        page.wait_for_function('() => !window.scrolledGrid.isConnected')
        page.wait_for_function("at => Math.abs((document.querySelector('.planner-main .wk-scroller')?.scrollTop ?? -9) - at) <= 1", arg=at)
        # A scroll made after the redraw's put-back has landed, then a size change (the window; a panel opening does the
        # same to the grid).
        page.wait_for_function(PUT_BACK_DONE)
        moved = page.locator('.planner-main .wk-scroller').evaluate('g => { g.scrollTop = 10; return g.scrollTop; }')
        page.set_viewport_size({'width': 1300, 'height': 600})
        top = page.evaluate("""() => new Promise(done => {
          const frames = n => n ? requestAnimationFrame(() => frames(n - 1)) : done(document.querySelector('.planner-main .wk-scroller').scrollTop);
          frames(6); })""")
        assert abs(top - moved) <= 1, 'a size change put an older scroll back'
        # A redraw puts that place back (a put-back still placing, before landing), then the person leaves the Schedule
        # and comes back to the same view: leaving before landing ends the put-back and releases the outgoing grid,
        # so returning starts at the top and a redraw after scrolling keeps the new place, never the earlier visit's.
        shown = page.evaluate("() => [location.hash.slice(1), document.querySelector('#schedule-view').dataset.viewKey]")
        page.evaluate("""() => {
          const main = document.querySelector('#main'), old = main.querySelector('.wk-scroller');
          window.leftBeforeLanding = null;
          window.outgoingGrid = null;
          const seen = new MutationObserver(() => {
            const g = main.querySelector('.wk-scroller');
            if (!g || g === old) return;
            seen.disconnect();
            window.outgoingGrid = g;
            window.leftBeforeLanding = {placing: main.hasAttribute('data-placing-scroll'), top: g.scrollTop};
            location.hash = 'rules';
          });
          seen.observe(main, {childList: true, subtree: true});
        }""")
        page.get_by_role('searchbox').first.fill('')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'rules', timeout=20000)
        left = page.evaluate('window.leftBeforeLanding')
        assert left and left['placing'] is True and abs(left['top'] - moved) <= 1, left
        assert page.evaluate(PUT_BACK_DONE), 'leaving before landing kept data-placing-scroll on #main'
        cdp = page.context.new_cdp_session(page)
        try:
            outgoing = cdp.send('Runtime.evaluate', {'expression': 'window.outgoingGrid'})['result']['objectId']
            outgoing_scroll = sum(l['type'] == 'scroll' for l in cdp.send('DOMDebugger.getEventListeners', {'objectId': outgoing})['listeners'])
        finally:
            cdp.detach()
            page.evaluate('delete window.outgoingGrid')
        assert outgoing_scroll == 0, f'leaving before landing retained {outgoing_scroll} scroll listener(s) on the outgoing grid'
        navigate(page, shown[0])
        assert page.evaluate("() => document.querySelector('#schedule-view').dataset.viewKey") == shown[1], 'the same view again'
        page.wait_for_function(PUT_BACK_DONE)
        assert page.locator('.planner-main .wk-scroller').evaluate('g => g.scrollTop') == 0, 'returning after leaving must start at the top'
        mine = page.locator('.planner-main .wk-scroller').evaluate('g => { g.scrollTop = 30; return g.scrollTop; }')
        assert abs(mine - moved) > 1, 'a new place, not the one before leaving'
        old = page.locator('.planner-main .wk-scroller').element_handle()
        page.get_by_role('searchbox').first.fill('Extended')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        top = page.locator('.planner-main .wk-scroller').evaluate('g => g.scrollTop')
        assert abs(top - mine) <= 1, f'the place before leaving was put back over the new one: {top}'
        grid = page.locator('.planner-main .wk-scroller')
        move_during_fit(grid, [grid.evaluate('g => g.scrollLeft'), mine], 'g => { g.scrollTop = 10; return {top: g.scrollTop}; }')
        page.get_by_role('searchbox').first.fill('')
        page.wait_for_function('() => window.fitMove')
        assert page.evaluate('window.fitMove') == {'top': 10}
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, 10)
        # Sign out in another tab while this grid is idle. Read its actual listener before and after detachment.
        other = open_app(context, live_server)
        account = other.get_by_role('button', name=re.compile(r'^Account menu, '))
        expect(account).to_be_visible()
        scroll_listeners = retained_grid_scroll_listeners(page)
        assert scroll_listeners(), 'the idle grid has an active scroll restore'
        account.click()
        other.get_by_role('menuitem', name='Sign out', exact=True).click()
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        assert not scroll_listeners(), 'the signed-out tab still listens to the detached grid'
    finally:
        context.close()


def give_week_grid_two_scroll_axes(grid):
    # Give every replacement horizontal and vertical travel, independent of its chosen column widths.
    grid.evaluate("""() => { const sheet = new CSSStyleSheet();
      sheet.replaceSync('.wk-scroller > .wk-grid {width:2400px;min-width:2400px} .page-planner .wk-scroller {height:144px;max-height:144px;overflow-x:scroll}');
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet]; }""")


@pytest.mark.parametrize('action', ['focus below', 'scroll up', 'scroll to top'])
def test_grid_focus_during_fitting_keeps_its_axis_while_the_other_clamps(browser, live_server, h, action):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 500})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        give_week_grid_two_scroll_axes(grid)
        page.wait_for_function(PUT_BACK_DONE)
        start = grid.evaluate("""(g, action) => {
          g.scrollLeft = Math.floor((g.scrollWidth - g.clientWidth) / 2);
          g.scrollTop = action === 'focus below' ? Math.floor((g.scrollHeight - g.clientHeight) / 4) : 100;
          return [g.scrollLeft, g.scrollTop]; }""", action)
        assert min(start) > 1, start
        move_during_fit(grid, start, """(g, action) => {
          const yRange = () => g.scrollHeight - g.clientHeight, before = yRange(), width = g.scrollWidth - g.clientWidth;
          g.style.minWidth = (g.scrollWidth + g.offsetWidth - g.clientWidth + 1) + 'px';
          const short = g.scrollLeft, shortRange = g.scrollWidth - g.clientWidth, during = yRange();
          let target;
          if (action === 'focus below') {
            const bottom = g.getBoundingClientRect().bottom;
            target = [...g.querySelectorAll('.wk-cell button.pchip:not(:disabled)')].filter(n => n.getBoundingClientRect().top >= bottom).at(-1);
            target?.focus();
          }
          g.style.removeProperty('min-width');
          const after = yRange(), regrown = g.scrollWidth - g.clientWidth;
          if (action !== 'focus below') g.scrollTop = action === 'scroll up' ? 40 : 0;
          return {short, shortRange, before, during, after, width, regrown, top: g.scrollTop, focused: !!target && document.activeElement === target};
        }""", action)
        search = page.get_by_role('searchbox').first
        search.fill('Extended')
        page.wait_for_function('() => window.fitMove')
        move = page.evaluate('window.fitMove')
        assert 'missed' not in move, move
        assert move.get('short') == move['shortRange'] == 0 and move['regrown'] == move['width'], move
        assert move['before'] == move['during'] == move['after'], move
        if action == 'focus below':
            assert move['focused'] and move['top'] > start[1] + 1, move
        else:
            assert start[1] == 100 and move['top'] == (40 if action == 'scroll up' else 0), move
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, move['top'])
        assert abs(grid.evaluate('g => g.scrollLeft') - start[0]) <= 1
        old = grid.element_handle()
        search.fill('')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, move['top'])
        assert abs(grid.evaluate('g => g.scrollLeft') - start[0]) <= 1
    finally:
        context.close()


@pytest.mark.parametrize('quiet,focus_first', [(True, False), (False, False), (False, True)],
                         ids=['prevent-scroll', 'native-scroll', 'native-scroll-before-clamp'])
def test_grid_focus_after_a_clamp_keeps_only_the_movement_focus_made(browser, live_server, h, quiet, focus_first):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        # A real row can lie between two disjoint viewports: below the clamped position and above the saved one.
        grid.evaluate("""() => { const sheet = new CSSStyleSheet();
          sheet.replaceSync('.page-planner .wk-scroller {height:100px;max-height:100px}');
          document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet]; }""")
        search = page.get_by_role('searchbox').first
        old = grid.element_handle()
        search.fill('Extended')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        start = grid.evaluate("""g => { g.scrollTop = g.scrollHeight - g.clientHeight;
          return [g.scrollLeft, g.scrollTop]; }""")
        move_during_fit(grid, start, """(g, [quiet, first]) => {
          const view = g.getBoundingClientRect(), from = g.scrollTop, range = g.scrollHeight - g.clientHeight;
          const target = [...g.querySelectorAll('.wk-cell button.pchip:not(:disabled):not([tabindex="0"])')].find(n => {
            const r = n.getBoundingClientRect();
            return r.height && r.bottom < view.top && r.top + from > view.bottom + parseFloat(getComputedStyle(n).scrollMarginTop);
          });
          if (!target) return {missingTarget: true, from, range};
          const child = g.firstElementChild;
          if (first) target.focus();
          const beforeClamp = g.scrollTop;
          child.style.setProperty('display', 'none');
          const short = g.scrollTop;
          child.style.removeProperty('display');
          const regrown = g.scrollHeight - g.clientHeight, beforeFocus = g.scrollTop;
          const below = target.getBoundingClientRect().top > g.getBoundingClientRect().bottom;
          if (!first) target.focus({preventScroll: quiet});
          return {from, range, beforeClamp, short, regrown, beforeFocus, below,
            focused: document.activeElement === target, top: g.scrollTop};
        }""", [quiet, focus_first])
        search.fill('')
        page.wait_for_function('() => window.fitMove')
        move = page.evaluate('window.fitMove')
        assert move.get('focused') and move['below'], move
        assert move['short'] == move['beforeFocus'] == 0 and move['range'] == move['regrown'], move
        assert abs(move['from'] - start[1]) <= 1, move
        if focus_first:
            assert 0 < move['beforeClamp'] < start[1] - 1 and move['top'] == 0, move
            wanted = move['beforeClamp']
        elif quiet:
            assert move['top'] == 0, move
            wanted = start[1]
        else:
            assert 0 < move['top'] < start[1] - 1, move
            wanted = move['top']
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, wanted)
        old = grid.element_handle()
        search.fill('Extended')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, wanted)
    finally:
        context.close()


@pytest.mark.parametrize('relative', [False, True], ids=['scrollTop', 'scrollBy'])
def test_scroll_before_a_same_axis_clamp_survives_delivery_and_redraw(browser, live_server, h, relative):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 500})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        start = grid.evaluate('g => { g.scrollTop = 100; return [g.scrollLeft, g.scrollTop]; }')
        assert start[1] == 100
        move_during_fit(grid, start, """(g, relative) => {
          const range = () => g.scrollHeight - g.clientHeight, full = range(), before = g.scrollTop, child = g.firstElementChild;
          g.addEventListener('scroll', e => { window.scrollDelivered = e.isTrusted; }, {once:true});
          if (relative) g.scrollBy({top:-60, behavior:'instant'}); else g.scrollTop = 40;
          const moved = g.scrollTop;
          child.style.setProperty('display', 'none');
          const short = g.scrollTop, shortRange = range();
          child.style.removeProperty('display');
          return {full, before, moved, short, shortRange, regrown:range()};
        }""", relative)
        search = page.get_by_role('searchbox').first
        search.fill('Extended')
        page.wait_for_function('() => window.fitMove')
        move = page.evaluate('window.fitMove')
        assert move.get('before') == 100 and move['moved'] == 40 and move['short'] == move['shortRange'] == 0, move
        assert move['regrown'] == move['full'] > 100, move
        page.wait_for_function('() => window.scrollDelivered === true')
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, 40)
        old = grid.element_handle()
        search.fill('')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, 40)
    finally:
        context.close()


@pytest.mark.parametrize('start,write,expected,end_axis', [
    ([0, 100], "g.scrollTo({left:40, top:0, behavior:'instant'})", [40, 0], None),
    ([0, 100], "g.scrollTo({left:40, behavior:'instant'})", [40, 100], None),
    ([100, 0], """let reads = 0, conversions = 0;
      const options = {top:40, behavior:'instant', get left() {
        if (this !== options) throw Error('wrong getter receiver');
        reads++; return {valueOf() { conversions++; return 0; }};
      }};
      g.scroll(options);
      if (reads !== 1 || conversions !== 1) throw Error('expected one getter and one conversion');""", [0, 40], None),
    ([100, 0], "g.scroll({left:undefined, top:40, behavior:'instant'})", [100, 40], None),
    ([100, 100], "g.scrollTop = 0", [100, 0], None),
    ([100, 100], "g.scrollLeft = 0", [0, 100], None),
    ([0, 100], "g.scrollBy({left:40, top:0, behavior:'instant'})", [40, 100], None),
    ([0, 100], "g.scrollTo('40', null)", [40, 0], None),
    ([100, 100], """const error = Error('coordinate conversion'), bad = {valueOf() { throw error; }};
      const fails = async call => {
        try { await call(); } catch (e) { if (e === error) return; throw e; }
        throw Error('native scroll accepted the invalid coordinate');
      };
      await Promise.all([fails(() => g.scrollTo(bad, 0)), fails(() => g.scrollTo(0, bad)),
        fails(() => g.scroll({left:0, get top() { throw error; }})),
        fails(() => g.scrollTo({left:0, top:bad, behavior:'smooth'}))]);""",
     [100, 100], None),
    ([0, 100], "g.scrollTo({left:40, behavior:'smooth'})", [40, 100], 0),
    ([0, 100], "g.scrollTo({left:40, top:0, behavior:'smooth'})", [40, 0], 0),
    ([100, 0], "g.scroll({left:undefined, top:40, behavior:'smooth'})", [100, 40], 1),
    ([0, 100], "g.scrollBy({left:40, top:0, behavior:'smooth'})", [40, 100], 0),
    ([0, 100], "g.style.scrollBehavior = 'smooth'; g.scrollLeft = 40", [40, 100], 0),
    ([0, 100], "g.scrollTo({left:0, behavior:'smooth'})", [0, 100], None),
], ids=['explicit-top', 'omitted-top', 'explicit-left', 'undefined-left', 'scrollTop', 'scrollLeft',
        'relative-zero', 'numeric-overload', 'failed-conversion', 'smooth-omitted-top', 'smooth-explicit-top',
        'smooth-undefined-left', 'smooth-relative-zero', 'smooth-scrollLeft', 'smooth-no-op'])
def test_grid_scroll_after_regrowth_keeps_the_addressed_axes(browser, live_server, h, start, write, expected, end_axis):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 500})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        give_week_grid_two_scroll_axes(grid)
        page.wait_for_function(PUT_BACK_DONE)
        grid.evaluate("(g, [left, top]) => g.scrollTo({left, top, behavior:'instant'})", start)
        move_during_fit(grid, start, """async (g, endAxis) => {
          const offset = () => [g.scrollLeft, g.scrollTop], range = () => [g.scrollWidth - g.clientWidth, g.scrollHeight - g.clientHeight];
          const child = g.firstElementChild, before = offset(), full = range();
          child.style.setProperty('display', 'none');
          const short = offset(), shortRange = range();
          child.style.removeProperty('display');
          const from = offset(), regrown = range();
          if (endAxis !== null) g.addEventListener('scrollend', e => {
            if (e.isTrusted && e.target === g) window.fitScrollEnd = offset()[endAxis];
          });
          """ + write + """;
          return {before, full, short, shortRange, from, regrown};
        }""", end_axis)
        search = page.get_by_role('searchbox').first
        search.fill('Extended')
        page.wait_for_function('() => window.fitMove')
        move = page.evaluate('window.fitMove')
        assert move.get('before') == start and move['full'] == move['regrown'] and min(move['full']) > 100, move
        assert move['short'] == move['shortRange'] == move['from'] == [0, 0], move
        placement = 'g => [g.scrollLeft, g.scrollTop, Math.min(g.scrollWidth - g.clientWidth, g.scrollHeight - g.clientHeight) > 100]'
        if end_axis is not None:
            page.wait_for_function('at => window.fitScrollEnd === at', arg=expected[end_axis])
            page.wait_for_function("([left, top]) => { const g = document.querySelector('.planner-main .wk-scroller');"
                                   " return g?.scrollLeft === left && g.scrollTop === top; }", arg=expected)
        page.wait_for_function(PUT_BACK_DONE)
        assert grid.evaluate(placement) == [*expected, True]
        old = grid.element_handle()
        search.fill('')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        assert grid.evaluate(placement) == [*expected, True]
    finally:
        context.close()


@pytest.mark.parametrize('command,motion,wanted', [
    ('scrollTo', 'no-preference', 40), ('scrollTop', 'no-preference', 40), ('superseded', 'reduce', 70),
])
def test_smooth_scroll_after_a_clamp_finishes_and_survives_redraw(browser, live_server, h, command, motion, wanted):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 500}, reduced_motion=motion)
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        start = grid.evaluate('g => { g.scrollTop = 100; return [g.scrollLeft, g.scrollTop]; }')
        assert start[1] == 100
        move_during_fit(grid, start, """(g, command) => {
          const range = () => g.scrollHeight - g.clientHeight, child = g.firstElementChild;
          const before = g.scrollTop, full = range();
          child.style.setProperty('display', 'none');
          const short = g.scrollTop, shortRange = range();
          child.style.removeProperty('display');
          const regrown = range(), from = g.scrollTop;
          g.addEventListener('scrollend', e => {
            if (e.isTrusted && e.target === g) window.smoothEnd = {top:g.scrollTop, range:range()};
          });
          if (command === 'scrollTop') {
            g.style.scrollBehavior = 'smooth';
            g.scrollTop = 40;
          } else {
            g.scrollTo({top:40, behavior:'smooth'});
            if (command === 'superseded') g.scroll({top:70, behavior:'instant'});
          }
          return {before, full, short, shortRange, regrown, from};
        }""", command)
        search = page.get_by_role('searchbox').first
        search.fill('Extended')
        page.wait_for_function('() => window.fitMove')
        move = page.evaluate('window.fitMove')
        assert move.get('before') == 100 and move['short'] == move['shortRange'] == move['from'] == 0, move
        assert move['regrown'] == move['full'] > 100, move
        page.wait_for_function('at => window.smoothEnd?.top === at && window.smoothEnd.range > 100', arg=wanted)
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, wanted)
        old = grid.element_handle()
        search.fill('')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        assert grid.evaluate('g => g.scrollTop') == wanted
    finally:
        context.close()


@pytest.mark.parametrize('moving', ['column', 'grid'])
def test_smooth_scroll_preserves_the_other_planner_box(browser, live_server, h, moving):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 500})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        # The column has horizontal travel from its first layout, including on every replacement.
        grid.evaluate("""() => { const sheet = new CSSStyleSheet();
          sheet.replaceSync('.page-planner .planner-main::after {content:""; flex:none; width:200%; height:0}' +
            '.page-planner .clamp-children > *, .page-planner .clamp-children::after {display:none !important}');
          document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet]; }""")
        page.wait_for_function(PUT_BACK_DONE)
        start = grid.evaluate("""(g, moving) => { const c = g.closest('.planner-main');
          c.scrollLeft = moving === 'column' ? 0 : 100; g.scrollTop = moving === 'column' ? 100 : 0;
          return [g.scrollLeft, g.scrollTop, c.scrollLeft]; }""", moving)
        assert start[1:] == ([100, 0] if moving == 'column' else [0, 100])
        move_during_fit(grid, start[:2], """(g, moving) => {
          const column = g.closest('.planner-main'), pan = moving === 'column';
          const target = pan ? column : g, saved = pan ? g : column;
          const range = () => pan ? g.scrollHeight - g.clientHeight : column.scrollWidth - column.clientWidth;
          const offset = () => pan ? g.scrollTop : column.scrollLeft;
          const full = range(), before = offset();
          saved.classList.add('clamp-children');
          const short = offset(), shortRange = range();
          saved.classList.remove('clamp-children');
          const regrown = range(), from = offset(), targetStart = pan ? column.scrollLeft : g.scrollTop;
          target.addEventListener('scrollend', e => {
            if (e.isTrusted && e.target === target) window.finishedMove = pan ? column.scrollLeft : g.scrollTop;
          });
          target.scrollTo(pan ? {left:40, behavior:'smooth'} : {top:40, behavior:'smooth'});
          return {before, full, short, shortRange, regrown, from, targetStart};
        }""", moving)
        search = page.get_by_role('searchbox').first
        # Apply the search without focusing its toolbar and introducing a second scroll.
        change = "(input, text) => { input.value = text; input.dispatchEvent(new Event('input', {bubbles:true})); }"
        search.evaluate(change, 'Extended')
        page.wait_for_function('() => window.fitMove')
        move = page.evaluate('window.fitMove')
        assert move.get('before') == 100 and move['full'] == move['regrown'] > 100, move
        assert move['short'] == move['shortRange'] == move['from'] == move['targetStart'] == 0, move
        page.wait_for_function('() => window.finishedMove === 40')
        page.wait_for_function(PUT_BACK_DONE)
        placement = """g => { const c = g.closest('.planner-main');
          return [c.scrollLeft, g.scrollTop, Math.min(c.scrollWidth - c.clientWidth, g.scrollHeight - g.clientHeight) > 100]; }"""
        expected = [40, 100, True] if moving == 'column' else [100, 40, True]
        assert grid.evaluate(placement) == expected
        old_listeners = retained_grid_scroll_listeners(page)
        if moving == 'column':
            assert old_listeners(), 'the inner grid still owns its restoration'
        old = grid.element_handle()
        search.evaluate(change, '')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        assert grid.evaluate(placement) == expected
        assert not old_listeners(), 'the discarded grid kept a scroll listener'
    finally:
        context.close()


def test_put_back_lands_after_initial_size_report(browser, live_server, h):
    """Put-back landing counts from size reports: on a fresh Week grid, data-placing-scroll stays set until after the
    first size report and sticky-height fitting have run."""
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 600})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        page.wait_for_function(PUT_BACK_DONE)
        grid = page.locator('.planner-main .wk-scroller')
        at = grid.evaluate('g => { g.scrollTop = Math.floor((g.scrollHeight - g.clientHeight) / 2); return g.scrollTop; }')
        assert at > 40, 'the grid scrolls itself'
        page.evaluate("""() => {
          const main = document.querySelector('#main'), old = main.querySelector('.wk-scroller');
          window.landingReport = null;
          let sizeFrameRan = false, ro = null;
          const mounted = new MutationObserver(() => {
            const g = main.querySelector('.wk-scroller');
            if (!g || g === old) return;
            mounted.disconnect();
            // Hold the replacement grid hidden for 3 frames before its first size report arrives.
            // Eager landing clears data-placing-scroll in 2 frames before any size report; counting
            // from size reports holds data-placing-scroll until after the grid is shown and fitted.
            g.style.setProperty('display', 'none');
            const frames = (n, then) => n ? requestAnimationFrame(() => frames(n - 1, then)) : then();
            frames(3, () => {
              ro = new ResizeObserver(() => {
                ro.disconnect();
                requestAnimationFrame(() => { sizeFrameRan = true; });
              });
              ro.observe(g, {box: 'border-box'});
              g.style.removeProperty('display');
            });
          });
          mounted.observe(main, {childList: true, subtree: true});
          main.removeAttribute = function (name) {
            const g = main.querySelector('.wk-scroller');
            if (name === 'data-placing-scroll' && this.hasAttribute(name) && g && g !== old) {
              delete main.removeAttribute;
              const inner = g.firstElementChild;
              window.landingReport = {
                sizeFrameRan,
                headH: inner?.style.getPropertyValue('--wk-head-h') || '',
                groupMin: inner?.style.getPropertyValue('--wk-group-min') || '',
                top: g.scrollTop,
              };
            }
            return Element.prototype.removeAttribute.call(this, name);
          };
        }""")
        page.get_by_role('searchbox').first.fill('Extended')
        page.wait_for_function('() => window.landingReport')
        report = page.evaluate('window.landingReport')
        assert report['sizeFrameRan'] is True, f'put-back landed before the first size report frame: {report}'
        assert float(report['headH'].removesuffix('px') or 0) > 0 and float(report['groupMin'].removesuffix('px') or 0) > 0, (
            f'put-back landed before sticky-height fitting ran: {report}')
        assert abs(report['top'] - at) <= 1, report
    finally:
        context.close()


def give_week_grid_unequal_group_heads(grid):
    # Make one group head taller than the others so sticky-height fitting adds measurable height via --wk-group-min.
    grid.evaluate("""() => { const sheet = new CSSStyleSheet();
      sheet.replaceSync('.wk-grid > .wk-group:not(.wk-subgroup):nth-of-type(2) > .wk-group-head {padding-bottom:44px}');
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet]; }""")


def test_week_grid_keeps_bottom_scroll_across_redraw_and_sticky_fit(browser, live_server, h):
    """Sticky-height fitting preserves a bottom-of-grid scroll position across redraws and across later sticky-height
    refits, both while put-back is active and after user input ends put-back."""
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 500})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        give_week_grid_unequal_group_heads(grid)
        page.wait_for_function("() => parseFloat(document.querySelector('.planner-main .wk-grid')?.style.getPropertyValue('--wk-group-min') || '0') >= 50")
        page.wait_for_function(PUT_BACK_DONE)
        # Verify the precondition: removing --wk-group-min genuinely shrinks the Week grid's scroll range.
        bounds = grid.evaluate("""g => {
          const inner = g.firstElementChild, withMin = g.scrollHeight - g.clientHeight;
          const prev = inner.style.getPropertyValue('--wk-group-min');
          inner.style.removeProperty('--wk-group-min');
          const withoutMin = g.scrollHeight - g.clientHeight;
          inner.style.setProperty('--wk-group-min', prev);
          g.scrollTop = withMin;
          return {withMin, withoutMin, at: g.scrollTop};
        }""")
        assert bounds['withMin'] - bounds['withoutMin'] >= 15, bounds
        at = bounds['at']
        assert abs(at - bounds['withMin']) <= 1, bounds
        # Across a redraw, landing must already hold the full bottom position (after sticky-height fitting).
        search = page.get_by_role('searchbox').first
        old = grid.element_handle()
        search.fill('Extended')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        after_redraw = grid.evaluate('g => ({top: g.scrollTop, range: g.scrollHeight - g.clientHeight, min: g.firstElementChild.style.getPropertyValue("--wk-group-min")})')
        assert abs(after_redraw['top'] - at) <= 1, f'bottom scroll ended short after redraw: expected {at}, got {after_redraw}'
        # Trigger a late sticky-height refit while put-back is active (corner height change invokes stickTops).
        after_active_refit = grid.evaluate("""g => new Promise(done => {
          const corner = g.querySelector('.wk-corner');
          corner.style.setProperty('min-height', (corner.offsetHeight + 8) + 'px');
          const frames = (n, then) => n ? requestAnimationFrame(() => frames(n - 1, then)) : then();
          frames(4, () => done({top: g.scrollTop, range: g.scrollHeight - g.clientHeight, headH: g.firstElementChild.style.getPropertyValue('--wk-head-h')}));
        })""")
        assert abs(after_active_refit['top'] - at) <= 1, f'active sticky refit clamped bottom scroll: expected {at}, got {after_active_refit}'
        # End put-back via user input, stay at the bottom, and trigger another sticky-height refit.
        grid.dispatch_event('pointerdown')
        listeners = retained_grid_scroll_listeners(page)
        assert not listeners(), 'pointerdown should end the active scroll put-back'
        idle_at = grid.evaluate('g => { g.scrollTop = g.scrollHeight - g.clientHeight; return g.scrollTop; }')
        after_idle_refit = grid.evaluate("""g => new Promise(done => {
          const corner = g.querySelector('.wk-corner');
          corner.style.setProperty('min-height', (corner.offsetHeight + 8) + 'px');
          const frames = (n, then) => n ? requestAnimationFrame(() => frames(n - 1, then)) : then();
          frames(4, () => done({top: g.scrollTop, range: g.scrollHeight - g.clientHeight, headH: g.firstElementChild.style.getPropertyValue('--wk-head-h')}));
        })""")
        assert abs(after_idle_refit['top'] - idle_at) <= 1, (
            f'sticky-height refit after put-back ended clamped bottom scroll: expected {idle_at}, got {after_idle_refit}')
        # A subsequent redraw still carries the full bottom position.
        old = grid.element_handle()
        search.fill('')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, at)
    finally:
        context.close()


def test_fit_clamp_during_smooth_scroll_keeps_unnamed_axis(browser, live_server, h):
    """A fitting pass that briefly clamps the unnamed axis while a smooth scroll command is running records the seen
    offset without overwriting the saved row, so the saved row and moved column both hold after the motion and redraw."""
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 500}, reduced_motion='reduce')
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        pick_view(page, 'Week')
        grid = page.locator('.planner-main .wk-scroller')
        give_week_grid_two_scroll_axes(grid)
        give_week_grid_unequal_group_heads(grid)
        page.wait_for_function("() => parseFloat(document.querySelector('.planner-main .wk-grid')?.style.getPropertyValue('--wk-group-min') || '0') >= 50")
        page.wait_for_function(PUT_BACK_DONE)
        # Position at left=0 and bottom row (where sticky-height fitting clamps scrollTop when it removes --wk-group-min).
        start = grid.evaluate("""g => {
          const max = g.scrollHeight - g.clientHeight;
          g.scrollTo({left: 0, top: max, behavior: 'instant'});
          return [g.scrollLeft, g.scrollTop, g.scrollWidth - g.clientWidth];
        }""")
        assert start[0] == 0 and start[1] > 100 and start[2] > 300, start
        saved_top = start[1]
        # Redraw so put-back is active on the replacement grid, then wait for initial fitting to complete.
        search = page.get_by_role('searchbox').first
        change = "(input, text) => { input.value = text; input.dispatchEvent(new Event('input', {bubbles:true})); }"
        old = grid.element_handle()
        search.evaluate(change, 'Extended')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        put_back(page, saved_top)
        assert retained_grid_scroll_listeners(page)(), 'put-back must be active on the replacement grid'
        # Queue a smooth horizontal scroll naming only left ahead of observeSize's sizesLater callback, and resize
        # .wk-corner so stickTops runs via plannerPutBack.fit and clamps scrollTop while smooth motion is active.
        # Once the fit finishes (leaving scrollTop clamped), settle the horizontal move on left only so Chromium's
        # smooth animation does not mask a lost saved row by walking scrollTop back up.
        grid.evaluate("""(g, savedTop) => {
          window.smoothFitTrace = {clampedTop: null, ended: null};
          const corner = g.querySelector('.wk-corner');
          const inner = g.firstElementChild;
          const finishAfterFit = new MutationObserver(() => {
            if (g.scrollTop >= savedTop - 10) return;
            finishAfterFit.disconnect();
            window.smoothFitTrace.clampedTop = g.scrollTop;
            queueMicrotask(() => {
              g.scrollTo({left: 240, behavior: 'instant'});
              requestAnimationFrame(() => requestAnimationFrame(() => {
                window.smoothFitTrace.ended = [g.scrollLeft, g.scrollTop];
              }));
            });
          });
          finishAfterFit.observe(inner, {attributes: true, attributeFilter: ['style']});
          requestAnimationFrame(() => {
            g.scrollTo({left: 240, behavior: 'smooth'});
          });
          corner.style.setProperty('min-height', (corner.offsetHeight + 8) + 'px');
        }""", saved_top)
        page.wait_for_function('() => window.smoothFitTrace?.ended')
        trace = page.evaluate('window.smoothFitTrace')
        assert trace['clampedTop'] is not None and trace['clampedTop'] < saved_top - 10, (
            f'the unnamed vertical axis was not clamped during the smooth horizontal scroll: {trace}')
        assert trace['ended'][0] >= 239 and abs(trace['ended'][1] - saved_top) <= 1, (
            f'saved row lost after smooth motion with fit clamp: expected [>=240, {saved_top}], got {trace}')
        # After the next redraw, both the moved column and saved row must still hold.
        old = grid.element_handle()
        search.evaluate(change, '')
        page.wait_for_function('old => !old.isConnected', arg=old)
        page.wait_for_function(PUT_BACK_DONE)
        after_redraw = grid.evaluate('g => [g.scrollLeft, g.scrollTop]')
        assert abs(after_redraw[0] - trace['ended'][0]) <= 1 and abs(after_redraw[1] - saved_top) <= 1, (
            f'saved row/column lost after redraw: expected {trace["ended"]}, got {after_redraw}')
    finally:
        context.close()


@pytest.mark.parametrize('role', ['approver', 'auditor'])
def test_the_week_grid_is_no_wider_than_its_columns_on_a_phone(browser, live_server, h, role):
    """A phone's 44 px tap area around an issue marker at the end of the last day's cell stays inside the cell: the week
    grid scrolls exactly its columns, with its widest content (a day head's marker and coverage, the last day's open
    place and its marker) and no selection box holding the marker in (issue 975)."""
    w = adversarial(h)
    context, page = sign_in(browser, live_server, role, viewport={'width': 390, 'height': 844})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        # A phone opens the week as the day list; the grid is the layout switch's other choice.
        page.get_by_role('radiogroup', name='Calendar layout').get_by_role('radio', name='Grid', exact=True).click()
        grid = page.locator('.planner-main .wk-grid')
        expect(grid).to_be_visible()
        # The check's findings are drawn (a state, waited for): a day head with a marker and its coverage, and a marker
        # ending the last day's cell in some row.
        page.wait_for_function("""() => {
          const g = document.querySelector('.planner-main .wk-grid');
          return !!g?.querySelector('.wk-day:has(button.iss-mark):has(.wk-cov)')
            && [...g.querySelectorAll(':scope > .wk-row:not(.wk-head)')]
              .some(r => r.lastElementChild?.querySelector(':scope > :is(.wk-open-row, .wk-cell-mark) > button.iss-mark'));
        }""")
        for width in (390, 320):
            page.set_viewport_size({'width': width, 'height': 844})
            settle(page)
            fit = grid.evaluate("""g => ({grid: [g.scrollWidth, g.clientWidth],
              scroller: [g.closest('.wk-scroller').scrollWidth, g.offsetWidth]})""")
            assert fit['grid'][0] <= fit['grid'][1], (width, fit)
            assert fit['scroller'][0] <= fit['scroller'][1], (width, fit)
    finally:
        context.close()


@pytest.mark.parametrize('role', ['admin', 'coordinator'])
def test_no_sticky_block_lets_content_through(browser, live_server, h, role):
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, role)
    guard = Sticky(page, role)
    try:
        if role == 'coordinator':
            schedule(page, guard, w)
        for address in surfaces(page):
            crawl(page, guard, address)
    finally:
        context.close()
    guard.done()


def test_staff_screens_on_a_phone(browser, live_server, h):
    busy_draft(h)
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844})
    guard = Sticky(page, 'staff', widths=(390, 1440))
    try:
        for address in surfaces(page):
            crawl(page, guard, address)
    finally:
        context.close()
    guard.done()


# The Schedule's own heads with a docked panel open (maintenance: with the rules panel open, the group heads stuck at one top
# showed through and over each other). In each scrolled position: the toolbar, the day header and the group heads are
# opaque (opacity 1 up to their scroller) and do not overlap: the day header starts below the toolbar, a stuck group
# head below the day header, and of the group heads stuck at one top none shows beneath the one on top.
APART = r"""() => {
  const found = [], seen = new Set(), say = (kind, n, detail) => { const k = kind + detail; if (!seen.has(k)) { seen.add(k); found.push({kind, where: n.className.toString().split(' ').slice(0, 2).join('.'), detail}); } };
  const view = document.querySelector('#schedule-view'); if (!view) return [{kind: 'missing', where: '#schedule-view', detail: 'no schedule view'}];
  const bar = document.querySelector('.planner-toolbar');
  const head = [...view.querySelectorAll('.wk-head>*,.pg-head>*')].filter(n => n.getClientRects().length);
  const groups = [...view.querySelectorAll('.wk-grid>.wk-group:not(.wk-subgroup)>.wk-group-head')].filter(n => n.getClientRects().length);
  const scrollerOf = n => { for (let p = n.parentElement; p && p !== document.body; p = p.parentElement) if (/auto|scroll/.test(getComputedStyle(p).overflowY) && p.scrollHeight > p.clientHeight + 24) return p; return document.scrollingElement; };
  const opaque = (n, s) => { for (let p = n; p && p !== s && p !== document.body; p = p.parentElement) if (getComputedStyle(p).opacity !== '1') return p; return null; };
  const s = head.length ? scrollerOf(head[0]) : null; if (!s) return found;
  const before = s.scrollTop, most = s.scrollHeight - s.clientHeight;
  for (const at of [Math.min(most, 160), Math.round(most / 2), most]) {
    s.scrollTop = at;
    const port = s === document.scrollingElement ? 0 : s.getBoundingClientRect().top;
    for (const n of [bar, ...head, ...groups]) { const o = n && opaque(n, s); if (o) say('see-through', n, `"${(n.innerText || '').trim().slice(0, 30)}" opacity ${getComputedStyle(o).opacity} at ${at}`); }
    const h = head[0].getBoundingClientRect();
    if (bar && bar.getBoundingClientRect().bottom > h.top + 1 && h.bottom > port) say('overlap', head[0], `the toolbar covers the day header at ${at}`);
    const stuck = groups.filter(g => Math.abs(g.getBoundingClientRect().top - h.bottom) <= 1);
    for (const g of groups) { const r = g.getBoundingClientRect(); if (r.bottom > h.bottom + 1 && r.top < h.bottom - 1) say('overlap', g, `"${(g.innerText || '').trim().slice(0, 30)}" runs under the day header at ${at}`); }
    if (stuck.length > 1) { const top = stuck[stuck.length - 1].getBoundingClientRect().bottom;
      for (const g of stuck.slice(0, -1)) if (g.getBoundingClientRect().bottom > top + 0.5) say('overlap', g, `"${(g.innerText || '').trim().slice(0, 30)}" shows under the group head stuck over it at ${at}`); }
  }
  s.scrollTop = before;
  return found;
}"""
# A session's own control: People's chips are buttons; span.pg-chip are drawn marks (a day's open places "+N" in the
# head row, the key's swatches), which open nothing.
SESSION_CHIP = "#schedule-view :is(button.pchip:not(.gap):not(.more):not(.sd-greychip),button.pg-chip:not(.sd-greychip))"


def close_panels(page):
    panels = page.locator('.dock-panel, .wk-panel, .rk-panel')
    for _ in range(3):
        if not panels.count():
            return
        # Each panel's own Close ("Close panel"; the rules panel's "Close rules panel (Esc)"): Escape reaches a panel
        # only while focus is inside it (planner_rules.ts), which the sweep's resizes do not keep.
        close = panels.get_by_role('button', name=re.compile(r'^Close (rules )?panel'))
        if close.count():
            close.first.click()
        else:
            page.keyboard.press('Escape')
    expect(panels).to_have_count(0)


def open_fix_list(page):
    page.locator('.topbar').get_by_role('button', name='Rota tools').click()
    page.get_by_role('menuitem', name=re.compile('^Fix list')).click()
    expect(page.locator('.dock-panel.fix-side')).to_be_visible()


def open_rules(page):
    planner_tool(page, 'Rules in this rota')
    expect(page.get_by_role('dialog', name='Rules in this rota')).to_be_visible()


def open_session(page):
    # A chip without an issue marker: a marked chip's centre can be its marker, which opens the issue, not the session.
    page.locator(SESSION_CHIP).filter(has_not=page.locator('[class*="iss-"]')).first.click()
    expect(page.locator('.wk-panel')).to_be_visible()
    # Rules load after the panel; wait for its scrolling content before checking the key.
    expect(page.locator('.wk-panel ul.rk-rules')).to_be_visible()
    keys = page.locator('.wk-panel .view-legend')
    expect(keys.first).to_be_visible()
    for key in keys.all():
        expect(key).to_have_css('position', 'static')


PANELS = {'fix list': open_fix_list, 'rules': open_rules, 'session': open_session}


@pytest.mark.parametrize('panel', list(PANELS))
def test_schedule_heads_stay_opaque_and_apart_with_a_docked_panel_open(browser, live_server, h, panel):
    """maintenance (b): the sweep with each docked panel open (Fix list, rules, session) over Week, Month and People, at 1440
    and 390, light: the sticky guard plus the Schedule's own heads (opaque, never over one another)."""
    w = busy_draft(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    guard = Sticky(page, 'coordinator')
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        for view in ('Week', 'Month', 'People'):
            pick_view(page, view)
            PANELS[panel](page)
            guard.check(f'schedule {view} with the {panel} panel', widths=(1440, 390), schemes=('light',),
                        also=lambda p: p.evaluate(APART))
            close_panels(page)
    finally:
        context.close()
    guard.done()
