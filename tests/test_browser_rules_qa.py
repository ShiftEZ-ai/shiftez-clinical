"""QA sweep before rc.9 (Rules catalogue): the regressions found there — number-by-number words, the selection bar's
count and actions agreeing, same-button confirm on Remove lines, the read-only line panel and Needs attention on a
phone."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import bar_action, catalogue_rule, flag, line, selection
from .test_rule_catalogue_conflicts import lines_for

pytestmark = pytest.mark.browser


def n(value):
    return {'value': value, 'level': 'mandatory'}


def monthly(h):
    """Everyone min 2 max 5, the rank min 1 and Alex max 3: line 1 gives its min to the rank and its max to Alex."""
    a = h.seed['people'][0]
    rank = {'conditions': [{'field': 'category_ids', 'values': [h.seed['category']]}]}
    dates = {'starts_on': '2026-10-01', 'ends_on': '2027-01-01'}
    return catalogue_rule(h, 'duties_per_month', [line({'min': n(2), 'max': n(5)}, **dates), line({'min': n(1)}, who=rank, **dates),
                                           line({'max': n(3)}, who={'conditions': [{'field': 'person_ids', 'values': [a]}]}, **dates)])


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_needs_attention_words_and_the_selection_count(browser, live_server, h, width, scheme):
    flag(h)
    _, groups = lines_for(h, 'tag and rank')
    catalogue_rule(h, 'duties_per_month', groups)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': width, 'height': 900})
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'rules')
        main = page.locator('#main')
        main.locator('button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile('^Needs attention')).click()
        issue = main.locator('tr.rt-issue').filter(has_text='both apply')
        expect(issue).to_contain_text('Line 1 and line 2 both apply to 1 person: the stricter number binds')
        expect(issue).not_to_contain_text('other numbers')
        # The footer counts in the Fix list's level words, never "issues" (#2270): Both apply could be improved.
        expect(main.locator('.dt-count').filter(has_text='could improve').first).to_be_attached()
        expect(main.locator('.dt-count').filter(has_text='issue')).to_have_count(0)
        if width < 720:  # a phone scrolls the table sideways rather than crushing the sentence to a word a line
            assert issue.locator('td').nth(3).bounding_box()['width'] >= 200
        # A picked issue that a search hides is still picked: the bar's count and its action agree.
        issue.locator('input.bulk-check').check()
        main.get_by_role('searchbox', name='Search issues').fill('zzz')
        expect(selection(page)).to_contain_text('Both apply')
        bar_action(page, 'Acknowledge')  # in ⋯ More on a phone
        page.get_by_role('dialog', name='Acknowledge 1 issue').get_by_role('button', name='Acknowledge', exact=True).click()
        expect(page.locator('.toast').filter(has_text='1 issue acknowledged for everyone.')).to_be_visible()
    finally:
        context.close()


def test_the_check_says_which_numbers_give_way_and_remove_lines_asks_twice(browser, live_server, h):
    flag(h)
    saved = monthly(h)['definition']['rule']['lines']
    checked = h.get('coordinator', '/api/rules/catalogue/duties_per_month/detail')['check']
    [replacement] = checked['overlaps']
    assert replacement['line_id'] == saved[0]['id']
    assert replacement['numbers'] == ['max', 'min'] and replacement['people'] == 3
    assert checked['line_replaces'] == {
        row['id']: [{'replaced_line_id': saved[0]['id'], 'numbers': [number]}]
        for row, number in zip(saved[1:], ('min', 'max'))
    }
    context, page = sign_in(browser, live_server, 'coordinator')
    check = '**/api/rules/catalogue/duties_per_month/check'
    try:
        with holding(page) as held:
            held.hold(check)
            with page.expect_request(check):
                navigate(page, 'rules/duties_per_month')
            main = page.locator('#main')
            everyone = main.locator(f'tr[data-line="{saved[0]["id"]}"]')
            everyone.locator('input.bulk-check').check()
            remove = selection(page).get_by_role('button', name='Remove lines')
            first = remove.element_handle()
            remove.click()  # armed: the first press asks
            expect(main.locator('tr[data-row]')).to_have_count(3)
            # The check answers between the two presses and draws the bar again: Remove lines stays armed.
            held.release(check)
            page.wait_for_function('b => !b.isConnected', arg=first)
            expect(everyone.locator('.rc-overlap')).to_have_count(0)
            expect(everyone).not_to_contain_text('no longer applies')
            expect(main.locator('.rc-checkbar')).to_be_empty()
            expect(remove).to_have_attribute('aria-label', 'Confirm? Remove lines')
            remove.click()
            expect(main.locator('tr[data-row]')).to_have_count(2)
    finally:
        context.close()


def test_a_read_only_line_panel_keeps_its_titles_clear(browser, live_server, h):
    flag(h)
    monthly(h)
    context, page = sign_in(browser, live_server, 'auditor')
    try:
        navigate(page, 'rules/duties_per_month')
        page.locator('#main tr[data-row]').filter(has_text='Staff 01(test)').locator('td[data-col="who"]').click()
        panel = page.locator('.rc-line-panel')
        expect(panel.locator('.rc-lp-title').first).to_be_visible()
        expect(panel.locator('.cond-fact').first).to_be_visible()
        title, item = panel.locator('.rc-lp-title').first.bounding_box(), panel.locator('.cond-fact').first.bounding_box()
        assert title['y'] + title['height'] <= item['y'], (title, item)  # the filters sit under their title, not over it
        expect(panel.get_by_label('Minimum', exact=True)).to_have_attribute('placeholder', '1↰')
        expect(panel.get_by_role('button', name='+ Add filter rule')).to_have_count(0)
        expect(panel.locator('.cond-line select:not([disabled])')).to_have_count(0)
    finally:
        context.close()
