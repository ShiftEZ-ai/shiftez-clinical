"""An impossible range is said beside the edited line before proposing.

The server's check says it (b18388c1b: contracts number_range_errors, "The maximum is below the minimum: no session
could meet it."), in the line panel's alert and in the check bar once the change is kept; nothing is saved. This
replaced the earlier at-field wording of cycle 5 (D-3), whose two tests in test_browser_cycle5_fixes.py it supersedes:
desktop light and phone dark, as they ran."""
import json
import pytest
from playwright.sync_api import expect
from .test_browser import browser, live_server, sign_in, navigate  # noqa: F401
from .test_browser_rule_catalogue import flag, catalogue_rule, line

pytestmark = [pytest.mark.browser, pytest.mark.postgres,
              pytest.mark.parametrize('h', ['postgresql'], indirect=True)]
RANGE = 'The maximum is below the minimum: no session could meet it.'


@pytest.mark.parametrize('width,theme', [(1440, 'light'), (390, 'dark')])
def test_range_error_and_pool_warning_are_inline(browser, live_server, h, width, theme):
    flag(h)
    candidate = line({'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'}})
    catalogue_rule(h, 'people_per_session', [candidate])
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900}, color_scheme=theme)
    try:
        navigate(page, 'rules/people_per_session/' + candidate['id'])
        panel = page.locator('.rc-line-panel')
        expect(panel.get_by_role('img', name='No duplicate or overlap')).to_have_count(1)  # a valid line, checked
        panel.get_by_label('Minimum', exact=True).fill('40')
        panel.get_by_label('Maximum', exact=True).fill('1')
        # Seen without saving: the server's sentence, and no "No duplicate or overlap" tick.
        expect(panel.get_by_role('alert')).to_contain_text(RANGE)
        expect(panel.get_by_role('img', name='No duplicate or overlap')).to_have_count(0)
        panel.get_by_role('button', name='Keep change', exact=True).click()
        expect(page.locator('.rc-checkbar')).to_contain_text(RANGE)
        panel.get_by_label('Maximum', exact=True).fill('40')
        expect(panel.get_by_role('alert')).to_contain_text('Rule cannot be met')
        expect(panel.get_by_role('alert')).not_to_contain_text(RANGE)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        saved = next(e['rule'] for e in h.get('coordinator', '/api/rules/catalogue')['entries'] if e['id'] == 'people_per_session')
        assert saved['definition']['rule']['lines'][0]['numbers']['min']['value'] == 1
    finally:
        context.close()


def test_a_refused_effect_read_is_the_lines_own_error_without_retry(browser, live_server, h):
    """The effect read of an impossible line is refused by the server's check (422 RULE_CHECK_FAILED). That refusal is
    the line's range error, said once; it is not a failed load, so there is no second alert and no Retry."""
    flag(h)
    candidate = line({'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'}})
    catalogue_rule(h, 'people_per_session', [candidate])

    def effect(route):
        sent = json.loads(route.request.post_data)
        numbers = sent['line']['numbers']
        if numbers['min']['value'] > numbers['max']['value']:
            route.continue_()  # the real server's check refuses it
            return
        route.fulfill(json={'line_id': sent['line']['id'], 'preview': True, 'committed': False, 'relations': {}, 'effects': {sent['line']['id']: [
            {'workspace_id': 'w1', 'name': 'Rota 4–10 Oct', 'revision': 1, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
             'effect': {'status': 'ready', 'clears': 1, 'adds': 0, 'effect': 'clears', 'summary': ''}, 'cleared_checks': 1, 'new_must_checks': 0}]}})

    def refused(response):
        if not response.url.endswith('/api/rules/catalogue/people_per_session/effect'):
            return False
        numbers = json.loads(response.request.post_data)['line']['numbers']
        return (numbers['min']['value'], numbers['max']['value']) == (40, 1)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, color_scheme='light')
    try:
        page.route('**/api/rules/catalogue/people_per_session/effect', effect)
        navigate(page, 'rules/people_per_session/' + candidate['id'])
        panel = page.locator('.rc-line-panel')
        expect(panel.locator('.rc-effect li').nth(0)).to_contain_text('Clears 1 problem')  # a valid line has its effect
        with page.expect_response(refused) as answer:
            panel.get_by_label('Minimum', exact=True).fill('40')
            panel.get_by_label('Maximum', exact=True).fill('1')
        assert answer.value.status == 422 and answer.value.json()['error']['code'] == 'RULE_CHECK_FAILED'
        expect(panel.locator('.rc-effect-box')).to_have_count(0)  # the refusal was handled: no effect, no failure note
        expect(panel.get_by_role('alert')).to_have_count(1)
        expect(panel.get_by_role('alert')).to_contain_text(RANGE)
        expect(panel.get_by_role('button', name='Retry')).to_have_count(0)
        expect(panel.locator('.read-failed')).to_have_count(0)
    finally:
        context.close()
