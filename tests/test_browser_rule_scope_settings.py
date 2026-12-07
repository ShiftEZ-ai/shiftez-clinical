"""Two line settings in the v2 rule editor: Team leads counted across concurrent duties together (count_scope: one
lead for the Physical and Virtual UCC duties) and Fair share groups pooled together (comparison). Each is set on a
line, proposed, approved, reloaded and edited; their labels and help come from the catalogue and contract."""
import json
import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_browser import add_filter, browser, live_server, navigate, open_rota, planner_tool  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import line, reason, themed, v2_rule
from .test_browser_rule_filter_builder import pick

pytestmark = pytest.mark.browser
VIEWS = [(1440, 'light'), (390, 'dark')]


def test_mandatory_duty_run_rest_settings_are_editable(browser, live_server, h):
    from .test_rule_catalogue_api import approve, line, propose

    flag(h, legacy=False)
    entry = 'rest_after_duty_run'
    row = line(numbers={'min': {'value': 12, 'level': 'mandatory'}},
               settings={entry: {'assignment_type_ids': [h.seed['type']], 'run_days': 2}})
    approve(h, propose(h, entry, [row], catalogue_version=2)['record'])
    context, page = themed(browser, live_server, 'coordinator', 390, 'dark')
    try:
        path = f"rules/{entry}/{row['id']}"
        navigate(page, path)
        panel = page.locator('.rc-line-panel')
        expect(panel.locator('.rc-level[data-level="mandatory"]')).to_be_visible()
        panel.get_by_role('button', name='Edit\u2026', exact=True).click()
        settings = page.locator('.rc-settings')
        run = settings.get_by_role('spinbutton', name='Minimum days in the run (needed)', exact=True)
        expect(run).to_have_value('2')
        run.fill('3')
        settings.get_by_role('button', name='Keep', exact=True).click()
        expect(settings).to_have_count(0)
        updated = panel.locator('.rc-lp-settings li').filter(has_text='Minimum days in the run')
        expect(updated.locator('b')).to_have_text('3')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        saved = propose_and_approve(page, h, entry, 'Change the minimum days in a run', version=2)
        assert saved['lines'][0]['settings'][entry] == {'assignment_type_ids': [h.seed['type']], 'run_days': 3}
        assert saved['lines'][0]['numbers']['min']['level'] == 'mandatory'
        page.reload()
        navigate(page, path)
        panel.get_by_role('button', name='Edit\u2026', exact=True).click()
        expect(run).to_have_value('3')
    finally:
        context.close()


def shot(page, name, width, theme):
    folder = os.getenv('RULES_FE3_SHOTS')
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=f"{folder}/{name}-{width}-{theme}.png", animations='disabled')


def new_line(page, name):
    page.locator('#main').get_by_role('button', name='New line: a person, rank, clinic or #tag').click()
    page.get_by_role('combobox', name='Search New line').fill(name)
    page.get_by_role('option', name=re.compile('^' + re.escape(name))).first.click()
    return page.locator('.rc-line-panel')


def own_choice(pop, label, choice):
    pop.get_by_role('radiogroup', name=label, exact=True).get_by_role('radio', name='Own value', exact=True).click()
    pop.get_by_role('combobox', name=label, exact=True).select_option(label=choice)


def propose_and_approve(page, h, entry, text, *, version=1):
    page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d+ change')).click()
    expect(page.get_by_role('dialog').get_by_label('I have read which lines give way and that is intended', exact=True)).to_have_count(0)
    reason(page, text, 'Propose')
    expect(page.locator('#main .rc-waiting')).to_contain_text('waiting for approval')
    catalogue = h.get('approver', f'/api/rules/catalogue?version={version}&include_hidden=true')
    proposed = next(e['proposed'] for e in catalogue['entries'] if e['id'] == entry)
    h.command('approver', 'policy.activate', {'reason': 'Independent review'}, proposed['id'], proposed['revision'])
    return proposed['definition']['rule']


@pytest.mark.parametrize('width,theme', VIEWS)
def test_preferred_supervisors_save_rank_filter(browser, live_server, h, width, theme):
    flag(h, legacy=False)
    rank_id = h.seed['category']
    rank = next(c['name'] for c in h.get('admin', '/api/catalogues')['categories'] if c['id'] == rank_id)
    preference = line({'priority': {'value': 10, 'level': 'medium'}})
    v2_rule(h, 'preferences', [preference])
    context, page = themed(browser, live_server, 'coordinator', width, theme)
    try:
        route = f"rules/preferences/{preference['id']}"
        navigate(page, route)
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        pop.get_by_role('radiogroup', name='Preferred supervisors', exact=True).get_by_role('radio', name='Own value').click()
        selector = pop.get_by_role('group', name='Preferred supervisors', exact=True)
        add_filter(selector)
        pick(page, selector.locator('.cond-line'), 'Rank', [rank])
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        rule = propose_and_approve(page, h, 'preferences', 'Prefer the selected supervisor rank', version=2)
        [saved] = rule['lines']
        [condition] = saved['settings']['allocation_preference']['supervisor_conditions']['conditions']
        assert condition['field'] == 'category_ids' and condition['values'] == [rank_id]
        page.reload()
        navigate(page, route)
        expect(panel.locator('.rc-lp-settings')).to_contain_text(rank)
    finally:
        context.close()


@pytest.mark.parametrize('width,theme', VIEWS)
def test_next_day_line_saves_and_reloads_the_protected_side(browser, live_server, h, width, theme):
    flag(h, legacy=False)
    duty = h.seed['type']
    transition = line({'apply': {'value': None, 'level': 'mandatory'}},
                      settings={'forbidden_transition': {'from_type_ids': [duty], 'to_type_ids': [duty]}})
    v2_rule(h, 'duty_spacing', [transition])
    context, page = themed(browser, live_server, 'coordinator', width, theme)
    try:
        route = f"rules/duty_spacing/{transition['id']}"
        navigate(page, route)
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        own_choice(pop, 'Protected side', 'Later')
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Later')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        rule = propose_and_approve(page, h, 'duty_spacing', 'Prefer the later duty', version=2)
        [saved] = rule['lines']
        assert saved['settings']['forbidden_transition']['protected_side'] == 'later'
        assert saved['numbers']['apply']['level'] == 'mandatory'
        page.reload()
        navigate(page, route)
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Later')
    finally:
        context.close()


@pytest.mark.parametrize('width,theme', VIEWS)
def test_one_team_lead_across_concurrent_duties_saves_reloads_and_edits(browser, live_server, h, width, theme):
    flag(h)
    clinic = next(s['name'] for s in h.get('admin', '/api/catalogues')['services'] if s['id'] == h.seed['services'][0])
    context, page = themed(browser, live_server, 'coordinator', width, theme)
    try:
        navigate(page, 'rules/team_leads')
        panel = new_line(page, clinic)
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        # Label and help are the catalogue's; the choice sits beside Continuity.
        expect(pop).to_contain_text('Count leaders per duty, or across these concurrent duties together.')
        labels = pop.locator('.rc-tree-label').all_text_contents()
        assert labels.index('Count leaders') == labels.index('Continuity') + 1, labels
        own_choice(pop, 'Count leaders', 'Across these concurrent duties together')
        shot(page, 'team-lead-scope-settings', width, theme)
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Across these concurrent duties together')
        for label in ('Minimum', 'Maximum'):
            panel.get_by_label(label, exact=True).fill('1')
        expect(panel.get_by_role('heading', level=2)).to_contain_text('1 – 1 team lead across these duties together')
        expect(panel.get_by_role('status')).to_contain_text('1 team lead across these duties together from everyone')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        rule = propose_and_approve(page, h, 'team_leads', 'One lead covers both UCC duties')
        line = next(l for l in rule['lines'] if l.get('settings', {}).get('team_lead_requirement'))
        assert line['settings']['team_lead_requirement']['count_scope'] == 'concurrent_duties'

        # Reload: the line reads in words and edits back to per duty.
        page.reload()
        navigate(page, f"rules/team_leads/{line['id']}")
        panel = page.locator('.rc-line-panel')
        expect(panel).to_contain_text('across these duties together')
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        expect(pop.get_by_role('combobox', name='Count leaders', exact=True)).to_have_value('concurrent_duties')
        pop.get_by_role('combobox', name='Count leaders', exact=True).select_option(label='Per duty')
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Per duty')
        expect(panel).not_to_contain_text('across these duties together')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        shot(page, 'team-lead-scope-edited', width, theme)
        panel.get_by_role('button', name='Close panel', exact=True).click()
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


def test_fair_share_line_saves_the_least_used_lead_aim(browser, live_server, h):
    flag(h, legacy=False)
    row = line({'apply': {'value': None, 'level': 'medium'}},
               settings={'balance_goal': {'metric': 'lead_turns', 'period': 'rota'}})
    v2_rule(h, 'fair_share', [row])
    context, page = themed(browser, live_server, 'coordinator', 390, 'dark')
    try:
        route = f"rules/fair_share/{row['id']}"
        navigate(page, route)
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        label = 'Prefer the lead with fewer turns'
        own_choice(pop, 'Aim', label)
        expect(pop.get_by_role('combobox', name='Aim', exact=True)).to_have_value('least_used_lead')
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        rule = propose_and_approve(page, h, 'fair_share', 'Prefer the less-used qualified lead', version=2)
        assert rule['lines'][0]['settings']['balance_goal']['aim'] == 'least_used_lead'
        page.reload()
        navigate(page, route)
        expect(panel.locator('.rc-lp-settings')).to_contain_text(label)
    finally:
        context.close()


@pytest.mark.parametrize('width,theme', VIEWS)
def test_fair_share_line_pools_its_groups(browser, live_server, h, width, theme):
    flag(h)
    rank = next(c['name'] for c in h.get('admin', '/api/catalogues')['categories'] if c['id'] == h.seed['category'])
    context, page = themed(browser, live_server, 'coordinator', width, theme)
    try:
        navigate(page, 'rules/fair_share')
        panel = new_line(page, rank)
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        own_choice(pop, 'What to count', 'Duties')  # the seeded rule counts nothing of its own: a line names its measure
        own_choice(pop, 'Groups', 'Pool these groups together')
        expect(pop.get_by_role('combobox', name='Groups', exact=True).locator('option[value="within_group"]')).to_have_text('Each group on its own')
        shot(page, 'fair-share-pooled-settings', width, theme)
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Pool these groups together')
        panel.get_by_role('checkbox', name='Applies', exact=True).check()
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        rule = propose_and_approve(page, h, 'fair_share', 'Compare these ranks together')
        line = next(l for l in rule['lines'] if l.get('settings', {}).get('balance_goal', {}).get('comparison'))
        assert line['settings']['balance_goal']['comparison'] == 'pooled'

        # The rule-wide switch is gone: groups are a setting like any other.
        page.reload()
        page.locator('.topbar').get_by_role('button', name='Settings', exact=True).click()
        rule_pop = page.locator('.rc-settings')
        expect(rule_pop.get_by_role('combobox', name='Groups', exact=True)).to_be_visible()
        expect(rule_pop.get_by_role('switch', name='Balance between people')).to_have_count(0)
        rule_pop.get_by_role('button', name='Cancel', exact=True).click()
        expect(rule_pop).to_have_count(0)
        navigate(page, f"rules/fair_share/{line['id']}")
        panel = page.locator('.rc-line-panel')
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Pool these groups together')
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        expect(pop.get_by_role('combobox', name='Groups', exact=True)).to_have_value('pooled')
        pop.get_by_role('combobox', name='Groups', exact=True).select_option(label='Each group on its own')
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Each group on its own')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        shot(page, 'fair-share-pooled-edited', width, theme)
        panel.get_by_role('button', name='Close panel', exact=True).click()
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


@pytest.mark.parametrize('width,theme', VIEWS)
def test_workload_proration_basis_and_weekdays_edit_validate_save_clear_and_explain(browser, live_server, h, width, theme):
    """Desktop and phone: edit, validate, save, read-only inspect, diff and clear proration_basis (including
    eligible_duty_days) and proration_weekdays, and verify the quota explanation names the basis used."""
    flag(h, legacy=False)
    person_id = h.seed['people'][0]
    row = line(
        {'min': {'value': 6, 'level': 'mandatory'}},
        who={'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person_id]}]},
        measure='duties',
        period={'kind': 'calendar_week', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
    )
    v2_rule(h, 'workload_limit', [row])
    route = f"rules/workload_limit/{row['id']}"
    context, page = themed(browser, live_server, 'coordinator', width, theme)
    ro_context = None
    try:
        navigate(page, route)
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')

        # Choose Eligible duty days and selected weekdays in department week order (Sunday first).
        own_choice(pop, 'Proration basis', 'Eligible duty days')
        expect(pop.get_by_role('combobox', name='Proration basis', exact=True)).to_have_value('eligible_duty_days')
        expect(pop).to_contain_text('eligible duty days count only days with sessions the person is eligible for')

        weekdays_radio = pop.get_by_role('radiogroup', name='Proration weekdays', exact=True)
        expect(weekdays_radio.get_by_role('radio', name='Every working day', exact=True)).to_be_visible()
        weekdays_radio.get_by_role('radio', name='Own value', exact=True).click()
        day_group = pop.get_by_role('group', name='Proration weekdays', exact=True)
        expect(day_group).to_be_visible()
        # Department default starts on Sunday; buttons follow weekOrder().
        assert day_group.locator('button').first.get_attribute('aria-label') == 'Sunday'
        if width <= 720:
            for button in day_group.locator('button').all():
                box = button.bounding_box()
                assert box and box['width'] >= 44 and box['height'] >= 44, box
        day_group.get_by_role('button', name='Thursday', exact=True).click()
        day_group.get_by_role('button', name='Monday', exact=True).click()
        expect(day_group.get_by_role('button', name='Monday', exact=True)).to_have_attribute('aria-pressed', 'true')
        expect(day_group.get_by_role('button', name='Thursday', exact=True)).to_have_attribute('aria-pressed', 'true')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')

        # Validation issues for both settings (including an indexed array path) attach to their controls.
        def reject_once(req_route):
            req_route.fulfill(
                status=200,
                content_type='application/json',
                body=json.dumps({
                    'duplicates': [], 'overlaps': [], 'line_overlaps': {}, 'line_replaces': {}, 'warnings': [],
                    'counting_attention': [], 'dated': {}, 'inherited': {}, 'lines': [], 'relations': {},
                    'line_specificity': {},
                    'issues': [
                        {'field': 'rule.catalogue.lines.0.settings.block_quota.proration_basis',
                         'code': 'INVALID_RULE_DEFINITION', 'message': 'Invalid proration basis'},
                        {'field': 'rule.catalogue.lines.0.settings.block_quota.proration_weekdays.0',
                         'code': 'INVALID_RULE_DEFINITION', 'message': 'Weekday must be between Monday and Sunday'},
                    ],
                }),
            )

        check_url = re.compile(r'/api/rules/catalogue/workload_limit/check(?:\?.*)?$')
        page.route(check_url, reject_once, times=1)
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_be_visible()
        basis_select = pop.get_by_role('combobox', name='Proration basis', exact=True)
        expect(basis_select).to_have_attribute('aria-invalid', 'true')
        expect(day_group).to_have_attribute('aria-invalid', 'true')
        expect(pop.get_by_role('alert')).to_have_count(2)
        expect(pop).to_contain_text('Invalid proration basis')
        expect(pop).to_contain_text('Weekday must be between Monday and Sunday')

        # Real server check passes and keeps both settings.
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Eligible duty days')
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Monday, Thursday')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        rule = propose_and_approve(page, h, 'workload_limit', 'Prorate by eligible duty days on selected weekdays', version=2)
        saved_settings = rule['lines'][0]['settings']['block_quota']
        assert saved_settings['proration_basis'] == 'eligible_duty_days'
        assert saved_settings['proration_weekdays'] == [0, 3]

        # Reload and confirm read-only display shows weekday names and basis, never raw integers.
        page.reload()
        navigate(page, route)
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Eligible duty days')
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Monday, Thursday')
        ro_context, ro_page = themed(browser, live_server, 'auditor', width, theme)
        navigate(ro_page, route)
        ro_panel = ro_page.locator('.rc-line-panel')
        ro_panel.get_by_role('button', name='Details…', exact=True).click()
        ro_pop = ro_page.locator('.rc-settings')
        expect(ro_pop).to_contain_text('Eligible duty days')
        expect(ro_pop).to_contain_text('Monday, Thursday')
        expect(ro_pop.locator('.rc-days')).to_have_count(0)

        # Quota explanation on a real validated rota names the basis and selected weekdays.
        leave = h.command('coordinator', 'request.create', {
            'person_id': person_id, 'kind': 'leave',
            'start': '2026-10-05T00:00:00+03:00', 'end': '2026-10-06T00:00:00+03:00',
            'private_reason': 'Synthetic leave on selected proration weekday',
        })['record']
        h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve synthetic leave'},
                  leave['id'], leave['revision'])
        workspace = h.workspace('Proration explanation rota', '2026-10-04', '2026-10-11')
        workspace = h.shift(workspace, start='2026-10-05T08:00:00+03:00', end='2026-10-05T12:00:00+03:00')['workspace']
        workspace = h.shift(workspace, start='2026-10-08T08:00:00+03:00', end='2026-10-08T12:00:00+03:00')['workspace']
        workspace = h.lifecycle(workspace, 'validate')['workspace']
        if width > 720:
            navigate(page, 'planner')
            open_rota(page, workspace['id'])
            planner_tool(page, 'Workload targets for this rota')
            targets = page.locator('[data-rota-targets]')
            expect(targets).to_contain_text('6 prorated by eligible duty days on Mon, Thu')
            expect(targets).to_contain_text('3 (prorated: 1 of 2 eligible duty days on Mon, Thu)')
        navigate(page, f'schedule/issues?draft={workspace["id"]}')
        page.locator('#main').get_by_role('button', name='Show evidence').first.click()
        expect(page.locator('#main')).to_contain_text('eligible duty days on selected weekdays')

        # Clearing proration_weekdays on the line sends null (Every working day), never an invalid empty list.
        navigate(page, route)
        panel.get_by_role('button', name='Edit…', exact=True).click()
        pop = page.locator('.rc-settings')
        pop.get_by_role('radiogroup', name='Proration weekdays', exact=True).get_by_role('radio', name='Every working day', exact=True).click()
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        expect(panel.locator('.rc-lp-settings')).to_contain_text('Every working day')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        cleared_rule = propose_and_approve(page, h, 'workload_limit', 'Use every working day for proration', version=2)
        assert cleared_rule['lines'][0]['settings']['block_quota'].get('proration_weekdays') is None

        # Rule-level Settings diff formats both settings in plain words, and unchecking all days clears safely.
        page.reload()
        navigate(page, 'rules/workload_limit')
        page.locator('.topbar').get_by_role('button', name='Settings', exact=True).click()
        rule_pop = page.locator('.rc-settings')
        rule_pop.get_by_role('combobox', name='Proration basis', exact=True).select_option('eligible_duty_days')
        rule_days = rule_pop.get_by_role('group', name='Proration weekdays', exact=True)
        rule_days.get_by_role('button', name='Sunday', exact=True).click()
        rule_days.get_by_role('button', name='Wednesday', exact=True).click()
        rule_pop.get_by_role('button', name='Keep', exact=True).click()
        expect(rule_pop).to_have_count(0)
        page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d+ change')).click()
        diff_dialog = page.get_by_role('dialog')
        expect(diff_dialog.locator('.rc-settings-diff')).to_contain_text('Proration basis')
        expect(diff_dialog.locator('.rc-settings-diff')).to_contain_text('Eligible duty days')
        expect(diff_dialog.locator('.rc-settings-diff')).to_contain_text('Proration weekdays')
        expect(diff_dialog.locator('.rc-settings-diff')).to_contain_text('Sunday, Wednesday')
        diff_dialog.get_by_role('button', name='Cancel', exact=True).click()
        # Clearing all rule-level weekdays keeps cleanly without sending [].
        page.locator('.topbar').get_by_role('button', name='Settings', exact=True).click()
        rule_pop = page.locator('.rc-settings')
        rule_days = rule_pop.get_by_role('group', name='Proration weekdays', exact=True)
        rule_days.get_by_role('button', name='Sunday', exact=True).click()
        rule_days.get_by_role('button', name='Wednesday', exact=True).click()
        rule_pop.get_by_role('button', name='Keep', exact=True).click()
        expect(rule_pop).to_have_count(0)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        if ro_context:
            ro_context.close()
        context.close()
