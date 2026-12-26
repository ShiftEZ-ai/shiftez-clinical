"""Companion cover in the rule editor's Settings: Who triggers cover picks a role, rank or tag (the fields the contract
allows), Count companions counts each selected supervisor, and conditions replace the named people an older rule
kept. Desktop 1440 light and dark, and phone 390."""
import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s

from .test_browser import add_filter, browser, live_server, navigate  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import line, themed, v2_rule
from .test_browser_rule_filter_builder import pick
from .test_browser_source_parity import activate, entry, propose

pytestmark = pytest.mark.browser
NAMED = 'Only when these people are on duty'


@pytest.mark.parametrize('width,theme', [(1440, 'light'), (1440, 'dark'), (390, 'dark')])
def test_a_role_triggers_cover_for_each_selected_supervisor_and_reads_back(browser, live_server, h, width, theme):
    flag(h, legacy=False)
    v2_rule(h, 'companion_cover', [line({'min': {'value': 1, 'level': 'mandatory'}})],
            settings={'minimum_cover': {'when_person_ids': [h.seed['people'][0]]}})
    role = s.ROLE_LABELS['approver']
    only = s.MinimumCover.model_json_schema()['properties']['when_conditions']['x-condition-fields']
    offered = [d['label'] for d in s.CONDITION_FIELD_DEFINITIONS if d['key'] in only]
    context, page = themed(browser, live_server, 'coordinator', width, theme)
    try:
        navigate(page, 'rules/companion_cover')
        page.get_by_role('button', name='Settings', exact=True).click()
        pop = page.locator('.rc-settings')
        expect(pop).to_contain_text(NAMED)  # the stored named trigger stays readable
        trigger = pop.get_by_role('group', name='Who triggers cover')
        add_filter(trigger)
        row = trigger.locator('.cond-line').first
        expect(row.get_by_label('Filter on', exact=True).locator('option')).not_to_have_count(0)
        fields = [t.strip() for t in row.get_by_label('Filter on', exact=True).locator('option').all_inner_texts()]
        assert set(offered) <= set(fields) and 'Person' not in fields
        pick(page, row, 'Role', [role])
        pop.get_by_label('Count companions', exact=True).select_option(label='For each selected supervisor')
        pop.get_by_role('button', name='Keep', exact=True).click()
        expect(pop).to_have_count(0)
        propose(page, 'Approvers on duty each need their own companion')
        cover = entry(h, 'companion_cover')['proposed']['definition']['rule']['settings']['minimum_cover']
        assert cover['when_conditions']['conditions'][0]['field'] == 'roles'
        assert cover['when_conditions']['conditions'][0]['values'] == ['approver']
        assert cover['companion_count'] == 'supervisor'
        assert not cover.get('when_person_ids')  # conditions replace the named people
        activate(h, 'companion_cover')
        page.reload()
        page.get_by_role('button', name='Settings', exact=True).click()
        pop = page.locator('.rc-settings')
        expect(pop.get_by_role('group', name='Who triggers cover')).to_contain_text(role)
        expect(pop.get_by_label('Count companions', exact=True)).to_have_value('supervisor')
        expect(pop).not_to_contain_text(NAMED)
    finally:
        context.close()
