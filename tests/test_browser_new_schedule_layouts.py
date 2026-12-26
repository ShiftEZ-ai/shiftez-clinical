"""The new Schedule's other layouts (`?look=new`): Month, Day, Year and Coverage on real rotas, and two drafts compared."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .browser_acceptance_support import shot

pytestmark = pytest.mark.browser


def show_new(page, route):
    """Opens the new Schedule at a route and waits for that render: its tabs stand where today's toolbar does."""
    from .test_browser_schedule import settled
    page.evaluate("r => {if (location.hash !== '#' + r) {document.querySelector('#main').removeAttribute('data-loaded-view'); location.hash = r;}}", route)
    settled(page)
    expect(page.locator('.wb-bar').get_by_role('tab').first).to_be_visible(timeout=30000)


def test_each_layout_draws_the_rota_and_opens_what_is_pressed(browser, live_server, h):
    from .test_browser_schedule import october, show, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        edit = f"?edit={d['id']}&look=new"
        show_new(page, 'schedule/month/2026-10-14' + edit)
        expect(page.locator('.wl-month .wl-day').first).to_be_visible()
        show_new(page, 'schedule/coverage/2026-10-14' + edit)
        expect(page.locator('#schedule-view .wl-host table')).to_be_visible()
        # Its day columns are equal until one is dragged or sized by keyboard; that width stays for the weekday.
        days = page.locator('.wl-cover thead th:has(.wl-dh)')
        widths = days.evaluate_all('l => l.map(x => Math.round(x.getBoundingClientRect().width))')
        assert max(widths) - min(widths) <= 1, widths
        days.nth(1).locator('.dt-resize').press('ArrowRight')
        show_new(page, 'schedule/month/2026-10-14' + edit)
        show_new(page, 'schedule/coverage/2026-10-07' + edit)  # another week: the same weekday
        expect(days.nth(1)).to_have_attribute('style', re.compile(r'--dt-w: \d+px'))
        show_new(page, 'schedule/year/2026-10-14' + edit)
        expect(page.locator('#schedule-view .wl-host')).to_contain_text('October')
        show_new(page, 'schedule/day/2026-10-14' + edit)
        session = page.locator('.wl-session[data-session]').first
        expect(session).to_be_visible()
        session.locator('button').first.click()
        expect(page.locator('.wk-panel, .dock').first).to_be_visible()
        # A day opens its details beside the month; a day of the year says its rotas and opens in the week.
        show_new(page, 'schedule/month/2026-10-14' + edit)
        page.locator('.wl-day-head[data-day="2026-10-14"]').click()
        expect(page.get_by_role('button', name='Open the day', exact=True)).to_be_visible()
        show_new(page, 'schedule/year/2026-10-14' + edit)
        page.locator('.wl-yc[data-day="2026-10-14"]').click()
        page.get_by_role('button', name='Open the week', exact=True).click()
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        # The List adds how full each session is and how long it lasts.
        show_new(page, 'schedule/list/2026-10-14' + edit)
        for name in ('Filled', 'Hours'):
            expect(page.locator('#schedule-view').get_by_role('columnheader', name=name)).to_be_visible()
        # The old look still draws today's own views.
        show(page, f"schedule/month/2026-10-14?edit={d['id']}&look=today")
        expect(page.locator('.wl-host')).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def test_days_around_a_draft_are_published_only_where_a_publication_covers_them(browser, live_server, h):
    """The October rota is published for 4-13 October: the days before it belong to no rota, and Coverage shows who is on
    its session of the 12th instead of an empty day."""
    from .test_browser_schedule import october, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    errors = watch(page)
    try:
        key = page.get_by_role('list', name='Key')
        show_new(page, f"schedule/month/2026-10-14?edit={d['id']}")
        day = lambda n: page.locator(f'.wl-day-head[data-day="2026-10-{n:02}"]')
        expect(day(1)).to_have_accessible_name(re.compile('^1 Oct 2026.*, outside this rota, nothing planned'))
        expect(day(4)).to_have_accessible_name(re.compile('^4 Oct 2026.*, published, read-only, 1 session'))
        expect(day(5)).to_have_accessible_name(re.compile('^5 Oct 2026.*, published, read-only, nothing planned'))
        expect(day(14)).not_to_have_accessible_name(re.compile('published|outside'))
        expect(key).to_contain_text('Outside this rota')
        expect(key).to_contain_text('Published, read-only')
        day(1).hover()
        expect(page.locator('.hovercard')).to_contain_text('Outside this rota')
        expect(page.locator('.hovercard')).not_to_contain_text('Published')
        page.mouse.move(2, 2)
        shot(page, 'month-around-a-draft', full_page=False)
        show_new(page, f"schedule/coverage/2026-10-14?edit={d['id']}")
        head = lambda n: page.locator(f'.wl-cover .wl-dh[data-details="day:2026-10-{n}"]')
        expect(head(12)).to_have_accessible_name(re.compile('^Mon 12 Oct 2026.*, published, read-only, 1 session$'))
        cell = page.locator('.wl-cell.published')
        expect(cell).to_have_count(1)
        expect(cell).to_have_accessible_name(re.compile('12 Oct 2026: 2 people, published, read-only$'))
        expect(cell).to_have_text('2')
        expect(page.locator('.wl-cover')).not_to_contain_text('0 sessions')
        # The draft's sums are the draft's alone: one place filled of the two it needs.
        expect(page.locator('.wl-cover-all td').last).to_contain_text('1 of 2 places filled')
        cell.click()
        expect(page.locator('.dock-panel').get_by_role('heading', name=re.compile('^Mon 12 Oct'))).to_be_visible()
        page.keyboard.press('Escape')
        shot(page, 'coverage-around-a-draft', full_page=False)
        assert not errors, errors
    finally:
        context.close()


def test_two_drafts_are_drawn_beside_and_over_each_other(browser, live_server, h):
    from .test_browser_schedule import _october_with_overlap, watch
    _, d, d2 = _october_with_overlap(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-15?edit={d['id']}&mode=side&compare={d2['id']}&look=new")
        two = page.locator('.wl-compare')
        expect(two.locator('.wk-grid')).to_have_count(2)
        # Today's picker, scores and list of differences stay below.
        expect(page.locator('#schedule-view').get_by_label('Compare with', exact=True)).to_have_value(d2['id'])
        expect(page.locator('#schedule-view').get_by_role('heading', name='Sessions', exact=True)).to_be_visible()
        two.get_by_role('radio', name='Overlay', exact=True).click()
        expect(two.locator('.wk-grid')).to_have_count(1)
        expect(two.get_by_role('radio', name='Overlay', exact=True)).to_be_focused()
        two.get_by_role('switch', name='Only what differs').uncheck()
        expect(two.locator('.wk-grid')).to_have_count(1)
        two.get_by_role('button', name='Close comparison').click()
        expect(two).to_have_count(0)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_a_supervision_team_starts_with_its_supervisor(browser, live_server, h):
    from .test_browser_schedule_cards import paired
    w = paired(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/people/2026-10-04?edit={w['id']}&look=new")
        page.get_by_role('button', name=re.compile('^All views')).click()
        page.get_by_role('menuitemradio', name='Supervision', exact=True).click()
        team = page.locator('.person-group:has(+ .pg-under)').first
        expect(team).to_have_attribute('data-row-person', h.seed['people'][1])
        expect(page.locator('.pg-under').first).to_have_attribute('data-row-person', h.seed['people'][0])
    finally:
        context.close()


def test_a_month_prints_by_name_or_as_a_calendar_and_a_day_has_one_tab_stop(browser, live_server, h):
    from .test_browser_schedule import _october_with_overlap, watch
    from .test_browser import planner_tool
    _, d, _ = _october_with_overlap(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/day/2026-10-15?edit={d['id']}&look=new")
        hours = page.locator('.wl-hours-body')
        expect(hours).to_have_attribute('role', 'grid')
        expect(hours.locator('[tabindex="0"]')).to_have_count(1)
        show_new(page, f"schedule/month/2026-10-15?edit={d['id']}&look=new")
        planner_tool(page, 'Export…')
        sheet = page.locator('.export-dialog .export-page')
        expect(sheet.first).to_be_visible()
        expect(sheet.locator('.sp-month').first).to_be_visible()
        page.get_by_label('Month shows', exact=True).select_option('lines')
        expect(sheet.locator('.wl-month').first).to_be_visible()
        expect(sheet.locator('.sp-month')).to_have_count(0)
        page.get_by_label('Month shows', exact=True).select_option('names')
        expect(sheet.locator('.sp-month').first).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_a_board_card_says_where_its_session_is(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.get_by_role('button', name='New view').click()
        page.get_by_role('dialog', name='New view').get_by_role('button', name='Board').click()
        expect(page.locator('.wl-board .wl-card .wl-card-place').first).not_to_be_empty()
    finally:
        context.close()


# Makes the row that holds a name just wide enough for it: one pixel less and the name drops to the next line.
JUST_FITS = """n => {let row=n.parentElement;while(getComputedStyle(row).display==='contents')row=row.parentElement;
  const top=()=>n.getBoundingClientRect().top;let width=900;row.style.maxWidth='none';row.style.width=width+'px';
  for(const first=top();width>20&&top()===first;)row.style.width=--width+'px';row.style.width=width+1+'px';return width+1;}"""
# Where everything in that row stands, now and while the pointer rests there: every different picture of it once.
PLACES = """async (n,ms) => {let row=n.parentElement;while(getComputedStyle(row).display==='contents')row=row.parentElement;
  const seen=new Set(),look=()=>seen.add([...row.querySelectorAll('button,.pchip-name')].map(x=>{const r=x.getBoundingClientRect();
    return [r.x,r.y,r.width,r.height].map(Math.round).join(' ');}).join(' | '));
  for(const end=performance.now()+ms;look(),performance.now()<end;)await new Promise(requestAnimationFrame);return [...seen];}"""


def test_a_name_stays_under_the_pointer_where_it_only_just_fits(browser, live_server, h):
    """The ⋯ that comes with the pointer takes no room: a name that got wider dropped to the next line, away from the
    pointer, and its card never opened (#4984)."""
    from .test_browser_schedule import at, checked
    from .test_browser_workbench_schedule import CHANGE
    people = h.seed['people']
    d = checked(h, h.shift(h.workspace('Three on a duty', '2026-10-11', '2026-10-18'), *at(14), people=people)['workspace'])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    card, faults = page.locator('.hovercard'), []

    def stays(place, within):
        names = page.locator(f'#schedule-view {within} button.pchip[data-assignment]')
        expect(names).to_have_count(3)
        name = names.last
        name.scroll_into_view_if_needed()
        width = name.evaluate(JUST_FITS)
        rest = name.evaluate(PLACES, 0)
        name.hover()
        seen = name.evaluate(PLACES, 700)
        if seen != rest or card.count() != 1 or not name.locator('.pchip-more').is_visible():
            faults.append(f'{place}, {width}px: at rest {rest}, then {seen}, cards {card.count()}')
        page.mouse.move(720, 1)
        expect(card).to_have_count(0)
    try:
        week = f"schedule/week/2026-10-14?edit={d['id']}&look=new"
        show_new(page, week)
        page.evaluate(CHANGE, {'rows': 'service', 'columns': 'weekday', 'group': 'none', 'then': 'none'})
        stays('a grid cell', '.mx-item')
        show_new(page, f"schedule/day/2026-10-14?edit={d['id']}&look=new")
        stays('a Day bar', '.wl-session')
        show_new(page, week)
        page.get_by_role('button', name='New view').click()
        page.get_by_role('dialog', name='New view').get_by_role('button', name='Board').click()
        stays('a Board card', '.wl-card')
        assert not faults, '\n'.join(faults)
    finally:
        context.close()


def test_a_month_and_a_coverage_offer_what_the_week_does(browser, live_server, h):
    """Menus, the hover card, the issue marker's own window, the week's number and the words of a gap."""
    from .test_browser_schedule import october, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        edit = f"?edit={d['id']}&look=new"
        show_new(page, 'schedule/month/2026-10-14' + edit)
        menu, card = page.get_by_role('menu'), page.locator('.hovercard')
        line = page.locator('.wl-day:not(.wl-out) .wl-line[data-assignment]:not(.wl-ctx)').first
        line.click(button='right')
        expect(menu.get_by_role('menuitem', name='Replace…')).to_be_visible()
        expect(menu.get_by_role('menuitem', name=re.compile('^Lock this session'))).to_be_visible()
        page.keyboard.press('Escape')
        expect(menu).to_have_count(0)
        # A published day around the draft is grey and read-only.
        expect(page.locator('.wl-day.wl-ctx .wl-line.wl-ctx').first).to_be_visible()
        # The session's card names when, where and the rules; a modifier adds the session to the selection.
        page.mouse.move(2, 2)
        line.hover()
        expect(card).to_contain_text(re.compile(r'\d\d:\d\d–\d\d:\d\d'))
        line.click(modifiers=['Control'])
        expect(line).to_have_class(re.compile('rk-selected'))
        page.keyboard.press('Escape')
        # A day by the keyboard: Shift+F10 opens its menu, Tab goes on to its lines.
        head = line.locator('xpath=ancestor::div[contains(@class,"wl-day ") or @class="wl-day"][1]').locator('.wl-day-head')
        head.focus()
        page.keyboard.press('Shift+F10')
        expect(menu.get_by_role('menuitem', name='Open the week')).to_be_visible()
        expect(menu.get_by_role('menuitem', name=re.compile('^Rules that apply here'))).to_be_visible()
        page.keyboard.press('Escape')
        marker = page.locator('.wl-day-top > button.iss-mark').first
        marker.click()
        expect(page.locator('.iss-pop')).to_be_visible()
        page.keyboard.press('Escape')
        page.get_by_role('button', name=re.compile(r'^Wk \d+.*Open the week$')).nth(1).click()
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        # Coverage says a gap in words, and its cell has the session's menu.
        show_new(page, 'schedule/coverage/2026-10-14' + edit)
        gap = page.locator('.wl-cell.bad, .wl-cell.short').first
        expect(gap.locator('.wl-cell-word')).to_be_visible()
        gap.click(button='right')
        expect(menu.get_by_role('menuitem', name=re.compile('^Rules that apply here'))).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_a_running_auto_schedule_moves_a_month_and_counts_up_coverage(browser, live_server, h):
    from .test_browser_schedule import october, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    # One place filled, as the live view draws it, then the same person taken off again.
    fill = """async selector => {
        const base = document.querySelector('script[src$="start.js"]').src.replace(/start\\.js.*/, '');
        const live = await import(base + 'autoschedule_live.js'), grid = document.querySelector(selector);
        const cell = [...grid.querySelectorAll('[data-session]')].find(n => n.matches('.short,.bad') && !n.closest('.wl-out')), s = cell.dataset.session.split(' ')[0];
        const day = cell.closest('.wl-day')?.querySelector('.wl-day-head').dataset.day || '';
        const view = live.layoutView(grid, {shift: () => null, day: () => day, duty: () => null, name: () => 'New Person', label: () => ''});
        const run = op => view.apply(op, 'none', {add: x => x.write()}, {speed: 1, reduced: true}), said = () => [grid.querySelector('.wl-live')?.textContent || '', cell.querySelector('.wl-n')?.textContent || ''];
        const before = said(); run({t: 'fill', s, p: 'x'}); const after = said(), ringed = view.ring({t: 'fill', s, p: 'x'}).length;
        run({t: 'leave', s, p: 'x'}); return [before, after, ringed > 0, said()];}"""
    try:
        show_new(page, f"schedule/month/2026-10-14?edit={d['id']}&look=new")
        assert page.evaluate(fill, '.wl-month') == [['', ''], ['+ New Person', ''], True, ['', '']]
        show_new(page, f"schedule/coverage/2026-10-14?edit={d['id']}&look=new")
        before, after, ringed, back = page.evaluate(fill, '.wl-cover')
        assert int(after[1].split('/')[0]) == int(before[1].split('/')[0]) + 1 and ringed and back == before
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('role', ['coordinator', 'approver', 'staff'])
def test_year_never_says_that_a_published_day_with_somebody_away_is_well(browser, live_server, h, role):
    """Leave recorded after the rota was published: Year says who is away and what is to fix, in both looks, and gives
    the other published days no verdict. Staff read the published day."""
    from .test_browser_schedule import at, watch
    me, colleague, _ = h.seed['people']
    w = h.workspace('October rota', '2026-10-04', '2026-10-11')
    for day, people in ((4, [me]), (5, [colleague]), (6, [me, colleague])):
        w = h.shift(w, *at(day), people=people)['workspace']
    h.publish(w)
    h.command('coordinator', 'availability.record', {'person_id': colleague, 'kind': 'actual_absence', 'private_reason': 'Synthetic absence',
        'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00'})
    context, page = sign_in(browser, live_server, role, {'width': 1440, 'height': 900}, todays_look=False)
    errors = watch(page)
    day = lambda n: page.locator(f'.wl-yc[data-day="2026-10-{n:02}"]')
    key = page.get_by_role('list', name='Key')
    old = page.get_by_role('region', name='Year view')
    try:
        show_new(page, 'schedule/year/2026-10-04?edit=none')
        if role == 'staff':
            for n in (4, 6):
                expect(day(n)).to_have_accessible_name(f'{n} Oct 2026, published, 1 session')
                expect(day(n)).to_have_class(re.compile(r'\bpublished\b'))
            expect(day(5)).to_have_accessible_name('5 Oct 2026, not planned')
            expect(key).not_to_contain_text('Filled')
            page.evaluate("location.hash = 'schedule/year/2026-10-04?edit=none&look=today'")
            expect(old.get_by_role('button', name='6 Oct 2026: October rota, published, 1 session', exact=True)).to_be_visible()
            assert not errors, errors
            return
        expect(day(5)).to_have_accessible_name('5, 1: 5 Oct 2026, published, 1 away, 1 to fix')
        expect(day(6)).to_have_accessible_name('6, 1: 6 Oct 2026, published, 1 away, 1 to fix')
        expect(day(4)).to_have_accessible_name('4 Oct 2026, published')
        expect(key).to_contain_text('Published')
        expect(key).not_to_contain_text('Nothing to fix')
        day(5).click()
        expect(page.locator('.dock-panel')).to_contain_text('1 session · 1 away · 1 open place')
        page.keyboard.press('Escape')
        page.get_by_role('radio', name='Filled', exact=True).click()
        expect(day(5)).to_have_accessible_name('5 Oct 2026, published, 1 away, 0 of 1 places filled')
        expect(day(6)).to_have_accessible_name('6 Oct 2026, published, 1 away, 1 of 1 places filled')
        expect(day(4)).to_have_accessible_name('4 Oct 2026, published, 1 of 1 places filled when published')
        expect(key).not_to_contain_text('Filled')
        shot(page, f'year-somebody-away-{role}', full_page=False)
        # The week around a single day is drawn from the same numbers.
        show_new(page, 'schedule/day/2026-10-04?edit=none')
        expect(page.locator('.wl-dh[data-day="2026-10-05"]')).to_have_accessible_name(re.compile('0 of 1 places filled, 1 to fix'))
        page.evaluate("location.hash = 'schedule/year/2026-10-04?edit=none&look=today'")
        gone = old.get_by_role('button', name='5 Oct 2026: October rota, published, 1 session, 1 away, 1 open place', exact=True)
        expect(gone.locator('.sd-dot')).to_have_class('sd-dot err')
        fine = old.get_by_role('button', name='4 Oct 2026: October rota, published, 1 session', exact=True)
        expect(fine.locator('.sd-dot')).to_have_class('sd-dot issued')
        expect(page.get_by_role('list', name='Published and draft days')).not_to_contain_text('No issues')
        assert not errors, errors
    finally:
        context.close()
