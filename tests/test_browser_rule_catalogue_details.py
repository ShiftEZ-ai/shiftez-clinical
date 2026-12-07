"""Rules catalogue details from the frontend audit (U-14, U-20, U-21, U-24, U-26, U-28): what the page head and a
proposal note say, what select-all picks, unit words, Undo's message after an activation and target sizes."""
import re  # noqa: F401

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag, weekly, line

pytestmark = pytest.mark.browser


def entry(h, key):
    return next(e for e in h.get('approver', '/api/rules/catalogue')['entries'] if e['id'] == key)


def propose_off(h):
    """A waiting change of Duties per week that only turns it off (its lines unchanged)."""
    e = entry(h, 'duties_per_week')
    rule, lines = e['rule'], e['rule']['definition']['rule']['lines']
    check = h.client('coordinator').post('/api/rules/catalogue/duties_per_week/check', json={'on': False, 'lines': lines}).json()
    return h.command('coordinator', 'rule.propose', {'catalogue_id': 'duties_per_week', 'on': False, 'lines': lines,
        'expected_policy_id': rule['id'], 'expected_revision': rule['revision'], 'acknowledged_overlaps': [o['line_id'] for o in check['overlaps']],
        'reason': 'Pause the weekly cap'})['record']


def test_historical_advisory_safety_line_displays_as_mandatory(browser, live_server, h):
    from .test_conversion_safety_kinds import store_level
    from .test_rule_catalogue_api import approve, propose

    flag(h)
    applied = approve(h, propose(h, 'rest_between_duties', [
        line(numbers={'min': {'value': 20, 'level': 'mandatory'}}),
    ])['record'])
    store_level(h, applied, 0, 'min')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules/rest_between_duties')
        badge = page.locator('#main .rc-level[data-tip="Safety rules are always mandatory"]')
        expect(badge).to_contain_text('Mandatory')
    finally:
        context.close()


def test_inherited_safety_number_displays_as_mandatory(browser, live_server, h):
    from .test_conversion_safety_kinds import store_level
    from .test_rule_catalogue_api import approve, propose

    flag(h)
    applied = approve(h, propose(h, 'people_per_session', [
        line(numbers={'min': {'value': 2, 'level': 'mandatory'}}),
        line(numbers={'target': {'value': 3, 'level': 'high'}},
             who={'conditions': [{'field': 'person_ids', 'values': [h.seed['people'][0]]}]}),
    ])['record'])
    store_level(h, applied, 0, 'min')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules/people_per_session')
        inherited = page.locator('#main .rule-num').filter(has=page.locator('.rc-inh', has_text='2↰'))
        expect(inherited.locator('.rc-level[data-level="mandatory"]')).to_contain_text('Mandatory')
    finally:
        context.close()


def test_the_rule_page_head_says_its_facts_once_and_a_proposal_only_what_it_changes(browser, live_server, h):
    """U-21: under the name, the family and reach (the description is the name's ⓘ; the line count is the footer's).
    U-20: a proposal that only turns the rule off says just that, with no empty table of line changes."""
    flag(h)
    weekly(h)
    propose_off(h)
    description = entry(h, 'duties_per_week')['description']
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'rules/duties_per_week')
        main = page.locator('#main')
        summary = main.locator('.rc-summary')
        expect(summary).to_be_visible()
        expect(summary).not_to_contain_text(description.rstrip('.'))
        expect(summary).not_to_contain_text('2 lines')
        expect(main.locator('.rc-crumb .rc-info')).to_have_attribute('data-tip', re.compile('^' + re.escape(description)))
        expect(page.locator('.app-footer')).to_contain_text('2 lines')
        waiting = main.locator('.rc-waiting')
        expect(waiting.locator('.rc-prop-summary')).to_have_text('Turns the rule off')
        expect(waiting.locator('.rc-prop-table')).to_have_count(0)
    finally:
        context.close()


def test_select_all_picks_lines_so_rule_on_never_switches_on_an_empty_rule(browser, live_server, h):
    """U-24: the catalogue lists empty rule types too; select-all picks the lines shown, never those empty rules."""
    flag(h)
    weekly(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        main = page.locator('#main')
        expect(main.locator('li.rt-item').filter(has_text='no lines').first).to_be_visible()
        with_lines = [e for e in h.get('coordinator', '/api/rules/catalogue')['entries'] if e['rule'] and e['rule']['definition']['rule']['lines']]
        main.get_by_role('checkbox', name='Select all lines shown').check()
        bar = page.locator('.selection-bar:not([hidden])')
        lines = sum(len(e['rule']['definition']['rule']['lines']) for e in with_lines)
        expect(bar).to_contain_text(f"{len(with_lines)} rule{'s' if len(with_lines) > 1 else ''} · {lines} lines")  # never the empty ones
        expect(main.locator('.rt-qhead .rt-picked')).to_have_count(0)  # the family's tri-state box says it
    finally:
        context.close()


def test_undoing_a_new_version_says_the_previous_version_applies_again(browser, live_server, h):
    """U-14: undoing the activation of a rule's new version brings back the version before (not "the rule is retired")."""
    flag(h)
    weekly(h)
    propose_off(h)
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'rules/duties_per_week')
        page.locator('.rc-waiting').get_by_role('button', name='Review and approve').click()
        # B5 (f1d80dcc4): an independent approver decides in the docked panel, named after the change; no reason (maintenance).
        panel = page.get_by_role('region', name='Change to Duties per week · turns the rule off', exact=True)
        panel.get_by_role('button', name='Approve and activate', exact=True).click()
        expect(panel).to_have_count(0)
        # The approval says the rule is off and offers Undo.
        page.locator('#toast-tray .toast', has_text='Duties per week: the rule is off.').get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('#toast-tray .toast', has_text='Activation undone: the previous version applies again.')).to_be_visible()
    finally:
        context.close()
    assert entry(h, 'duties_per_week')['rule']['definition']['rule'].get('on') is not False


def test_review_warns_before_approving_reduced_safety_protection(browser, live_server, h):
    from .test_rule_catalogue_api import approve, line as rule_line, propose

    flag(h)
    key = 'rest_between_duties'
    old = rule_line(numbers={'min': {'value': 11, 'level': 'mandatory'}})
    current = approve(h, propose(h, key, [old])['record'])
    propose(h, key, [{**old, 'numbers': {'min': {'value': 9, 'level': 'mandatory'}}}],
            policy_id=current['id'], revision=current['revision'])
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, f'rules/{key}')
        page.locator('.rc-waiting').get_by_role('button', name='Review and approve').click()
        panel = page.get_by_role('region', name=re.compile(r'Change (to|a line)'))
        warning = 'This proposal reduces mandatory safety protection and needs independent approval.'
        expect(panel.get_by_text(warning, exact=True)).to_be_visible()
        activate = panel.get_by_role('button', name='Approve and activate', exact=True)
        expect(activate).to_have_accessible_description(warning)
        expect(activate).to_be_enabled()
        activate.click()
        expect(panel).to_have_count(0)
    finally:
        context.close()
    assert entry(h, key)['rule']['definition']['rule']['lines'][0]['numbers']['min']['value'] == 9


def test_rule_numbers_say_one_weekend_and_two_weekends(browser, live_server, h):
    """U-26: a unit word agrees with its number (rule_view.ts limitPill, the legacy list's numbers)."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        said = page.evaluate("""async () => {const {limitPill}=await window.importBundle('rule_view.js');
            return [limitPill([{min:null,max:1,target:null,unit:'weekends'}]),limitPill([{min:null,max:2,target:null,unit:'weekends'}]),
                    limitPill([{min:null,max:1,target:null,unit:'weekends'},{min:null,max:2,target:null,unit:'weekends'}]),
                    limitPill([{min:null,max:1,target:null,unit:'duties'}]),limitPill([{min:null,max:1,target:null,unit:'session units'}])];}""")
        # The singular of "duties" is "duty", not "dutie".
        assert said == ['≤ 1 weekend', '≤ 2 weekends', '≤ 1–2 weekends', '≤ 1 duty', '≤ 1 session unit'], said
    finally:
        context.close()


def test_rules_controls_are_at_least_24_px(browser, live_server, h):
    """U-28 (WCAG 2.2 SC 2.5.8): the open toggles and the rule's ⓘ are 24 × 24 targets, not only by spacing."""
    flag(h)
    weekly(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        toggles = page.locator('#main .rt-toggle')
        expect(toggles.first).to_be_visible()
        sizes = toggles.evaluate_all('ts => ts.map(t => t.getBoundingClientRect()).map(r => Math.min(r.width, r.height))')
        assert min(sizes) >= 24, sizes
        navigate(page, 'rules/duties_per_week')
        info = page.locator('#main .rc-crumb .rc-info')
        expect(info).to_be_visible()
        box = info.bounding_box()
        assert min(box['width'], box['height']) >= 24, box
    finally:
        context.close()


def _assert_tooltip_fits(page, tip):
    assert tip.evaluate("""n => {const r = n.getBoundingClientRect();
        return r.left >= 7.5 && r.right <= innerWidth - 7.5 && r.top >= 7.5 && r.bottom <= innerHeight - 7.5
          && n.scrollWidth <= n.clientWidth + 1;}""")
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')


@pytest.mark.parametrize('scheme', ['light', 'dark'], ids=['light', 'dark'])
def test_phone_tap_opens_rule_about_and_line_help(browser, live_server, h, scheme):
    """Tapping rule About / help controls on a 390x844 touch viewport opens the shared tooltip in view with >= 44 px
    targets, zero horizontal overflow, and clean dismissal."""
    from .test_browser_rule_catalogue_v2 import line as v2_line, v2_rule

    flag(h, legacy=False)
    quota_line = v2_line(
        {'max': {'value': 5, 'level': 'medium'}},
        measure='duties',
        period={'kind': 'calendar_week'},
    )
    v2_rule(h, 'workload_limit', [quota_line])
    workload = next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'workload_limit')
    advisory_sentence = (
        'Apply compares the worst deficit on each advisory quota line before and after the proposal. '
        'It holds changes when that deficit grows and exceeds the limit.'
    )
    context, page = sign_in(
        browser,
        live_server,
        'coordinator',
        viewport={'width': 390, 'height': 844},
        color_scheme=scheme,
        has_touch=True,
        is_mobile=True,
    )
    try:
        tip = page.get_by_role('tooltip')

        # 1. Rules list on phone: tapping a rule's help button shows its text without navigating away.
        navigate(page, 'rules')
        item = page.locator('#main li.rt-item[data-rule="workload_limit"]')
        expect(item).to_be_visible()
        item.get_by_role('button', name='Workload limit lines', exact=True).tap()
        expect(item.locator('.rt-lines')).to_be_visible()
        list_help = item.locator('.rt-help')
        expect(list_help).to_be_visible()
        list_box = list_help.bounding_box()
        assert min(list_box['width'], list_box['height']) >= 44, list_box
        list_help.tap()
        expect(tip).to_have_count(1)
        expect(tip).to_be_visible()
        expect(tip).to_contain_text('the most specific who wins')
        assert page.evaluate('location.hash').rstrip('/') == '#rules'
        _assert_tooltip_fits(page, tip)
        page.locator('.topbar h1').tap()
        expect(tip).to_have_count(0)

        # 2. Rule page on phone: tapping the info button beside the rule name opens the full About text
        # including the advisory quota sentence.
        navigate(page, 'rules/workload_limit')
        info = page.locator('#main .rc-crumb .rc-info')
        expect(info).to_be_visible()
        info_box = info.bounding_box()
        assert min(info_box['width'], info_box['height']) >= 44, info_box
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        info.tap()
        expect(tip).to_have_count(1)
        expect(tip).to_be_visible()
        expect(tip).to_contain_text(workload['description'])
        expect(tip).to_contain_text(advisory_sentence)
        _assert_tooltip_fits(page, tip)
        page.locator('.topbar h1').tap()
        expect(tip).to_have_count(0)

        # 3. Rule line sheet on phone: tapping the sibling info button beside the family pill opens the description,
        # and Escape closes the help tooltip first without closing the sheet.
        navigate(page, f"rules/workload_limit/{quota_line['id']}")
        panel = page.locator('.rc-line-panel')
        expect(panel).to_be_visible()
        panel_info = panel.locator('.rc-lp-kind .rc-info')
        expect(panel_info).to_be_visible()
        panel_box = panel_info.bounding_box()
        assert min(panel_box['width'], panel_box['height']) >= 44, panel_box
        panel_info.tap()
        expect(tip).to_have_count(1)
        expect(tip).to_be_visible()
        expect(tip).to_have_text(workload['description'])
        _assert_tooltip_fits(page, tip)
        page.keyboard.press('Escape')
        expect(tip).to_have_count(0)
        expect(panel).to_be_visible()
        panel_info.tap()
        expect(tip).to_have_count(1)
        panel.get_by_role('heading', level=2).tap()
        expect(tip).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('scheme', ['light', 'dark'], ids=['light', 'dark'])
def test_desktop_rule_about_hover_focus_and_keyboard(browser, live_server, h, scheme):
    """Desktop hover, keyboard focus, Enter/Space activation, and Escape keep a single tooltip with no duplicates."""
    from .test_browser_rule_catalogue_v2 import line as v2_line, v2_rule

    flag(h, legacy=False)
    quota_line = v2_line(
        {'max': {'value': 5, 'level': 'medium'}},
        measure='duties',
        period={'kind': 'calendar_week'},
    )
    v2_rule(h, 'workload_limit', [quota_line])
    workload = next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'workload_limit')
    advisory_sentence = 'Apply compares the worst deficit on each advisory quota line before and after the proposal.'
    context, page = sign_in(
        browser,
        live_server,
        'coordinator',
        viewport={'width': 1440, 'height': 900},
        color_scheme=scheme,
    )
    try:
        tip = page.get_by_role('tooltip')
        navigate(page, 'rules/workload_limit')
        info = page.locator('#main .rc-crumb .rc-info')
        expect(info).to_be_visible()

        # Mouse hover shows one tooltip and moving away hides it.
        info.hover()
        expect(tip).to_have_count(1)
        expect(tip).to_contain_text(advisory_sentence)
        _assert_tooltip_fits(page, tip)
        page.mouse.move(720, 450)
        expect(tip).to_have_count(0)

        # Keyboard focus, Escape, Enter, and Space keep a single tooltip cleanly.
        page.keyboard.press('Shift')
        info.focus()
        expect(tip).to_have_count(1)
        expect(tip).to_contain_text(advisory_sentence)
        page.keyboard.press('Escape')
        expect(tip).to_have_count(0)
        expect(info).to_be_focused()
        for key in ('Enter', 'Space'):
            info.press(key)
            expect(tip).to_have_count(1)
            expect(tip).to_contain_text(advisory_sentence)
            page.keyboard.press('Escape')
            expect(tip).to_have_count(0)

        # Line editor panel sibling info button opens on click and consumes Escape before closing the panel.
        navigate(page, f"rules/workload_limit/{quota_line['id']}")
        panel = page.locator('.rc-line-panel')
        expect(panel).to_be_visible()
        panel_info = panel.locator('.rc-lp-kind .rc-info')
        panel_info.click()
        expect(tip).to_have_count(1)
        expect(tip).to_have_text(workload['description'])
        page.keyboard.press('Escape')
        expect(tip).to_have_count(0)
        expect(panel).to_be_visible()
    finally:
        context.close()

