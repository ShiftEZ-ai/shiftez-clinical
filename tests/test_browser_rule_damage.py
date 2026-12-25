"""A damaged rule is named where people look. From there it opens in the app's own sheet, with the app's own Retire."""
import re

import pytest
from playwright.sync_api import expect

from .governance_support import identity
from .test_browser import browser, live_server, navigate, open_rota, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag, shot
from .test_rule_damage import DAMAGE, alone, change, kind_of, store

pytestmark = pytest.mark.browser
WIDE = {'width': 1440, 'height': 900}
SAID = 'This rule is damaged and may not apply as written.'


def test_from_home_it_opens_and_is_retired_also_where_the_rules_page_does_not_open(browser, live_server, h):  # noqa: F811
    flag(h, legacy=False)
    alone(h)
    identity(h, 'second_approver', ['approver'])
    ident = store(h, DAMAGE['hours as text'], name='Night rest')
    context, page = sign_in(browser, live_server, 'approver', WIDE)
    needs = page.locator('.home-needs')
    try:
        for name in ('hours as text', 'scope is null', 'line ends on an impossible date', 'line is null'):
            change(h, ident, DAMAGE[name], kind=kind_of(DAMAGE[name]))
            navigate(page, 'home')
            page.reload()
            expect(needs, name).to_contain_text('1 rule is damaged and may not apply')
            expect(needs, name).to_contain_text('Night rest')
            link = needs.get_by_role('button', name='Open rule')
            if name == 'line is null':  # its sheet cannot be drawn: named, without a link
                expect(link).to_have_count(0)
                continue
            link.click()
            expect(page.get_by_role('button', name='Retire rule', exact=True), name).to_be_visible()
            expect(page.locator('.rule-problem-details'), name).to_contain_text(SAID + ' Retire it, then add it again.')
        change(h, ident, DAMAGE['hours as text'], kind='min_rest')
        navigate(page, 'home')
        page.reload()
        expect(needs).to_contain_text('1 rule is damaged and may not apply')
        shot(page, 'damaged-home', full_page=False)
        needs.get_by_role('button', name='Open rule').click()
        expect(page.locator('.rule-problem-details')).to_contain_text(SAID)
        shot(page, 'damaged-sheet', full_page=False)
        page.get_by_role('button', name='Retire rule', exact=True).click()
        dialog = page.get_by_role('dialog', name='Retire rule')
        dialog.get_by_label('Reason', exact=True).fill('It is damaged')
        dialog.get_by_role('button', name='Retire rule', exact=True).click()
        expect(page.locator('.toast').filter(has_text=re.compile('1 of 2'))).to_be_visible()  # as many people as for any safety rule
    finally:
        context.close()


def test_a_rule_this_version_does_not_know_is_named_without_a_way_to_retire_it(browser, live_server, h):  # noqa: F811
    alone(h)
    ident = store(h, DAMAGE['unknown kind'], name='Night rest')
    made = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    needs, todo = page.locator('.home-needs'), 'Do not retire it. Reload in a moment; if it stays, contact an administrator.'
    try:
        for name, words in (('unknown rule of the catalogue', 'A rota beside it cannot be checked.'), ('unknown kind', 'It is not applied.')):
            change(h, ident, DAMAGE[name], kind=kind_of(DAMAGE[name]))
            navigate(page, 'home')
            page.reload()
            expect(needs, name).to_contain_text('1 rule cannot be read by this version')
            expect(needs, name).to_contain_text(f'Night rest · {words} {todo}')
            expect(needs.get_by_role('button', name='Open rule'), name).to_have_count(0)
        shot(page, 'unreadable-home', full_page=False)
        navigate(page, 'rules')
        open_rota(page, made['id'])
        expect(page.locator('.health-pill.rule-problem')).to_have_text('1 rule cannot be read by this version')
        shot(page, 'unreadable-footer', full_page=False)
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Submit'))
        first = dialog.locator('.rule-problem.error')
        expect(first).to_have_text(f'1 rule cannot be read by this versionNight rest: It is not applied. {todo}')
        expect(first.get_by_role('button')).to_have_count(0)
        assert first.bounding_box()['y'] < dialog.locator('.publish-summary').bounding_box()['y']
        shot(page, 'unreadable-submit', full_page=False)
    finally:
        context.close()


def test_beside_a_damaged_rule_each_one_that_cannot_be_read_is_named_before_what_to_do(browser, live_server, h):  # noqa: F811
    """One is not to be retired and the other is: nobody may have to guess which."""
    alone(h)
    store(h, DAMAGE['unknown kind'], name='Night rest', kind=kind_of(DAMAGE['unknown kind']))
    store(h, DAMAGE['unknown field'], name='Rest between duties', kind=kind_of(DAMAGE['unknown field']))
    store(h, DAMAGE['weekdays of the scope as text'], name='Weekend rest')
    made = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    todo = 'Do not retire it. Reload in a moment; if it stays, contact an administrator.'
    lines = [f'Night rest: It is not applied. {todo}', f'Rest between duties: It may not apply as written. {todo}']

    def says(box):
        expect(box.locator('.rule-problem-do')).to_have_count(2)
        assert sorted(box.locator('.rule-problem-do').all_inner_texts()) == lines
        expect(box.get_by_role('button')).to_have_text(['Weekend rest'])
        for name in ('Night rest', 'Rest between duties'):
            expect(box.get_by_text(name)).to_have_count(1)
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, 'rules')
        open_rota(page, made['id'])
        page.locator('.health-pill.rule-problem').click()
        says(page.locator('.popover .rule-problem'))
        shot(page, 'mixed-footer', full_page=False)
        page.keyboard.press('Escape')
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        says(page.get_by_role('dialog', name=re.compile('^Submit')).locator('.rule-problem.error'))
        shot(page, 'mixed-submit', full_page=False)
    finally:
        context.close()


def test_a_damaged_safety_rule_is_the_first_thing_in_the_submit_dialog_and_stops_it(browser, live_server, h):  # noqa: F811
    alone(h)
    store(h, DAMAGE['weekdays of the scope as text'], name='Night rest')
    store(h, DAMAGE['overtime as text'], name='Weekly hours', kind='max_hours')
    made = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', WIDE)
    try:
        navigate(page, 'rules')
        open_rota(page, made['id'])
        expect(page.locator('.health-pill.rule-problem')).to_have_text('2 rules are damaged')
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Submit'))
        first, other = dialog.locator('.rule-problem.error'), dialog.locator('.rule-problem.warning')
        expect(first).to_have_text('1 rule is damaged and may not applyNight rest')
        expect(other).to_have_text('1 rule is damaged and may not applyWeekly hours')
        submit = dialog.get_by_role('button', name='Submit for review', exact=True)
        expect(submit).to_be_disabled()
        order = [part.bounding_box()['y'] for part in (first, dialog.locator('.publish-summary'), other, submit)]
        assert order == sorted(order)
        shot(page, 'damaged-submit', full_page=False)
    finally:
        context.close()
