"""The legend guard on the rule views (DESIGN.md › every mark has a legend entry; UIUX finding L9): the Rules list, a
rule's page (and its waiting proposal), the checks page and the Planner's rules panel each draw their marks through
the shared key (dom.ts `legend`), placed after the view it explains, never in the status footer. Runs in CI only
(owner order: no tests on the Mac)."""
import json
import re

import pytest
from playwright.sync_api import expect

from .legend_guard import assert_legend_matches, legend_entries
from .test_browser import ACTION_MS, browser, holding, live_server, navigate, planner_tool, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_resolve_issues import conflicted, issues_page
from .test_browser_rule_catalogue import catalogue_rule, flag, line
from .test_browser_rules_in_planner import open_planner, rota, synthetic_rules
from .test_rule_catalogue_conflicts import tag_people

pytestmark = pytest.mark.browser
# Every mark a rule's lines draw: the numbers notation, both strengths, an inherited number (↰) and each pill hue.
# A rank pill is tinted by its rank and names itself (owner decision C21, 38c982190), so these lines draw no 'group' mark.
LINE_MARKS = ['mandatory', 'advisory', 'inherited', 'person', 'place']


def mandatory(n):
    return {'value': n, 'level': 'mandatory'}


def lines_of_every_kind(h):
    """Duties per month: everyone 1 – 20, Staff 01 ≤ 10 (inheriting the minimum and the rank's target, ↰), the demo rank → 8 advisory, one
    clinic ≤ 15 and #exceptional_trainee ≤ 6 (a tag chip names itself)."""
    a = h.seed['people'][0]
    tag = tag_people(h, 'exceptional_trainee', [a])
    who = lambda field, v: {'conditions': [{'field': field, 'values': [v]}]}  # noqa: E731
    lines = [line({'min': mandatory(1), 'max': mandatory(20)}, note='Everyone line'),
             line({'max': mandatory(10)}, who=who('person_ids', a), note='Staff 01 line'),
             line({'target': {'value': 8, 'level': 'medium'}}, who=who('category_ids', h.seed['category']), note='Rank line'),
             line({'max': mandatory(15)}, where=who('service_ids', h.seed['services'][0]), note='Clinic line'),
             line({'max': mandatory(6)}, who=who('person_ids', tag), note='Tag line')]
    return catalogue_rule(h, 'duties_per_month', lines), lines


def no_footer_key(page):
    """The status footer holds status only: no legend entries, and none of the key's words."""
    footer = page.locator('.app-footer')
    expect(footer.locator('.footer-legend')).to_have_count(0)
    expect(footer).not_to_contain_text('must hold')
    expect(footer).not_to_contain_text('on leave or away')


def test_the_rules_list_keys_every_mark_its_lines_draw(browser, live_server, h):
    flag(h)
    lines_of_every_kind(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        main = page.locator('#main')
        toggle = main.get_by_role('button', name='Duties per month lines')
        toggle.click()
        expect(main.locator('li.rt-ln')).to_have_count(5)
        # Staff 01 is of the demo rank: the minimum (Everyone) and the target (the rank line) come from broader lines.
        expect(main.locator('li.rt-ln').filter(has_text='Staff 01(test)').locator('.rc-inh')).to_have_count(2)
        key = main.locator('.rt > .view-legend')
        expect(key).to_be_visible()  # after the table it explains
        assert_legend_matches(page, root='#main', expect_marks=['numbers', *LINE_MARKS])
        assert key.evaluate("k => k.dataset.lgWidth === String(k.clientWidth)"), 'A fitted key names the width it fitted to'
        # The key narrows inside the guard's own read, so the read starts before the key can refit: it must wait for the
        # refit (the old guard measured the unfitted key, overflowing with no "+N") and then check the "+N" list.
        page.evaluate("""() => {
            const select = Document.prototype.querySelector;
            document.querySelector = function (selector) {
                if (selector === '#main') {
                    delete document.querySelector;
                    select.call(this, '.rt > .view-legend').style.setProperty('width', '240px');
                }
                return select.call(this, selector);
            };
        }""")
        assert_legend_matches(page, root='#main', expect_marks=['numbers', *LINE_MARKS])
        expect(key.locator(':scope > .lg-more')).to_have_count(1)
        key.evaluate("k => k.style.removeProperty('width')")
        no_footer_key(page)
        # Closed again, its lines' marks go and so do their entries.
        toggle.click()
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        expect(main.locator('li.rt-ln')).to_have_count(0)
        assert_legend_matches(page, root='#main')
    finally:
        context.close()


def test_a_rule_page_and_its_waiting_proposal_key_their_marks(browser, live_server, h):
    flag(h)
    rule, lines = lines_of_every_kind(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules/duties_per_month')
        main = page.locator('#main')
        expect(main.locator('tr[data-row]')).to_have_count(5)
        expect(main.locator('.rc-crumb .rc-info')).to_have_attribute('data-tip', re.compile('the most specific who wins'))
        # One number per column (Min, Max, Target): the min – max → target notation is not drawn, so not keyed.
        names = assert_legend_matches(page, root='#main', expect_marks=LINE_MARKS)
        assert 'numbers' not in names, sorted(names)
        no_footer_key(page)
    finally:
        context.close()
    # A change waiting for approval: its line changes read min – max → target.
    b = h.seed['people'][1]
    more = lines + [line({'min': mandatory(2), 'max': mandatory(4)}, who={'conditions': [{'field': 'person_ids', 'values': [b]}]}, note='Staff 02 line')]
    check = h.client('coordinator').post('/api/rules/catalogue/duties_per_month/check', json={'lines': more}).json()
    h.command('coordinator', 'rule.propose', {'catalogue_id': 'duties_per_month', 'expected_policy_id': rule['id'], 'expected_revision': rule['revision'],
                                              'lines': more, 'acknowledged_overlaps': [o['line_id'] for o in check['overlaps']], 'reason': 'Staff 02 range'})
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'rules/duties_per_month')
        main = page.locator('#main')
        expect(main.locator('.rc-waiting .rc-prop-table')).to_contain_text('Staff 02')
        assert_legend_matches(page, root='#main', expect_marks=['numbers', 'mandatory', 'person'])
    finally:
        context.close()


def test_the_checks_page_keys_its_leave_pill(browser, live_server, h):
    w, _ = conflicted(h)  # Staff 01 on leave (type "Annual") over two of his duties
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f'schedule/issues?draft={w["id"]}&view=checks')
        main = issues_page(page)
        expect(main.locator('tbody tr[data-row]').filter(has_text='Annual').first).to_be_visible()
        expect(main.locator('.issues-list > .view-legend')).to_contain_text('on leave or away')
        assert_legend_matches(page, root='#main', expect_marks=['leave'])
        no_footer_key(page)
    finally:
        context.close()


def test_the_planner_rules_panel_keys_each_rule_state(browser, live_server, h):
    w, _ = rota(h)
    shift_ids = [s['id'] for s in h.detail(w)['shifts']]
    states = ['breach', 'warning', 'met']
    rules = synthetic_rules(6, h.seed['people'], shift_ids, lambda i: states[i % 3])
    for r in rules:
        r['status']['warnings'] = int(r['status']['state'] == 'warning')
    payload = json.dumps({'days': [f'2026-10-{d:02}' for d in range(4, 11)], 'shifts': shift_ids, 'checked': True, 'fresh': True, 'rules': rules, 'markers': []})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.route(re.compile(r'.*/rule-map$'), lambda route: route.fulfill(status=200, content_type='application/json', body=payload))
        page.reload()
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible()
        open_planner(page, w)
        page.locator('.wk-day[data-rk]').first.hover()  # the rule map loads on first use
        page.wait_for_function("() => document.querySelector('.planner-main')?.dataset.rkRules === '6'")
        panel = page.get_by_role('dialog', name='Rules in this rota')
        key = panel.locator('.view-legend')
        explanations = '**/api/workspaces/*/rules-explained'
        with holding(page) as held:
            held.hold(explanations)
            planner_tool(page, 'Rules in this rota')
            wait_until(page, lambda: held[explanations], 'Rules panel did not request its explanations')
            expect(panel).to_have_attribute('aria-busy', 'true')
            expect(panel.locator('.rk-row')).to_have_count(4)  # the met rest folds under "N more are met"
            panel.locator('.rk-fold').click()
            expect(panel.locator('.rk-row')).to_have_count(6)
            expect(key).to_contain_text('Must fix')
            fallback = key.get_attribute('data-lg-key')
            assert fallback
            held.release(explanations)
        assert_legend_matches(page, root='.rk-panel', expect_marks=['issue:error', 'issue:warning', 'state:met'])
        assert panel.get_attribute('aria-busy') is None
        assert key.get_attribute('data-lg-key') == fallback
        expect(key).to_contain_text('Must fix')
        # Folded again, only the rules with issues are drawn: the key follows.
        panel.locator('.rk-fold').click()
        expect(panel.locator('.rk-row')).to_have_count(4)
        names = assert_legend_matches(page, root='.rk-panel', expect_marks=['issue:error', 'issue:warning'])
        assert 'state:met' not in names, sorted(names)
    finally:
        context.close()


def test_the_planner_rules_panel_keeps_its_key_when_the_rule_sentences_arrive(browser, live_server, h):
    """The rules' sentences landing after the panel is drawn fill its rows in place: the key stays the element a reader
    holds (a screen reader, the legend guard), and the opened fold and the focus on it stay."""
    w, _ = rota(h)
    shift_ids = [s['id'] for s in h.detail(w)['shifts']]
    states = ['breach', 'warning', 'met']
    rules = synthetic_rules(6, h.seed['people'], shift_ids, lambda i: states[i % 3])
    for r in rules:
        r['status']['warnings'] = int(r['status']['state'] == 'warning')
    payload = json.dumps({'days': [f'2026-10-{d:02}' for d in range(4, 11)], 'shifts': shift_ids, 'checked': True, 'fresh': True, 'rules': rules, 'markers': []})
    explained = {'workspace_id': w['id'], 'conflicts': [],
                 'rules': [{'rule_id': rules[0]['id'], 'title': rules[0]['name'], 'question_group': 'D Workload per person', 'level': 'mandatory',
                            'safety': False, 'sentences': [], 'unexplained': False, 'summary_sentence': 'Worded by the explainer.',
                            'summary_short': 'Worded.', 'line_ids': []}]}
    held = []
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.route(re.compile(r'.*/rule-map$'), lambda route: route.fulfill(status=200, content_type='application/json', body=payload))
        page.route(re.compile(r'.*/api/workspaces/[^/]+/rules-explained$'), lambda route: held.append(route))
        page.reload()
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible()
        open_planner(page, w)
        page.locator('.wk-day[data-rk]').first.hover()  # the rule map loads on first use
        page.wait_for_function("() => document.querySelector('.planner-main')?.dataset.rkRules === '6'")
        planner_tool(page, 'Rules in this rota')
        panel = page.get_by_role('dialog', name='Rules in this rota')
        expect(panel.locator('.rk-row')).to_have_count(4)
        wait_held(page, held)  # the panel asks for its rules' sentences once it shows them
        panel.locator('.rk-fold').click()
        expect(panel.locator('.rk-row')).to_have_count(6)
        expect(panel.locator('.view-legend')).to_contain_text('Must fix')
        key = panel.locator('.view-legend').element_handle()
        held[0].fulfill(status=200, content_type='application/json', body=json.dumps(explained))
        expect(panel.locator(f'[data-rk-row="{rules[0]["id"]}"]')).to_contain_text('Worded by the explainer.')
        assert key.evaluate('k => k.isConnected'), 'The sentences redrew the whole panel: the key a reader held was replaced'
        expect(panel.locator('.rk-row')).to_have_count(6)
        expect(panel.locator('.rk-fold')).to_be_focused()
        assert_legend_matches(page, root='.rk-panel', expect_marks=['issue:error', 'issue:warning', 'state:met'])
    finally:
        context.close()


def test_legend_guard_reads_the_committed_view_after_replacement(browser):
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_content("""
            <style>.view-legend { display: flex; list-style: none; margin: 0; padding: 0 }</style>
            <main id="main" data-loaded-view="example" aria-busy="true">
              <span data-lg="k1:provisional">Provisional mark</span>
              <ul class="view-legend" data-lg-key="k1"><li data-lg-entry="k1:provisional">Provisional mark</li></ul>
            </main>
            <template>
              <span data-lg="k2:committed">Committed mark</span>
              <ul class="view-legend" data-lg-key="k2"><li data-lg-entry="k2:committed">Committed mark</li></ul>
            </template>
        """)
        page.evaluate("""() => {
            const select = document.querySelector.bind(document);
            const view = select('#main'), next = select('template');
            document.querySelector = selector => {
                const found = select(selector);
                if (found === view && view.getAttribute('aria-busy') === 'true') {
                    // Commit after the initial lookup and before any subsequent browser call can inspect the key.
                    queueMicrotask(() => {
                        view.replaceChildren(next.content);
                        view.removeAttribute('aria-busy');
                        for (const key of view.querySelectorAll('.view-legend')) key.dataset.lgWidth = key.clientWidth;
                    });
                }
                return found;
            };
        }""")
        assert assert_legend_matches(page, expect_marks=['committed']) == {'committed'}
    finally:
        context.close()


KEYED = """<style>.view-legend {{ display: flex; list-style: none; margin: 0; padding: 0; width: 300px }}</style>
    <main id="main"{loaded}><section class="panel"{busy}><span data-lg="k1:a">A</span>
      <ul class="view-legend" aria-label="Key" data-lg-key="k1"{width}><li data-lg-entry="k1:a">A</li></ul>
    </section></main>"""


@pytest.mark.parametrize(('loaded', 'busy', 'width', 'why'), [
    (True, ' aria-busy="true"', '300', 'busy: <section class="panel" aria-busy="true">'),
    (True, '', '280', 'key k1 (Key) not fitted: fitted to 280 px, 300 px wide now'),
    (True, '', None, 'key k1 (Key) not fitted: no recorded width, 300 px wide now'),
    (True, '', 'NaN', 'key k1 (Key) not fitted: no recorded width, 300 px wide now'),
    (True, '', '', 'key k1 (Key) not fitted: no recorded width, 300 px wide now'),
    (False, '', '300', '#main has no data-loaded-view: its render or redraw is under way'),
])
def test_legend_guard_says_why_its_wait_timed_out(browser, loaded, busy, width, why):
    """issue 2485: a wait that never ends names what it waits for (the element still busy, the key whose fitted width is
    not its width now or that has none, the render under way), so a product fault never reads as a flaky test."""
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_content(KEYED.format(loaded=' data-loaded-view="example"' if loaded else '', busy=busy,
                                      width='' if width is None else f' data-lg-width="{width}"'))
        page.set_default_timeout(300)
        with pytest.raises(AssertionError, match=re.escape(why)):
            assert_legend_matches(page, expect_marks=['a'])
        with pytest.raises(AssertionError, match=re.escape(why)):
            with legend_entries(page, '.view-legend'):
                pass
    finally:
        context.close()


@pytest.mark.parametrize('width', ['299', '300', '301'])
def test_legend_guard_takes_a_key_fitted_within_a_pixel(browser, width):
    """issue 2485: a key at a fractional position may record a width 1 px off its clientWidth; that key is fitted."""
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_content(KEYED.format(loaded=' data-loaded-view="example"', busy='', width=f' data-lg-width="{width}"'))
        page.set_default_timeout(ACTION_MS)
        assert assert_legend_matches(page, expect_marks=['a']) == {'a'}
        with legend_entries(page, '.view-legend') as entries:
            expect(entries).to_have_text(['A'])
    finally:
        context.close()
