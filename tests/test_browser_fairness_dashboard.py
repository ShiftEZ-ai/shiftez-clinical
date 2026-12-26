"""The fairness dashboard (v0.8 W3): score and goals, distribution with drill-down, trends, the exposure heatmap,
saved views, staff's own view, phone width, and Compare drafts in the planner."""
import re
import pytest
from playwright.sync_api import expect

from .browser_seed import seeded
from .conftest import sqlite_harness
from .legend_guard import assert_legend_matches
from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, sign_in, navigate, condition, wait_held, planner_tool, route_fetch, fonts_ready  # noqa: F401
from .test_fairness import goal, session
from .test_overtime_offered_api import offer

pytestmark = pytest.mark.browser
OCTOBER = ('2026-10-01', '2026-11-01')


@seeded
def published_month(h):
    """Two published weeks in October: Alex works three duties (one overtime), Jordan two, Taylor one."""
    a, b, c = h.seed['people']
    goal(h, metric='duties', period='month')
    w = h.workspace('October week 1', '2026-10-04', '2026-10-11')
    w = session(h, w, 4, [a, b], overtime=[a])
    w = session(h, w, 5, [a, c])
    h.publish(w)
    w = h.workspace('October week 2', '2026-10-11', '2026-10-18')
    w = session(h, w, 11, [a, b])
    h.publish(w)
    return a, b, c


@pytest.fixture(scope='module')
def _published_month_server(tmp_path_factory, database_template, scenario_cache, request):
    """One published_month database and real API for the journeys that only read it. Each test still opens its own
    browser context; journeys that write (seed more, edit people, save views) keep their own database and server."""
    harnesses = sqlite_harness(tmp_path_factory.mktemp('published-month'), database_template)
    harness = next(harnesses)
    harness.cached_scenario = lambda build, *args, **kw: scenario_cache(harness, build, args, kw)
    published_month(harness)
    environment = pytest.MonkeyPatch()
    server = live_server.__wrapped__(harness, environment, tmp_path_factory.mktemp('published-month-server'), request)
    try:
        origin = next(server)
        environment.undo()  # the forked server read its environment at start; later tests start from the usual one
        yield harness, origin
    finally:
        environment.undo()
        next(server, None)
        next(harnesses, None)


@pytest.fixture
def published_server(browser, _published_month_server):
    """The shared read-only server's origin; sign_in reuses the seed's sign-ins as it does for a per-test `h`."""
    browser.harness, origin = _published_month_server
    return origin


@seeded
def _workload_goal_rota(h):
    a = h.seed['people'][0]
    w = h.workspace()
    for day in (4, 5, 6, 7):
        w = session(h, w, day, [a])
    publication = h.publish(w)
    return w, publication


@seeded
def _upcoming_published_rotas(h):
    goal(h, metric='duties', period='rota')
    for name, month in [('Later published rota', '2027-04'), ('Next published rota', '2027-03')]:
        rota = h.workspace(name, month + '-01', month + '-08')
        rota = h.shift(rota, start=month + '-02T08:00:00+02:00', end=month + '-02T12:00:00+02:00')['workspace']
        h.publish(rota)
    return month + '-01'


@seeded
def _checked_modern_fair_share(h):
    from .test_browser_rule_catalogue import catalogue_rule, line
    policy = catalogue_rule(h, 'fair_share', [line({'apply': {'value': None, 'level': 'medium'}})],
                            settings={'balance_goal': {'metric': 'duties', 'period': 'rota'}})
    w = session(h, h.workspace('Checked October draft'), 4, [h.seed['people'][0]])
    w = h.lifecycle(w, 'validate')['workspace']
    return policy, w


@seeded
def _big_department(h):
    from .test_fairness_dashboard import big_department
    return big_department(h)


def october(page):
    """Custom dates keep the test independent of today's date."""
    page.get_by_label('Period', exact=True).select_option('custom')
    page.get_by_label('From', exact=True).fill(OCTOBER[0])
    page.get_by_label('Until (included)', exact=True).fill('2026-10-31')  # stored end OCTOBER[1]
    page.get_by_label('Until (included)', exact=True).blur()  # leaving the field applies the dates at once
    expect(page.get_by_label('From', exact=True)).to_have_value('Thu 1 Oct 2026')  # the date picker shows the day in full
    expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true')


def group_by(page, label):
    """The collection toolbar's Group menu."""
    page.get_by_role('button', name=re.compile('^Group')).click()
    page.get_by_role('menuitemradio', name=label, exact=True).click()


def section(page, key):
    """One section once the whole dashboard has drawn: sections answer in any order, and one drawn above this one
    later moves it (a menu opened from it then lands off screen)."""
    s = page.locator(f'[data-section={key}]')
    expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true', timeout=60_000)
    expect(s).not_to_have_attribute('aria-busy', 'true', timeout=60_000)
    fold = s.locator('.fx-fold[aria-expanded=false]')  # a part of Look closer is one row until it is opened
    if fold.count():
        fold.click()
        expect(s.locator('.fx-fold')).to_have_attribute('aria-expanded', 'true')
    return s


def against_guide(page):
    """The people's list, opened, against the general guide: every published session in the toolbar's dates. Until somebody
    chooses, it compares with the goal the page leads with, which counts its own period."""
    dist = section(page, 'distribution')
    pick = dist.get_by_label('Compare with', exact=True)
    if pick.is_visible():  # without a goal there is nothing to choose: the guide stands
        pick.select_option(label='General guide (not a goal)')
        dist = section(page, 'distribution')
        expect(pick).to_have_value('')
    return dist


def test_dashboard_draws_every_section_and_drills_down(browser, published_server):
    context, page = sign_in(browser, published_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page,'insights/fairness')
        october(page)
        score = section(page, 'score')
        expect(score).to_contain_text('Schedule score')
        expect(score.locator('.fx-point')).to_have_count(2)  # one point per published rota
        expect(page.locator('.app-footer .page-status')).to_contain_text('Schedule score')  # the headline number, in the footer
        goals = section(page, 'goals')
        expect(goals.locator('.fx-goal')).to_have_count(2)  # authored duties goal plus seeded workload goal
        dist = against_guide(page)
        alex = dist.get_by_role('button', name=re.compile('^Staff 01\\(test\\), .*: 3 duties'))
        expect(alex).to_be_visible()
        # Sort (the toolbar's) orders the list at once, without reloading the dashboard.
        page.get_by_role('button', name='Sort', exact=True).click()
        page.get_by_role('menuitemradio', name='Name', exact=True).click()
        expect(page.get_by_role('button', name=re.compile('^Sort: Name'))).to_be_visible()
        names = dist.locator('.fx-drow .fx-name').all_text_contents()
        assert names == sorted(names), names
        # The toolbar's people search narrows the list at once.
        page.get_by_label('Find a person', exact=True).fill('staff 01')
        expect(dist.locator('.fx-drow')).to_have_count(1)
        page.get_by_label('Find a person', exact=True).fill('')
        expect(dist.locator('.fx-drow')).to_have_count(len(names))
        alex.click()
        drill = page.get_by_role('region', name='Duties · Staff 01(test)')
        expect(drill.locator('section.fx-drill')).to_have_count(2)
        expect(drill.locator('tbody tr')).to_have_count(3)
        drill.get_by_role('button', name='Close panel').click()
        # Any measure, same chart: hours, then overtime (only Alex).
        page.get_by_label('Measure', exact=True).select_option('hours')
        expect(section(page, 'distribution').get_by_role('button', name=re.compile('^Staff 01\\(test\\), .*: 12 h'))).to_be_visible()
        trends = section(page, 'trends')
        trends.get_by_role('button', name=re.compile('^1, Oct 2026: 1 overtime duty')).click()
        who = page.get_by_role('region', name=re.compile(r'^Overtime duties · 2026-10'))  # a docked panel (C26, bc24d200e)
        who.get_by_role('button', name=re.compile('Staff 01\\(test\\)')).click()
        expect(page.get_by_role('region', name='Overtime duties · Staff 01(test)').locator('tbody tr')).to_have_count(1)
        page.keyboard.press('Escape')
        # Exposure: numbers in the cells; arrow keys move; Enter opens the sessions together.
        heat = section(page, 'exposure').locator('table.fx-heat')
        cell = heat.get_by_role('button', name='Staff 01(test) with Staff 02(test): 2')
        expect(cell).to_have_text('2')
        heat.locator('td[tabindex="0"]').focus()
        page.keyboard.press('ArrowRight')
        expect(heat.locator('td[data-i="0"][data-j="1"]')).to_be_focused()
        cell.click()
        expect(page.get_by_role('region', name='Duties shared with a partner · Staff 01(test) with Staff 02(test)').locator('tbody tr')).to_have_count(2)
        page.keyboard.press('Escape')
        # Filter people with the shared condition builder.
        page.get_by_role('button', name='Filter', exact=True).click()
        pop = page.get_by_role('dialog', name='Filter')
        condition(pop, 'Person', ['Staff 02(test)'])
        # Live, like every collection's Filter: no Apply button; the dashboard follows while the popover stays open.
        expect(pop.get_by_role('button', name='Apply')).to_have_count(0)
        expect(section(page, 'distribution').locator('.fx-drow')).to_have_count(1)
        expect(page.locator('.fx-scope')).to_contain_text('Staff 02(test)')
        expect(pop).to_be_visible()
        page.keyboard.press('Escape')
        expect(page.get_by_role('button', name='Filter, 1 active', exact=True)).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_workload_goal_person_opens_its_counted_sessions(browser, live_server, h, scheme):
    from urllib.parse import parse_qs, urlsplit

    w, publication = _workload_goal_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'insights/fairness')
        october(page)
        workload = section(page, 'goals').locator('.fx-goal').and_(page.get_by_role('article', name=re.compile('Fair share|Workload')))
        expect(workload).to_contain_text(re.compile('over the limit|outside the goal'))
        with page.expect_response(lambda r: '/api/fairness/sessions?' in r.url and 'metric=workload' in r.url) as response:
            workload.get_by_role('button', name=re.compile('^Staff 01\\(test\\)')).click()
        assert response.value.status == 200, response.value.text()
        query = parse_qs(urlsplit(response.value.url).query)
        assert query['workspace_id'] == [w['id']] and query['goal_id']
        assert query['starts_on'] == [w['starts_on']] and query['ends_on'] == [w['ends_on']]
        assert not {'assignment_type_ids', 'service_ids', 'location_ids'} & query.keys()
        result = response.value.json()
        assert result['metric'] == 'hours' and result['unit'] == 'h'
        [pub] = result['publications']
        assert pub['publication_id'] == publication['publication_id'] and pub['value'] == 16
        drill = page.get_by_role('region', name='Workload · Staff 01(test)')
        expect(drill.locator('tbody tr')).to_have_count(4)
        expect(drill).to_contain_text('16 h')
    finally:
        context.close()


def test_person_trend_lines_work_groups_and_locations(browser, published_server):
    """Trend lines per person (the furthest from share, or people chosen with the condition builder), each with a colour and
    a dash, a legend that opens the sessions, and a table; grouping by clinic counts only a clinic on click; a location
    filter counts the locations inside it."""
    context, page = sign_in(browser, published_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page,'insights/fairness')
        october(page)
        people = section(page, 'people')
        expect(people.get_by_role('heading', name='Duties per person by month')).to_be_visible()
        expect(people.locator('.fx-series')).to_have_count(3)
        chart = people.get_by_role('img', name=re.compile('^Duties per month for 3 people'))
        expect(chart).to_be_visible()
        dashes = people.locator('.fx-pline').evaluate_all('ls => ls.map(l => getComputedStyle(l).strokeDasharray)')
        assert len(set(dashes)) == 3, dashes  # told apart without colour
        # The people are the shared key's entries (dom.ts legend, LegendUse): each line stamped, each entry usable.
        names = assert_legend_matches(page, root='[data-section=people]')
        assert sum(n.startswith('p:') for n in names) == 3, names
        legend = people.locator('.view-legend').get_by_role('button', name=re.compile('^Staff 01\\(test\\), .*: 3 duties'))
        legend.hover()
        expect(people.locator('svg.fx-focus')).to_have_count(1)
        legend.click()
        expect(page.get_by_role('region', name='Duties · Staff 01(test)').locator('tbody tr')).to_have_count(3)
        page.keyboard.press('Escape')
        people.locator('summary', has_text='as a table').click()
        expect(people.locator('.fx-table tbody tr')).to_have_count(3)
        # Choose whose lines: the shared condition builder.
        people.get_by_role('button', name=re.compile('^People: furthest from share')).click()
        pop = page.get_by_role('dialog', name='People to draw')
        condition(pop, 'Person', ['Staff 01(test)', 'Staff 02(test)'])
        pop.get_by_role('button', name='Apply').click()
        people = section(page, 'people')
        expect(people.locator('.fx-series')).to_have_count(2)
        expect(people.get_by_role('button', name=re.compile('^People: Person is any of'))).to_be_visible()
        # Group by what the work was: clinics, then count only one of them.
        group_by(page, 'Clinic')
        groups = section(page, 'distribution').locator('.fx-groups')
        clinic = groups.get_by_role('button', name=re.compile('^Continuity clinic, 3, 6: 6 duties by 3 people'))
        clinic.click()
        expect(page.locator('.fx-scope')).to_contain_text('Clinics: Continuity clinic')
        expect(section(page, 'distribution').locator('.fx-groups [aria-pressed=true]')).to_have_count(1)
        # A clinic group with a location filter cannot be cut: the page says how to fix it instead of failing.
        page.get_by_role('button', name=re.compile('^Filter')).click()
        pop = page.get_by_role('dialog', name='Filter')
        pop.get_by_role('button', name='Clear all filters').click()  # the popover stays open, emptied
        expect(page.get_by_role('button', name='Filter', exact=True)).to_be_visible()
        expect(page.locator('.fx-scope')).to_be_hidden()
        pop.locator('.field', has_text='or locations').locator('.pick-button').click()
        pop.locator('.picker').get_by_role('option', name='North consulting room', exact=True).check()
        page.keyboard.press('Escape')
        expect(pop.locator('.picker')).to_have_count(0)
        expect(pop.get_by_role('checkbox', name='Include locations inside')).to_be_checked()
        expect(page.locator('.fx-scope')).to_contain_text('Locations: North consulting room and inside')
        expect(section(page, 'distribution').locator('.fx-groups')).to_contain_text('To group by clinic')
        group_by(page, 'Location')
        expect(section(page, 'distribution').locator('.fx-groups')).to_contain_text('North consulting room')
        assert not errors, errors
    finally:
        context.close()


def test_custom_dates_reload_once_they_rest(browser, published_server):
    """Typing a date fires input per keystroke; the dashboard reloads once, after the dates rest, and keeps focus."""
    context, page = sign_in(browser, published_server, 'coordinator', route='insights/fairness')
    try:
        october(page)
        expect(page.locator('.fx-page[data-ready=true]')).to_have_count(1)
        page.clock.install()
        reads = []
        page.on('request', lambda r: '/api/fairness/goals' in r.url and reads.append(r.url))
        until = page.get_by_label('Until (included)', exact=True)
        until.select_text()
        page.keyboard.type('31/10/2028')  # quick keystrokes, each an input
        with page.expect_request_finished(lambda r: '/api/fairness/goals' in r.url):
            page.clock.run_for(1000)
        expect(page.locator('.fx-page[data-ready=true]')).to_have_count(1)
        assert len(reads) == 1, reads
        expect(until).to_be_focused()
        assert 'ends_on=2028-11-01' in reads[0], reads
        expect(page.locator('.fx-page [role=alert]')).to_have_count(0)
        # Leaving the field applies at once.
        until.select_text()
        page.keyboard.type('31/10/2029')
        with page.expect_request_finished(lambda r: '/api/fairness/goals' in r.url):
            page.get_by_label('Measure', exact=True).focus()
        expect(page.locator('.fx-page[data-ready=true]')).to_have_count(1)
        expect(until).to_have_value('Wed 31 Oct 2029')
        assert len(reads) == 2 and 'ends_on=2029-11-01' in reads[1], reads
    finally:
        context.close()


def test_saved_views_group_by_and_density(browser, live_server, h):
    a, b, c = published_month(h)
    goal(h, metric='pair_exposure', aim='min_per_pair', amount=2, period='month',
         partners={'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [b, c]}]})
    # The nearest rota is week 1: Alex has met both partners; Jordan and Taylor have not met.
    report = h.get('coordinator', '/api/fairness/goals?starts_on=2026-10-01&ends_on=2026-11-01')
    assert report['workspace']['starts_on'] == '2026-10-04'
    pair_goal, = [g for g in report['goals'] if g['metric'] == 'pair_exposure']
    assert {(r['person_id'], r['partner_id']) for r in pair_goal['pairs'] if r['status'] != 'within'} == {(b, c), (c, b)}
    context, page = sign_in(browser, live_server, 'coordinator', route='insights/fairness')
    try:
        october(page)
        expect(section(page, 'goals')).to_contain_text('2 pairs outside the goal')  # a pair goal counts pairs, not people
        page.get_by_label('Measure', exact=True).select_option('overtime_duties')
        group_by(page, 'Rank')
        groups = section(page, 'distribution').locator('.fx-groups')
        expect(groups).to_contain_text('Demo practitioners')
        page.get_by_role('button', name=re.compile('^View settings')).click()
        page.get_by_role('radio', name='Compact').click()
        page.get_by_role('checkbox', name='Exposure').uncheck()
        page.keyboard.press('Escape')
        expect(page.locator('.fx-page.compact')).to_be_visible()
        expect(page.locator('[data-section=exposure]')).to_have_count(0)
        expect(page.get_by_role('button', name=re.compile('^View settings'))).to_have_class(re.compile(r'\bon\b'))  # not the default view
        page.get_by_role('button', name=re.compile('^Saved views')).click()
        page.get_by_role('menuitem', name='New view…').click()
        dialog = page.get_by_role('dialog', name='New view')
        dialog.get_by_label('View name', exact=True).fill('Overtime by rank')
        dialog.get_by_role('button', name='Save view').click()
        expect(page.get_by_role('button', name='Saved views: Overtime by rank')).to_be_visible()
        view = next(v for v in h.get('coordinator', '/api/table-views?table=fairness')['views'] if v['name'] == 'Overtime by rank')
        assert view['definition']['fairness']['metric'] == 'overtime_duties' and view['definition']['fairness']['density'] == 'compact'
        # Back to the default view, then the saved one again.
        page.get_by_role('button', name=re.compile('^Saved views')).click()
        page.get_by_role('menuitemradio', name='Default view').click()
        expect(page.get_by_label('Measure', exact=True)).to_have_value('duties')
        # With every section hidden the page says so, instead of standing empty.
        page.get_by_role('button', name=re.compile('^View settings')).click()
        for box in page.locator('.dt-pop-list').filter(has_text='Balance goals').get_by_role('checkbox').all():
            box.uncheck()
        page.keyboard.press('Escape')
        expect(page.get_by_role('heading', name='Every section is hidden')).to_be_visible()
        page.get_by_role('button', name=re.compile('^Saved views')).click()
        page.get_by_role('menuitemradio', name='Overtime by rank').click()
        expect(page.get_by_label('Measure', exact=True)).to_have_value('overtime_duties')
        expect(page.locator('[data-section=exposure]')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (1440, 'dark'), (390, 'light'), (390, 'dark')])
def test_staff_see_only_their_own_numbers_and_phone_fits(browser, live_server, h, width, scheme):
    long_name = 'Alexandra Fictional Department A Training Registrar Morgan'
    published_month(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][0]).display_name = long_name
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page,'insights/fairness')
        october(page)
        expect(page.locator('[data-section=score]')).to_have_count(0)
        # Folded, each part answers with this person's own figures only: never how many others, never a name.
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true', timeout=60_000)
        others = [p['name'] for p in h.get('coordinator', '/api/fairness/distribution?starts_on=2026-10-01&ends_on=2026-11-01')['people'] if p['name'] != long_name]
        assert len(others) == 2
        folded = page.locator('.fx-section.folded')
        expect(folded).to_have_count(4)
        assert not [t for t in folded.all_inner_texts() if any(n in t for n in others)]
        answers = folded.locator('.fx-answer')
        expect(answers).to_have_count(3)  # the first part would repeat the goal above it
        said = answers.all_inner_texts()
        assert not [t for t in said if re.search(r'\d+ of \d+|[Ee]veryone|people|person', t) or any(n in t for n in others)], said
        # The goal above says their own figure once, as the server answers them; the part under it does not repeat it.
        own_goals = h.get('staff', '/api/fairness/goals?starts_on=2026-10-01&ends_on=2026-11-01')['goals']
        assert all([p['name'] for p in g['people']] == [long_name] for g in own_goals)
        lead = max(own_goals, key=lambda g: g['people'][0]['status'] != 'within')
        mine = lead['people'][0]
        expect(page.locator('[data-section=distribution] .fx-answer')).to_have_count(0)
        expect(page.locator('.fx-verdict strong')).to_have_text(re.compile(rf"^{mine['actual']:g} "))
        assert said[1] == '1 overtime duty', said
        # An answer beside its title stands on the same line of text; one under it keeps its distance from the card's edge.
        rows = folded.evaluate_all('''sections => sections.filter(s => s.querySelector('.fx-answer')).map(s => {
            const [title, answer] = [s.querySelector('.fx-fold'), s.querySelector('.fx-answer')];
            const base = n => {const mark = document.createElement('span'); mark.style.display = 'inline-block'; n.append(mark);
                const y = mark.getBoundingClientRect().bottom; mark.remove(); return y;};
            return {beside: answer.getBoundingClientRect().left > title.getBoundingClientRect().right, apart: Math.abs(base(title) - base(answer)),
                under: s.getBoundingClientRect().bottom - answer.getBoundingClientRect().bottom};})''')
        assert any(r['beside'] for r in rows), rows
        assert all(r['apart'] <= 1 for r in rows if r['beside']) and all(r['under'] >= 10 for r in rows), rows
        dist = section(page, 'distribution')
        expect(dist.locator('.fx-drow')).to_have_count(1)
        expect(dist).to_contain_text(long_name)
        expect(dist.locator('.fx-val')).to_have_text(f"{mine['actual']:g}")
        for name in others:
            expect(dist).not_to_contain_text(name)
            expect(section(page, 'goals')).not_to_contain_text(name)
        dist = against_guide(page)
        expect(dist.locator('.fx-drow')).to_have_count(1)
        expect(dist).to_contain_text(long_name)
        expect(section(page, 'exposure').locator('tbody tr')).to_have_count(1)
        goals = section(page, 'goals')
        expect(goals).not_to_contain_text('No trend yet')  # staff never get the goal score or trend
        # Planner-only controls are not offered: grouping, people conditions, the rows of the matrix.
        expect(page.get_by_role('button', name=re.compile('^Group'))).to_have_count(0)
        expect(page.get_by_role('button', name=re.compile('^Sort'))).to_have_count(0)  # one row of their own
        expect(page.get_by_label('Find a person', exact=True)).to_have_count(0)
        expect(page.locator('.app-footer .page-status')).not_to_contain_text('Schedule score')
        expect(page.get_by_role('button', name=re.compile('^Rows:'))).to_have_count(0)
        # Staff keep four sidebar pages; Insights is a link on Home (and Ctrl K).
        expect(page.locator('#department-nav [data-route=insights]')).to_have_count(0)
        assert page.evaluate('document.scrollingElement.scrollWidth <= innerWidth + 1')
        own = dist.get_by_role('button', name=re.compile('^' + re.escape(long_name) + ', .*: 3 duties'))
        own.focus()
        expect(own).to_be_focused()
        own.press('Enter')
        drill = page.get_by_role('region', name='Duties · ' + long_name, exact=True)
        expect(drill.locator('tbody tr')).to_have_count(3)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        drill.get_by_role('button', name='Close panel', exact=True).focus()
        page.keyboard.press('Escape')
        expect(drill).to_have_count(0)
        expect(own).to_be_focused()
    finally:
        context.close()


def test_empty_department_shows_one_published_only_empty_state(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', route='insights/fairness')
    try:
        expect(page.get_by_role('heading', name='Nothing published yet', exact=True)).to_be_visible()
        expect(page.locator('.fx-page .empty-state')).to_have_count(1)
        expect(page.locator('.fx-section, .fx-drow, table.fx-heat')).to_have_count(0)
        # Nothing to filter, group or sort yet: no toolbar, one way forward (I-01, I-02).
        expect(page.get_by_label('Period', exact=True)).to_have_count(0)
        expect(page.get_by_role('button', name=re.compile('^View settings'))).to_have_count(0)
        page.locator('.fx-page').get_by_role('button', name='Open Schedule', exact=True).click()
        expect(page).to_have_url(re.compile(r'#schedule'))
    finally:
        context.close()


@pytest.mark.parametrize('select_empty', [False, True], ids=['default', 'selected-empty'])
def test_fairness_reaches_the_next_published_rota(browser, live_server, h, select_empty):
    starts_on = _upcoming_published_rotas(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, route='insights/fairness')
    try:
        period = page.get_by_label('Period', exact=True)
        if select_empty:
            period.select_option('next_3_months')
            goals = section(page, 'goals')
            # One read, one message: the score card has nothing of its own to say.
            expect(page.locator('[data-section=score]')).to_be_hidden()
            expect(goals).to_contain_text('No published rota in this period.')
            expect(goals.locator('.fx-goal')).to_have_count(0)
            expect(period).to_have_value('next_3_months')
            expect(page.get_by_role('button', name='Next month', exact=True)).to_be_visible()
            goals.get_by_role('button', name='Show upcoming published rota', exact=True).press('Enter')

        expect(period).to_have_value('custom')
        expect(section(page, 'goals').locator('.fx-goal').first).to_be_visible()
        section(page, 'goals').get_by_role('button', name='Open this rota', exact=True).click()
        expect(page).to_have_url(re.compile('#schedule/month/' + starts_on))
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
    finally:
        context.close()


@pytest.mark.parametrize('role,width,scheme', [('coordinator', 1440, 'light'), ('staff', 390, 'dark')])
def test_checked_draft_and_modern_fair_share_appear_only_after_publication(browser, live_server, h, role, width, scheme):
    policy, w = _checked_modern_fair_share(h)
    draft = h.get('coordinator', '/api/fairness/goals?workspace_id=' + w['id'])
    assert draft['schedule'] is not None and len(draft['goals']) == 1
    assert draft['goals'][0]['policy_id'] == policy['id']
    assert h.get(role, '/api/fairness/goals')['workspace'] is None
    context, page = sign_in(browser, live_server, role, viewport={'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'insights/fairness')
        dashboard = page.locator('.fx-page')
        expect(dashboard.get_by_role('heading', name='Nothing published yet', exact=True)).to_be_visible()
        expect(dashboard).to_contain_text('once a rota is published')
        # Open Schedule for every role that can open it, staff included (LIVE-11; it replaced review #556's planners-only).
        expect(dashboard.get_by_role('button', name='Open Schedule', exact=True)).to_have_count(1)
        expect(dashboard).not_to_contain_text('No balance goals')
        expect(dashboard).not_to_contain_text('No score yet')
        expect(dashboard.locator('.fx-section')).to_have_count(0)
        expect(page.locator('.app-footer .page-status')).not_to_contain_text('Schedule score')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        h.publish(w)
        page.reload()
        october(page)
        expect(dashboard.get_by_role('heading', name='Nothing published yet', exact=True)).to_have_count(0)
        expect(section(page, 'goals').locator('.fx-goal')).to_have_count(1)
        expect(against_guide(page).get_by_role('button', name=re.compile('^Staff 01\\(test\\), .*: 1 dut'))).to_be_visible()
        if role == 'coordinator':
            # One published rota: no one-dot chart and no key for it (QA-043): its score, and in words whether it can be published.
            score = section(page, 'score')
            expect(score.locator('.fx-point, .fx-trend')).to_have_count(0)
            expect(score.locator('.fx-score-num')).to_have_text(re.compile(r'^[\d.]+/ 100(Publishable|Not publishable)'))
            expect(score.locator('.view-legend:visible')).to_have_count(0)
        else:
            expect(dashboard.locator('[data-section=score]')).to_have_count(0)
            expect(section(page, 'distribution').locator('.fx-drow')).to_have_count(1)
            expect(section(page, 'goals')).not_to_contain_text('Staff 02(test)')
    finally:
        context.close()


@pytest.mark.parametrize('role', ['coordinator', 'staff'])
def test_hidden_goals_still_wait_for_the_publication_source_and_offer_retry(browser, live_server, h, role):
    context, page = sign_in(browser, live_server, role)
    held, period = [], []  # every held goals read; those asked for the new period
    hold = lambda route: (held.append(route), period.append(route) if route.request.url != held[0].request.url else None)
    pattern = '**/api/fairness/goals**'
    try:
        # The toolbar shows while the publication source is read (with nothing published it then goes, I-01).
        page.route(pattern, hold)
        page.evaluate("location.hash = 'insights/fairness'")
        wait_held(page, held)
        if role == 'coordinator':  # staff have no View settings (I-19): their goals section stays shown
            page.get_by_role('button', name=re.compile('^View settings')).click()
            page.get_by_role('checkbox', name='Schedule score', exact=True).uncheck()
            page.get_by_role('checkbox', name='Balance goals', exact=True).uncheck()
            page.keyboard.press('Escape')
        page.get_by_label('Period', exact=True).select_option('next_3_months')
        wait_held(page, period)  # the redraw asks again, for the new period
        for route in held:
            if route is not period[-1]:
                route.fulfill(status=500, content_type='application/json', body='{"error":{"code":"INTERNAL","message":"Superseded."}}')
        held[:] = [period[-1]]
        # Other sections settle, but this required source still owns the final report state.
        # Besides them only the people's list waits, since it compares with a goal; staff also see the goals section wait.
        expect(page.locator('.fx-section[aria-busy=true]')).to_have_count(1 if role == 'coordinator' else 2)
        expect(page.locator('[data-section=distribution]')).to_have_attribute('aria-busy', 'true')
        expect(page.locator('.fx-section')).to_have_count(4 if role == 'coordinator' else 5)
        expect(page.locator('.fx-page')).not_to_have_attribute('data-ready', 'true')
        held.pop().fulfill(status=500, content_type='application/json',
                           body='{"error":{"code":"INTERNAL","message":"The server is busy."}}')
        expect(page.locator('.fx-page').get_by_role('alert')).to_contain_text(('Couldn’t load the fairness report.' if role == 'coordinator' else 'Couldn’t load balance goals.') + ' The server is busy.')
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true')
        expect(page.locator('.fx-section[aria-busy=true]')).to_have_count(0)  # nothing goes on waiting for what failed
        page.unroute(pattern, hold)
        page.locator('.fx-page').get_by_role('button', name='Retry' if role == 'coordinator' else 'Retry loading balance goals', exact=True).click()
        expect(page.get_by_role('heading', name='Nothing published yet', exact=True)).to_be_visible()
        expect(page.locator('.fx-section, .fx-page [role=alert]')).to_have_count(0)
    finally:
        context.close()


def test_a_section_that_did_not_load_keeps_its_heading_and_retries(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    failing = {'on': True}
    page.route('**/api/fairness/**', lambda route: route.fulfill(status=500, content_type='application/json',
                                                                 body='{"error":{"code":"INTERNAL","message":"The server is busy."}}')
               if failing['on'] else route.continue_())
    try:
        page.evaluate("location.hash = 'insights/fairness'")  # navigate() would refuse the error notes this test wants
        exposure = section(page, 'exposure')
        expect(exposure.get_by_role('heading', name='Exposure')).to_be_visible()  # which section failed is still said
        expect(exposure).to_contain_text('Couldn’t load exposure. The server is busy.')
        expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true')
        expect(page.locator('.fx-page .loading, .fx-page .fx-answer')).to_have_count(0)  # no answer without its figures, and none still loading
        failing['on'] = False
        exposure.get_by_role('button', name='Retry loading exposure', exact=True).click()
        expect(page.get_by_role('heading', name='Nothing published yet', exact=True)).to_be_visible()
        expect(page.locator('.fx-section, .fx-page .notice')).to_have_count(0)  # the successful source replaces all failed sections
    finally:
        context.close()


def test_compare_drafts_shows_parts_goals_and_people(browser, live_server, h):
    a, b, c = h.seed['people']
    goal(h, metric='duties', period='rota')
    first = session(h, h.workspace('Draft A, the long-named October option'), 4, [a, b])
    second = session(h, h.workspace('Draft B, the long-named October option'), 4, [a])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        h.get('coordinator', f"/api/workspaces/{first['id']}/compare?other_id={second['id']}")
        navigate(page, 'planner')
        planner_tool(page, 'Compare side by side')
        dialog = page.locator('#schedule-view')  # Side by side: the comparison replaces the view, inline
        other = dialog.locator('select option', has_text='Draft').first.get_attribute('value')
        dialog.get_by_label('Compare with', exact=True).select_option(other)
        compare = dialog.locator('.fx-compare')
        expect(compare).to_contain_text('Score parts')
        expect(compare).to_contain_text('Coverage')
        expect(compare).to_contain_text('Balance goals')
        # Every column, the change included, shows without scrolling the tables sideways.
        assert compare.locator('.table-scroll').evaluate_all('ts => ts.every(t => t.scrollWidth <= t.clientWidth + 1)')
        page.set_viewport_size({'width': 390, 'height': 844})  # phone: nothing wider than the sheet (tables scroll inside)
        page.wait_for_function('() => window.innerWidth === 390')
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1'), 'compare overflows at 390px'
    finally:
        context.close()


@pytest.fixture
def big_department_dashboard(browser, live_server, h):
    _big_department(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page,'insights/fairness')
        page.get_by_label('Period', exact=True).select_option('custom')
        page.get_by_label('From', exact=True).fill('2025-10-01')
        page.get_by_label('Until (included)', exact=True).fill('2026-09-30')
        page.get_by_label('Until (included)', exact=True).blur()  # leaving the field applies the dates at once
        expect(page.locator('.fx-page[data-ready=true]')).to_have_count(1, timeout=120_000)
        built = int(page.locator('.fx-page').get_attribute('data-render-ms'))
        print('fairness dashboard build ms', built)
        yield page, built
    finally:
        context.close()


def test_big_department_renders_quickly(big_department_dashboard):
    """150 people and a year of publications: every section draws; the heatmap shows the 30 x 30 people with the most
    sessions together (not 153 x 153 cells) and says so."""
    page, _ = big_department_dashboard
    expect(page.locator('.fx-page [role=alert]')).to_have_count(0)
    # The goal counts the 150 who can work its sessions, and says that three are not in it; everybody is one press away.
    dist = section(page, 'distribution')
    expect(dist.locator('.fx-drow')).to_have_count(150)
    expect(dist.locator('.fx-left-out')).to_contain_text('3 people are not in this goal')
    dist.get_by_role('button', name='Show everyone', exact=True).click()
    expect(section(page, 'distribution').get_by_label('Compare with', exact=True)).to_have_value('')
    expect(page.locator('.fx-left-out')).to_have_count(0)
    expect(page.locator('.fx-drow')).to_have_count(153)
    expect(page.locator('table.fx-heat tbody tr')).to_have_count(30)
    expect(page.locator('table.fx-heat thead th.fx-col:not(.fx-total)')).to_have_count(30)
    expect(page.locator('[data-section=exposure] .fx-legend')).to_have_count(0)
    expect(page.locator('[data-section=exposure] .fx-cap')).to_contain_text('of 153 × 153')
    expect(page.locator('[data-section=score] .fx-point')).to_have_count(12)
    # Long names end in … inside each goal card; the counts beside them stay whole.
    spill = page.locator('.fx-goal').evaluate_all('''cards => cards.filter(c => { const r = c.getBoundingClientRect().right;
        return [...c.querySelectorAll('.fx-link')].some(b => b.getBoundingClientRect().right > r + 1
            || b.querySelector('small').getBoundingClientRect().right > b.getBoundingClientRect().right + 1); }).length''')
    assert spill == 0, spill


@pytest.mark.wall_benchmark
def test_big_department_dashboard_cpu_budget(big_department_dashboard):
    # The page's own build time excludes network delay on a busy CI runner.
    _, built = big_department_dashboard
    assert built < 5000, built


def test_staff_empty_goals_do_not_send_them_to_rules(browser, live_server, h):
    [seeded] = h.get('admin', '/api/policies?status=active')['policies']
    assert seeded['definition']['rule']['id'] == 'fair_share'
    h.command('approver', 'policy.retire', {'reason': 'Exercise fairness without goals'}, seeded['id'], seeded['revision'])
    h.publish(session(h, h.workspace(), 4, [h.seed['people'][0]]))
    context, page = sign_in(browser, live_server, 'staff', route='insights/fairness')
    try:
        goals = section(page, 'goals')
        expect(goals).to_contain_text('Your coordinator has not set any goals')
        expect(goals).not_to_contain_text('under Rules')
    finally:
        context.close()


NODE_BUDGET = 4_500  # 153 people, a year: 4,866 nodes with eager tables, 3,732 lazy (PI-4)


CONTRAST = """td => {
  const rgb = c => { const n = c.match(/[\\d.]+/g).map(Number); return c.startsWith('color(') ? n.slice(0, 3).map(v => v * 255) : n.slice(0, 3); };
  const lum = c => { const [r, g, b] = rgb(c).map(v => { v /= 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }); return .2126 * r + .7152 * g + .0722 * b; };
  return [1, 2, 3, 4, 5].map(k => { td.className = 'heat-' + k; const s = getComputedStyle(td);
    const [a, b] = [lum(s.color), lum(s.backgroundColor)].sort((x, y) => y - x); return Math.round((a + .05) / (b + .05) * 100) / 100; });
}"""


def test_heatmap_numbers_are_legible_in_both_themes(browser, published_server):
    """Every heat level keeps its number at 4.5:1 or better, light and dark."""
    context, page = sign_in(browser, published_server, 'coordinator')
    try:
        navigate(page,'insights/fairness')
        october(page)
        cell = section(page, 'exposure').get_by_role('button', name='Staff 01(test) with Staff 02(test): 2')
        for scheme in ('light', 'dark'):
            page.emulate_media(color_scheme=scheme)
            ratios = cell.evaluate(CONTRAST)
            assert min(ratios) >= 4.5, (scheme, ratios)
    finally:
        context.close()


@pytest.mark.parametrize('role, viewport', [('auditor', None), ('programme_lead', {'width': 390, 'height': 844})])
def test_auditors_and_programme_leads_read_everyone_and_the_wishes(browser, live_server, h, role, viewport):
    """Read-only: every person's numbers, the score, the wishes, and no way to add a goal or a wish. A programme lead
    has no published-rota page, so the drill-down offers no link there."""
    from .governance_support import identity
    published_month(h)
    if role == 'programme_lead':
        identity(h, role, ['programme_lead'])
    context, page = sign_in(browser, live_server, role, viewport=viewport)
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page,'insights/fairness')
        october(page)
        expect(section(page, 'score')).to_contain_text('Schedule score')
        expect(section(page, 'goals').locator('.fx-goal')).to_have_count(2)  # authored duties goal plus seeded workload goal
        dist = against_guide(page)
        expect(dist.locator('.fx-drow')).to_have_count(3)
        dist.get_by_role('button', name=re.compile('^Staff 01\\(test\\), .*: 3 duties')).click()
        drill = page.get_by_role('region', name='Duties · Staff 01(test)')
        expect(drill.locator('tbody tr')).to_have_count(3)
        # Both read the Schedule, so both can open the published rota behind a duty.
        expect(drill.get_by_role('button', name='Open rota')).to_have_count(2)
        page.keyboard.press('Escape')
        wishes = page.get_by_role('region', name='Wishes')
        expect(wishes.get_by_label('Whose wishes', exact=True)).to_be_visible()
        expect(wishes.get_by_role('button', name='Add a wish')).to_have_count(0)
        expect(page.get_by_role('button', name='Open rules')).to_have_count(0)
        assert page.evaluate('document.scrollingElement.scrollWidth <= innerWidth + 1')
        assert not errors, errors
    finally:
        context.close()


def test_overtime_shares_and_workload_show_the_hours_each_person_offered(browser, live_server, h):
    a, b, _ = h.seed['people']
    offer(h, a, '2026-10-04', '2026-10-05', '08:00', '12:00')
    offer(h, b, '2026-10-04', '2026-10-05', '08:00', '16:00')
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    w = h.shift(h.workspace('October week 1', '2026-10-04', '2026-10-11'), start, end,
        people=[{'person_id': p, 'start': start, 'end': end, 'overtime': True} for p in (a, b)])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'coordinator', route='insights/fairness')
    try:
        october(page)
        page.get_by_label('Measure', exact=True).select_option('overtime_hours')
        table = section(page, 'distribution').locator('details.fx-table')
        table.locator('summary').click()
        expect(table.locator('th')).to_contain_text(['Person', 'Overtime offered (h)'])
        expect(table.locator('tr').filter(has_text='Staff 01(test)').locator('td').nth(1)).to_have_text('4')
        expect(table.locator('tr').filter(has_text='Staff 02(test)').locator('td').nth(1)).to_have_text('8')
        page.get_by_label('Measure', exact=True).select_option('duties')
        table = section(page, 'distribution').locator('details.fx-table')
        table.locator('summary').click()  # built when opened (perf PI-4)
        expect(table.locator('th')).to_contain_text(['Person', 'Days available'])
        navigate(page, 'insights/workload')
        workload = page.locator('#main table')
        expect(workload.get_by_role('columnheader', name=re.compile('Overtime offered'))).to_be_visible()
        expect(workload.locator('tr').filter(has_text='Staff 02(test)')).to_contain_text('8')
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'staff', route='insights/workload')  # Alex: their own line, not a table
    try:
        expect(page.locator('.workload-mine')).to_contain_text('4 h overtime offered')
    finally:
        context.close()


FONT_ON_SCREEN = "n => n.getScreenCTM().a * parseFloat(getComputedStyle(n).fontSize)"


def test_charts_and_rows_stay_legible_beside_the_drill_panel(browser, published_server):
    """I-06, I-10, I-18: chart ticks keep at least 11px on screen while the drill-down panel narrows the page; the
    drill table shows day, time and duty; the expected band is drawn in both themes."""
    context, page = sign_in(browser, published_server, 'coordinator', route='insights/fairness')
    try:
        october(page)
        dist = against_guide(page)
        dist.get_by_role('button', name=re.compile('^Staff 01\\(test\\), .*: 3 duties')).click()
        drill = page.get_by_role('region', name='Duties · Staff 01(test)')
        expect(drill.locator('tbody tr')).to_have_count(3)
        expect(drill.locator('section.fx-drill').first.locator('thead th')).to_have_text(['Day', 'Time', 'Duty'])
        expect(drill.locator('tbody tr').first.locator('td').nth(1)).to_have_text(re.compile(r'^\d\d:\d\d–\d\d:\d\d$'))
        ticks = page.locator('.fx-page .fx-tick')
        expect(ticks.first).to_be_visible()
        sizes = ticks.evaluate_all('nodes => nodes.map(' + FONT_ON_SCREEN + ')')
        assert sizes and min(sizes) >= 10.9, sizes
        drill.get_by_role('button', name='Close panel').click()
        band = dist.locator('.fx-drow .fx-band').first
        for scheme in ('light', 'dark'):
            page.emulate_media(color_scheme=scheme)
            assert band.evaluate('n => getComputedStyle(n).boxShadow') != 'none'
    finally:
        context.close()


def test_phone_rows_keep_their_status_inside_the_row(browser, published_server):
    """I-27: at 390px every distribution row shows its status mark inside the row, not cut off."""
    context, page = sign_in(browser, published_server, 'coordinator', viewport={'width': 390, 'height': 844}, route='insights/fairness')
    try:
        october(page)
        rows = section(page, 'distribution').locator('.fx-drow')
        expect(rows.first).to_be_visible()
        outside = rows.evaluate_all("""rows => rows.filter(r => { const s = r.querySelector('.fx-status'); if (!s || !s.textContent && !s.firstElementChild) return false;
          const a = r.getBoundingClientRect(), b = s.getBoundingClientRect(); return b.width === 0 || b.right > a.right + 1 || b.left < a.left - 1; }).length""")
        assert outside == 0
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


def test_find_reuses_the_drawn_rows(browser, published_server):
    """Perf PI-4: searching and clearing the search shows the same row nodes again instead of building new ones."""
    context, page = sign_in(browser, published_server, 'coordinator', route='insights/fairness')
    try:
        october(page)
        dist = section(page, 'distribution')
        expect(dist.locator('.fx-drow')).to_have_count(3)
        dist.locator('.fx-drow').evaluate_all('rows => rows.forEach(r => { r.__kept = true; })')
        page.get_by_label('Find a person', exact=True).fill('staff 01')
        expect(dist.locator('.fx-drow')).to_have_count(1)
        page.get_by_label('Find a person', exact=True).fill('')
        expect(dist.locator('.fx-drow')).to_have_count(3)
        assert dist.locator('.fx-drow').evaluate_all('rows => rows.every(r => r.__kept === true)')
    finally:
        context.close()


def test_big_department_builds_tables_only_when_opened(big_department_dashboard):
    """Perf PI-4 budget: the "as a table" views stay unbuilt until opened, which keeps the page's DOM small."""
    page, _ = big_department_dashboard
    expect(page.locator('details.fx-table')).not_to_have_count(0)
    expect(page.locator('details.fx-table table')).to_have_count(0)
    nodes = page.evaluate("document.querySelectorAll('.fx-page *').length")
    print('fairness dashboard nodes', nodes)
    assert nodes < NODE_BUDGET, nodes
    table = page.locator('details.fx-table').first
    table.locator('summary').click()
    expect(table.locator('table')).to_have_count(1)


@pytest.mark.parametrize('width', [1440, 390])
def test_long_measure_headers_fit_their_columns(browser, published_server, width):
    """I-27 / I-29 (review #556): a long measure name heading the value column (Overtime duties, Overtime hours) stays
    inside its column: it never runs into Expected, and both headers stay over their numbers."""
    context, page = sign_in(browser, published_server, 'coordinator', viewport={'width': width, 'height': 900}, route='insights/fairness')
    try:
        october(page)
        for measure in ('overtime_duties', 'overtime_hours'):  # both counted for Alex (published_month)
            page.get_by_label('Measure', exact=True).select_option(measure)
            dist = section(page, 'distribution')
            head = dist.locator('.fx-dhead')
            expect(head).to_be_visible()
            boxes = head.evaluate("""h => [...h.children].map(s => { const r = s.getBoundingClientRect(), c = document.createRange();
              c.selectNodeContents(s); const t = c.getBoundingClientRect(); return {left: r.left, right: r.right, textLeft: t.left, textRight: t.right, shown: r.width > 0}; })""")
            value, expected = boxes[2], boxes[3]
            # The text stays inside its own cell, so the two headers never touch.
            assert value['textRight'] <= value['right'] + 1 and value['textLeft'] >= value['left'] - 1, (measure, value)
            assert expected['textLeft'] >= expected['left'] - 1 and value['textRight'] < expected['textLeft'], (measure, value, expected)
            row = dist.locator('.fx-drow').first
            if row.count():
                cells = row.evaluate("r => ['.fx-val', '.fx-expv'].map(s => r.querySelector(s).getBoundingClientRect().right)")
                assert abs(cells[0] - value['right']) <= 2 and abs(cells[1] - expected['right']) <= 2, (measure, cells, value, expected)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


@pytest.mark.parametrize('width', [1440, 1100, 760])
def test_choices_and_words_fit_their_boxes_even_when_longer(browser, published_server, width):
    """The period ran under its own caret, a row's status was wider than its column, and the score's points broke over two
    lines. Each box takes its width from its words, so longer ones fit too, and the bars still share one start and end."""
    context, page = sign_in(browser, published_server, 'coordinator', viewport={'width': width, 'height': 900}, route='insights/fairness')
    # The text's own width against the room the select leaves it (its padding holds the caret).
    fits = """s => { const c = getComputedStyle(s), x = document.createElement('canvas').getContext('2d'); x.font = c.font;
      return x.measureText(s.selectedOptions[0].text).width <= s.clientWidth - parseFloat(c.paddingLeft) - parseFloat(c.paddingRight) + 1
        && parseFloat(c.paddingRight) >= 20; }"""
    rows = """d => [...d.querySelectorAll('.fx-drow')].map(r => { const s = r.querySelector('.fx-status'), t = r.querySelector('.fx-track').getBoundingClientRect();
      return {fits: s.scrollWidth <= s.clientWidth + 1 && s.getBoundingClientRect().right <= r.getBoundingClientRect().right + 1, left: Math.round(t.left), width: Math.round(t.width)}; })"""
    try:
        fonts_ready(page)
        period = page.get_by_label('Period', exact=True)
        period.select_option('last_12_months')
        assert period.evaluate(fits)
        assert period.evaluate("s => { s.selectedOptions[0].text = 'Past 12 months + the whole of next month'; return (" + fits + ")(s); }")
        october(page)
        dist = section(page, 'distribution')
        expect(dist.locator('.fx-status').first).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        for words in (None, 'Inside the expected range'):
            if words:
                dist.locator('.fx-status').evaluate_all('(ns, w) => ns.forEach(n => n.append(w))', words)
            drawn = dist.evaluate(rows)
            assert all(r['fits'] for r in drawn), (words, drawn)
            assert len({(r['left'], r['width']) for r in drawn}) == 1, (words, drawn)
        points = section(page, 'score').locator('.score-bar small')
        expect(points.first).to_be_visible()
        assert points.evaluate_all('''ns => ns.every(n => { const r = document.createRange(); r.selectNodeContents(n); return r.getClientRects().length <= 1; })''')
    finally:
        context.close()


def test_goal_cards_are_named_once_with_their_period(browser, published_server):
    """LIVE-42: one rule's per-week targets read "<rule> · <week>", never "<rule> target target" five times alike."""
    import json
    context, page = sign_in(browser, published_server, 'coordinator')

    def weekly(route):
        reply = route_fetch(route)
        data = reply.json()
        if data.get('goals'):
            template = data['goals'][0]
            data['goals'] = [{**template, 'goal_id': f'{template["goal_id"]}:{n}', 'name': 'Weekly clinical target target',
                              'starts_on': start, 'ends_on': end} for n, (start, end) in enumerate([('2026-10-04', '2026-10-11'), ('2026-10-11', '2026-10-18')])]
        route.fulfill(response=reply, body=json.dumps(data))

    try:
        page.route(re.compile(r'/api/fairness/goals\?'), weekly)
        navigate(page, 'insights/fairness')
        october(page)
        names = page.locator('.fx-lead-name, .fx-goal-name h3')
        expect(names).to_have_count(2)
        assert [n.removesuffix(' · Duties').removesuffix(' · Workload') for n in names.all_text_contents()] == ['Weekly clinical target · 4 Oct 2026 – 10 Oct 2026', 'Weekly clinical target · 11 Oct 2026 – 17 Oct 2026']
    finally:
        context.close()


def test_all_people_outside_a_goal_band_open_in_the_dock(browser, published_server):
    """C26: "All N" under a Balance goal docks the list beside the page (never a modal); a long list has the panel
    search; Esc clears the search first, then closes the panel, and focus goes back to "All N"."""
    import json
    context, page = sign_in(browser, published_server, 'coordinator')
    names = ['Avery Stone', 'Blake Rowe', 'Casey Hart', 'Drew Lane', 'Emery Fox', 'Finley Moss', 'Gray Pike', 'Harper Vale', 'Quinn Reed']

    def many(route):
        reply = route_fetch(route)
        data = reply.json()
        for g in data.get('goals') or []:
            g['people'] = [{'person_id': f'invented-{n}', 'name': name, 'actual': 9, 'expected': 3, 'status': 'above'} for n, name in enumerate(names)]
            g['pairs'] = []
        route.fulfill(response=reply, body=json.dumps(data))

    try:
        page.route(re.compile(r'/api/fairness/goals\?'), many)
        navigate(page, 'insights/fairness')
        october(page)
        opener = section(page, 'goals').get_by_role('button', name=f'All {len(names)}').first
        opener.click()
        expect(page.locator('dialog[open]')).to_have_count(0)
        dock = page.locator('.side-panel.dock-panel')
        expect(dock).to_be_visible()
        expect(dock).to_contain_text(f'{len(names)} outside the goal')
        find = dock.get_by_role('searchbox', name='Find a person')
        expect(find).to_be_focused()
        items = dock.locator('.fx-list > li')
        expect(items).to_have_count(len(names))
        find.fill('quinn')
        expect(items.filter(visible=True)).to_have_count(1)
        expect(items.filter(visible=True)).to_contain_text('Quinn Reed')
        find.fill('nobody here')
        expect(dock.get_by_text('No one matches')).to_be_visible()
        page.keyboard.press('Escape')
        expect(find).to_have_value('')
        expect(items.filter(visible=True)).to_have_count(len(names))
        expect(dock).to_be_visible()
        page.keyboard.press('Escape')
        expect(dock).to_have_count(0)
        expect(opener).to_be_focused()
    finally:
        context.close()

def test_insights_asks_once_per_distribution_url_across_rebuilds_without_console_errors(browser, published_server):
    """QA-115: the page rebuilt while its slow reads are on their way (Back, a live update) joins them, and once they
    have answered a revisit asks nothing again: one request per distinct distribution URL. QA-116: its charts redraw
    for their width without a ResizeObserver loop error (or any other console error)."""
    context, page = sign_in(browser, published_server, 'auditor')
    asked, errors, held, holding = [], [], [], [True]
    page.on('request', lambda r: asked.append(r.url) if '/api/fairness/distribution?' in r.url else None)
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route('**/api/fairness/distribution?**', lambda route: held.append(route) if holding[0] else route.continue_())
    try:
        page.evaluate("location.hash = 'insights/fairness'")
        wait_held(page, held)
        for key in ('home', 'insights/fairness', 'home', 'insights/fairness'):
            navigate(page, key)
        holding[0] = False
        for route in held:
            route.continue_()
        section(page, 'distribution')
        october(page)  # new dates: new URLs, each asked once, and charts drawn from data
        section(page, 'people')
        expect(page.locator('.fx-fit svg').first).to_be_visible()  # a chart drawn for its box (boxChart)
        navigate(page, 'home')
        navigate(page, 'insights/fairness')
        section(page, 'distribution')
        assert asked and len(asked) == len(set(asked)), asked
        assert errors == []
    finally:
        context.close()


def test_schedule_score_shows_an_amended_publication_without_plotting_a_score(browser, live_server, h):
    from .test_fairness_dashboard import publish_amendment

    a, b, _ = published_month(h)
    original = h.get('coordinator', '/api/fairness/goals?starts_on=2026-10-01&ends_on=2026-11-01')['score_trend']
    amended = publish_amendment(h, original[-1]['publication_id'])
    name = h.get('coordinator', '/api/publications/' + amended)['snapshot']['workspace']['name']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'insights/fairness')
        october(page)
        score = section(page, 'score')
        # This rota's own score is the figure itself, said once; the amended one beside it has none.
        expect(score.locator('.fx-score-num')).to_have_text(re.compile(r'^[\d.]+/ 100'))
        expect(score.locator('.fx-one')).to_have_count(1)
        expect(score.locator('.fx-one').filter(has=page.get_by_role('button', name=name, exact=True))).to_contain_text(
            'no score')
        expect(score.locator('.fx-trend')).to_have_count(0)

        third = h.workspace('October week 3', '2026-10-18', '2026-10-25')
        h.publish(session(h, third, 18, [a, b]))
        page.reload()
        october(page)
        score = section(page, 'score')
        expect(score.locator('.fx-trend .fx-point')).to_have_count(2)
        expect(score.locator('.fx-trend .fx-line')).to_have_attribute('d', re.compile(r'^M[^L]+M[^L]+$'))
        expect(score.locator('.fx-one')).to_have_count(0)
        score.get_by_text('Scores as a table', exact=True).click()
        row = score.get_by_role('table').get_by_role('row').filter(has_text=name)
        expect(row).to_contain_text('No whole-rota score')
        expect(row.get_by_role('button', name=name, exact=True)).to_be_visible()
    finally:
        context.close()


def test_look_closer_is_folded_with_its_answers_and_holds_one_standard(browser, live_server, h):
    """Every part below the answer is one row until it is opened, and stays as its reader left it. Duties per person compares
    with the goal above it, not with a second standard; the general guide is a choice."""
    published_month(h)
    report = h.get('coordinator', '/api/fairness/goals?starts_on=2026-10-01&ends_on=2026-11-01')
    out = lambda g: sum(p['status'] != 'within' for p in g['people'])
    lead = max(report['goals'], key=out)  # the page leads with the goal most people are outside of
    [duties] = [g for g in report['goals'] if g['metric'] == 'duties']
    assert lead['metric'] == 'workload' and out(lead)
    context, page = sign_in(browser, live_server, 'coordinator', route='insights/fairness', viewport={'width': 1440, 'height': 900})
    try:
        october(page)
        drawn = lambda: expect(page.locator('.fx-page')).to_have_attribute('data-ready', 'true', timeout=60_000)
        drawn()
        parts = page.locator('.fx-section:has(.fx-fold)')
        expect(parts).to_have_count(4)
        for part in parts.all():
            expect(part.locator('.fx-fold')).to_have_attribute('aria-expanded', 'false')
            assert part.bounding_box()['height'] < 64
        expect(page.locator('.fx-dist')).to_be_hidden()
        # One fact once: the goal above says how many are outside it, so the part that compares with it does not say it again.
        expect(page.locator('.fx-verdict strong')).to_have_text(re.compile(f"^{out(lead)} of {len(lead['people'])} "))
        answer = page.locator('[data-section=distribution] .fx-answer')
        expect(answer).to_have_count(0)
        expect(page.locator('.fx-section.folded .fx-answer')).to_have_text([re.compile(r'\S')] * 3)
        opener = page.locator('[data-section=distribution] .fx-fold')
        expect(opener).to_have_text('Workload per person')
        opener.click()

        def compared(goal):
            dist = section(page, 'distribution')
            expect(dist.get_by_label('Compare with', exact=True)).to_have_value(goal['goal_id'])
            expect(dist.locator('.fx-drow')).to_have_count(len(goal['people']))
            for person in goal['people']:
                row = dist.locator('.fx-drow').filter(has=page.locator('.fx-name', has_text=person['name']))
                expect(row.locator('.fx-val')).to_have_text(f"{person['actual']:g}")
                expect(row.locator('.fx-expv')).to_have_text(f"{round(person['expected'], 1):g}")

        compared(lead)
        # Another goal's name shows everyone against that goal; its part has the focus.
        section(page, 'goals').locator('.fx-goal:not(.lead) h3').get_by_role('button').click()
        compared(duties)
        expect(opener).to_be_focused()
        # Compared with another goal than the one that leads, the part has its own answer again.
        expect(answer).to_contain_text(f"{out(duties)} of {len(duties['people'])} outside" if out(duties) else 'Everyone is within')
        # A chosen measure asks for the goal that counts it; without one the general guide stands.
        measure = page.get_by_label('Measure', exact=True)
        measure.select_option('hours')
        expect(section(page, 'distribution').get_by_label('Compare with', exact=True)).to_have_value('')
        measure.select_option('duties')
        compared(duties)
        expect(against_guide(page).locator('.view-legend')).to_contain_text('General guide (not a goal’s)')
        page.reload()  # what was opened stays open, the rest stays folded
        october(page)
        drawn()
        expect(opener).to_have_attribute('aria-expanded', 'true')
        expect(page.locator('.fx-fold[aria-expanded=false]')).to_have_count(3)
        opener.click()
        expect(page.locator('.fx-dist')).to_be_hidden()
        page.get_by_label('Find a person', exact=True).fill(duties['people'][0]['name'])  # opens the list they are in
        expect(page.locator('.fx-dist .fx-drow')).to_have_count(1)
        expect(page.locator('.fx-dist')).to_be_visible()
    finally:
        context.close()


def test_the_departments_goal_answers_first_with_its_limit(browser, live_server, h):
    """Is it fair, who carries too much, by how much and what to do: the goal's own answer leads the page. The limit
    drawn and named is what the goal allows, which is not the equal share."""
    a, b, c = published_month(h)
    report = h.get('coordinator', '/api/fairness/goals?starts_on=2026-10-01&ends_on=2026-11-01')
    rows = {g['metric']: g['people'] for g in report['goals']}['workload']
    over = sorted((p for p in rows if p['status'] == 'above'), key=lambda p: p['high'] - p['actual'])
    assert over and len({p['high'] for p in rows}) == 1
    limit = f"{rows[0]['high']:g} h"
    context, page = sign_in(browser, live_server, 'coordinator', route='insights/fairness', viewport={'width': 1440, 'height': 900})
    try:
        october(page)
        goals = section(page, 'goals')
        assert page.locator('.fx-section').evaluate_all('s => s.map(x => x.dataset.section)')[:3] == ['goals', 'score', 'distribution']
        lead = goals.locator('.fx-goal').first
        expect(lead).to_have_class(re.compile(r'\blead\b'))
        said = lead.locator('.fx-verdict')
        # What a goal counts for: on the lead goal behind its "?", on a smaller card in its name's tip.
        expect(said.get_by_role('button', name='About this goal')).to_have_attribute('data-tip', re.compile('advisory · '))
        expect(goals.locator('.fx-goal:not(.lead) h3').first).to_have_attribute('data-ctip', re.compile(' · Advisory'))
        # The strength opens by pointer and by keyboard, whether or not the name is cut.
        name = goals.locator('.fx-goal:not(.lead) h3').first.get_by_role('button')
        name.hover()
        expect(page.get_by_role('tooltip')).to_contain_text('Advisory')
        said.locator('strong').hover()  # beside it: at the page's edge the mouse would open the sidebar over the name
        expect(page.get_by_role('tooltip')).to_have_count(0)
        name.focus()
        page.keyboard.press('Shift+Tab')
        page.keyboard.press('Tab')
        expect(name).to_be_focused()
        expect(page.get_by_role('tooltip')).to_contain_text('Advisory')
        page.keyboard.press('Escape')
        expect(said.locator('strong')).to_have_text(re.compile(rf'^{len(over)} of {len(rows)} over the limit$|outside the goal'))
        # One dot per person, over what the goal allows; the share and the limit stand where they fall, not in a sentence.
        expect(lead.locator('.fx-dot[data-tip]')).to_have_count(len(rows))
        expect(lead.locator('.fx-limit-word')).to_have_text([f'Limit {limit}', f"Equal share {round(rows[0]['expected'], 1):g} h"])
        first = lead.locator('.fx-side.above .fx-load').first
        expect(first.locator('.fx-load-past')).to_have_text(f"{over[0]['actual'] - over[0]['high']:g}")
        expect(first).to_have_accessible_name(re.compile(rf"{over[0]['actual'] - over[0]['high']:g} h over the limit"))
        expect(lead.locator('.fx-side.above .fx-load-heads')).to_contain_text('Over by')  # said once, over its column
        expect(lead.locator('.fx-side.light .fx-load')).to_have_count(sum(p['status'] == 'within' for p in rows))
        # A bar is what the person has, on one scale in both lists, against one limit: the lightest load is the shortest bar.
        drawn = lead.locator('.fx-load').evaluate_all('''rows => rows.map(r => {const t = r.querySelector('.fx-track').getBoundingClientRect(), at = s => r.querySelector(s).getBoundingClientRect();
            return {name: r.querySelector('.truncate').textContent, bar: at('.fx-fill').width / t.width, limit: (at('.fx-exp').left - t.left) / t.width}})''')
        most = max(p['actual'] for p in rows + [{'actual': rows[0]['high']}])
        listed = sorted(rows, key=lambda p: -p['actual'])
        assert [round(d['bar'], 1) for d in sorted(drawn, key=lambda d: -d['bar'])] == [round(p['actual'] / most, 1) for p in listed]
        assert all(abs(d['limit'] - rows[0]['high'] / most) < .03 for d in drawn), drawn
        assert_legend_matches(page, root='[data-section=goals] .fx-weigh')
        # Fair share is set to share equally here, and the dots say so once; what that leaves out, and that everyone is here all week,
        # is behind the "?", which also asks before duties move. When someone is away, each row has its own number, never a reason.
        about = said.get_by_role('button', name='About this goal')
        expect(said.locator('.badge')).to_have_count(0)
        expect(about).to_have_attribute('data-tip', re.compile('no allowance for leave, days away or part-time work'))
        assert set(report['rota_days_available'].values()) == {7}
        expect(about).to_have_attribute('data-tip', re.compile('Everyone listed is available all 7 days'))
        expect(said).not_to_contain_text('allowance')
        expect(lead.locator('.fx-load-days')).to_have_count(0)
        expect(about).to_have_attribute('data-tip', re.compile('Before you move duties, check who can take more'))
        for width in (1440, 1100, 390):
            page.set_viewport_size({'width': width, 'height': 900})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), width
        page.set_viewport_size({'width': 1440, 'height': 900})
        first.click()
        expect(page.get_by_role('region', name=re.compile('^Workload · ')).locator('tbody tr').first).to_be_visible()
        page.keyboard.press('Escape')
        lead.get_by_role('button', name='Open this rota', exact=True).click()
        expect(page).to_have_url(re.compile(r'#(schedule|published)'))
    finally:
        context.close()


def test_days_available_are_a_column_when_someone_is_away(browser, published_server):
    """One person here five of the seven days and one the server does not say: each row its own number, the unknown one a dash."""
    context, page = sign_in(browser, published_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    want = {}

    def away(route):
        answer = route_fetch(route)
        body = answer.json()
        days = body.get('rota_days_available') or {}
        if len(days) > 1:
            want['part'], want['unknown'] = list(days)[:2]
            days[want['part']] = 5
            del days[want['unknown']]
        route.fulfill(response=answer, json=body)
    try:
        page.route('**/api/fairness/goals**', away)
        navigate(page, 'insights/fairness')
        october(page)
        lead = section(page, 'goals').locator('.fx-goal.lead')
        expect(lead.locator('.fx-load').first).to_be_visible()
        assert want
        days = lead.locator('.fx-load-days').all_inner_texts()
        assert len(days) == lead.locator('.fx-load').count() and {'5 of 7', '—'} <= set(days), days
        expect(lead.locator('.fx-load-heads').first).to_contain_text('Days available')
        expect(lead.get_by_role('button', name='About this goal')).not_to_have_attribute('data-tip', re.compile('Everyone listed is available'))
        for width in (1440, 1100, 390):
            page.set_viewport_size({'width': width, 'height': 900})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), width
            assert_legend_matches(page, root='[data-section=goals] .fx-weigh')
    finally:
        context.close()


def test_a_goal_scored_on_one_publication_draws_no_trend_chart(browser, published_server):
    """A chart starts at two points (DESIGN.md, #2378): a goal scored on one publication draws no lone dot."""
    context, page = sign_in(browser, published_server, 'coordinator')

    def one_point(route):
        answer = route_fetch(route)
        body = answer.json()
        for g in body.get('goals') or []:
            g['trend'] = [(g.get('trend') or [{'score': 80}])[0]]
        route.fulfill(response=answer, json=body)
    try:
        page.route('**/api/fairness/goals**', one_point)
        navigate(page, 'insights/fairness')
        october(page)
        goals = section(page, 'goals').locator('.fx-goal')
        expect(goals.first).to_be_visible()
        expect(goals.locator('svg.fx-spark')).to_have_count(0)
    finally:
        context.close()


def test_january_chart_label_singular_counts_and_full_goal_subtitle_at_1440(browser, live_server, h):
    """#2733: January bars never repeat the year ("Jan 2027", not "Jan 27 2027"), single counts use singular units
    ("1 duty", "1 overtime duty"), and Balance goals subtitles read in full at 1440px."""
    a, b, c = h.seed['people']
    goal(h, metric='duties', period='month')
    w = h.workspace('January week 1', '2027-01-03', '2027-01-10')
    w = h.shift(w, '2027-01-04T08:00:00+03:00', '2027-01-04T12:00:00+03:00',
                people=[{'person_id': a, 'start': '2027-01-04T08:00:00+03:00', 'end': '2027-01-04T12:00:00+03:00', 'overtime': True},
                        {'person_id': b, 'start': '2027-01-04T08:00:00+03:00', 'end': '2027-01-04T12:00:00+03:00'}])['workspace']
    w = h.shift(w, '2027-01-05T08:00:00+03:00', '2027-01-05T12:00:00+03:00', people=[b, c])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'insights/fairness')
        page.get_by_label('Period', exact=True).select_option('custom')
        page.get_by_label('From', exact=True).fill('2027-01-01')
        page.get_by_label('Until (included)', exact=True).fill('2027-01-31')
        page.get_by_label('Until (included)', exact=True).blur()
        expect(page.get_by_label('From', exact=True)).to_have_value('Fri 1 Jan 2027')
        # Singular count on person row ("1 duty", never "1 duties") and plural for 2 ("2 duties").
        dist = against_guide(page)
        expect(dist.get_by_role('button', name=re.compile(r'^Staff 01\(test\), .*: 1 duty\b'))).to_be_visible()
        expect(dist.get_by_role('button', name=re.compile(r'^Staff 02\(test\), .*: 2 duties\b'))).to_be_visible()
        # January monthly bar: "Jan 2027: 1 overtime duty" (no duplicated year "Jan 27 2027", singular unit).
        trends = section(page, 'trends')
        jan_bar = trends.get_by_role('button', name=re.compile(r'^1, Jan 2027: 1 overtime duty\. Show who$'))
        expect(jan_bar).to_be_visible()
        assert 'Jan 27 2027' not in (jan_bar.get_attribute('aria-label') or '')
        # Balance goals subtitle is never cut with an ellipsis at 1440px.
        goals = section(page, 'goals')
        subtitles = goals.locator('.fx-lead-name, .fx-goal-name small')
        expect(subtitles.first).to_be_visible()
        expect(goals.get_by_role('button', name='About this goal')).to_have_attribute('data-tip', re.compile('advisory · medium'))
        cut = subtitles.evaluate_all('''nodes => nodes.filter(n =>
            getComputedStyle(n).textOverflow === 'ellipsis' || n.scrollWidth > n.clientWidth + 1).map(n => n.textContent)''')
        assert cut == [], cut
    finally:
        context.close()


@pytest.mark.parametrize('width', [1440, 390])
def test_reversed_custom_dates_show_visible_error_and_single_state(browser, published_server, width):
    """#2733: entering an end date before the start date shows a visible inline error in the toolbar and one clear
    invalid-range state instead of six blank heading-only cards; fixing the date restores the report."""
    context, page = sign_in(browser, published_server, 'coordinator', viewport={'width': width, 'height': 900})
    try:
        navigate(page, 'insights/fairness')
        october(page)
        expect(section(page, 'distribution').locator('.fx-drow')).to_have_count(3)
        until = page.get_by_label('Until (included)', exact=True)
        until.fill('2026-09-01')
        until.blur()
        expect(until).to_have_attribute('aria-invalid', 'true')
        err = page.locator('.fx-toolbar .field-error')
        expect(err).to_be_visible()
        expect(err).to_have_text('Choose Thu 1 Oct 2026 or later.')
        box = err.bounding_box()
        assert box is not None and box['width'] > 40 and box['height'] > 10 and box['x'] >= 0 and box['x'] + box['width'] <= width + 1, box
        expect(page.locator('.fx-section')).to_have_count(0)
        expect(page.get_by_role('heading', name='End date is before start date', exact=True)).to_be_visible()
        expect(page.locator('.fx-page')).to_contain_text('Choose Thu 1 Oct 2026 or later to load the report.')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        # Restoring the original valid end date clears the inline error and reloads the dashboard.
        until.fill('2026-10-31')
        until.blur()
        expect(err).to_be_hidden()
        expect(until).not_to_have_attribute('aria-invalid', 'true')
        expect(section(page, 'distribution').locator('.fx-drow')).to_have_count(3)
    finally:
        context.close()


def test_empty_period_vs_filtered_empty_copy(browser, published_server):
    """#2733: an empty period with no active filters shows plain empty-period copy (never "0 people furthest..." or
    "matches these filters"), reserving filtered-empty copy for when filters are active."""
    context, page = sign_in(browser, published_server, 'coordinator', viewport={'width': 1440, 'height': 900}, route='insights/fairness')
    try:
        page.get_by_label('Period', exact=True).select_option('custom')
        page.get_by_label('From', exact=True).fill('2026-12-01')
        page.get_by_label('Until (included)', exact=True).fill('2026-12-31')
        page.get_by_label('Until (included)', exact=True).blur()
        dist = section(page, 'distribution')
        people = section(page, 'people')
        expect(dist).to_contain_text('No published duties in this period.')
        expect(dist).not_to_contain_text('matches these filters')
        expect(people).to_contain_text('No published duties in this period.')
        expect(people).not_to_contain_text('matches these filters')
        expect(people).not_to_contain_text('0 people furthest from their expected share')
        # Now apply a filter in that period: filtered-empty copy appears.
        page.get_by_role('button', name='Filter', exact=True).click()
        pop = page.get_by_role('dialog', name='Filter')
        pop.locator('.field', has_text='or locations').locator('.pick-button').click()
        pop.locator('.picker').get_by_role('option', name='North consulting room', exact=True).check()
        page.keyboard.press('Escape')
        page.keyboard.press('Escape')
        filtered_empty = page.locator('.fx-filtered-empty')
        expect(filtered_empty).to_have_count(1)
        expect(filtered_empty).to_contain_text('No one in the department matches these filters in this period.')
        expect(section(page, 'distribution')).not_to_contain_text('matches these filters')
        expect(section(page, 'people')).not_to_contain_text('matches these filters')
        expect(section(page, 'distribution').locator('.fx-head .field')).to_be_hidden()
    finally:
        context.close()


def test_phone_fairness_names_wrap_without_truncation_and_staff_table_link_is_scoped(browser, live_server, h):
    """#2733: at 390px person names in distribution rows do not truncate mid-name and never overflow; on staff view
    the monthly table disclosure reads "Your duties by month as a table"."""
    published_month(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][0]).display_name = 'Avery Stone Clinical Registrar'
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844}, route='insights/fairness')
    try:
        october(page)
        dist = section(page, 'distribution')
        name = dist.locator('.fx-drow .fx-name').first
        expect(name).to_be_visible()
        expect(name).to_have_text('Avery Stone Clinical Registrar')
        metrics = name.evaluate('''n => ({
            textOverflow: getComputedStyle(n).textOverflow,
            scrollWidth: n.scrollWidth,
            clientWidth: n.clientWidth,
            rowWidth: n.closest('.fx-drow').getBoundingClientRect().width,
        })''')
        assert metrics['textOverflow'] != 'ellipsis', metrics
        assert metrics['scrollWidth'] <= metrics['clientWidth'] + 1, metrics
        assert metrics['clientWidth'] >= metrics['rowWidth'] * 0.75, metrics
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        people = section(page, 'people')
        expect(people.locator('details.fx-table > summary')).to_have_text('Your duties by month as a table')
    finally:
        context.close()
