"""Rule New line picker: Everyone appears first and starts a line with no who-filter; same-named people are told
apart by short code or rank (falling back only when still tied), and distinct choice kinds are clearly labelled."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import catalogue_rule, flag, line

pytestmark = [pytest.mark.browser, pytest.mark.todays_rules]


def _add_person(h, display_name, category_id, short_code=''):
    person = h.configure('people', {
        'display_name': display_name,
        'short_code': short_code,
    })['record']
    h.command('coordinator', 'membership.create', {
        'person_id': person['id'],
        'category_id': category_id,
        'starts_on': '2020-01-01',
    })
    return person


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_new_line_picker_offers_everyone_first_and_starts_without_who_filter(browser, live_server, h, width, scheme):
    flag(h)
    catalogue_rule(h, 'duties_per_week', [
        line({'max': {'value': 3, 'level': 'mandatory'}},
             where={'conditions': [{'field': 'service_ids', 'values': [h.seed['services'][0]]}]}),
    ])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': width, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'rules/duties_per_week')
        main = page.locator('#main')
        main.get_by_role('button', name='New line: a person, rank, clinic or #tag').click()
        picker = page.locator('.picker')
        expect(picker).to_be_visible()
        # Everyone is the very first choice, without an "Others" section header above it.
        first_option = picker.get_by_role('option').first
        expect(first_option).to_have_text('Everyone')
        expect(picker.locator('.picker-group', has_text='Others')).to_have_count(0)

        first_option.click()
        panel = page.locator('.rc-line-panel')
        expect(panel.get_by_role('heading', level=2)).to_contain_text('Everyone at all clinics')
        who_section = panel.locator('.rc-lp-section').filter(has=page.get_by_role('heading', name=re.compile('^Who')))
        expect(who_section.locator('.cond-line')).to_have_count(0)

        panel.get_by_label('Maximum', exact=True).fill('5')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()

        page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d+ changes?$')).click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason', exact=True).fill('Add department default cap')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(main.locator('.rc-waiting')).to_contain_text('waiting for approval')
    finally:
        context.close()
    assert not errors
    entry = next(e for e in h.get('approver', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_week')
    lines = entry['proposed']['definition']['rule']['lines']
    assert any(not (ln.get('who') or {}).get('conditions') and not (ln.get('where') or {}).get('conditions')
               and ln['numbers']['max']['value'] == 5 for ln in lines)


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_new_line_picker_disambiguates_same_named_people_and_kinds(browser, live_server, h, width, scheme):
    flag(h)
    catalogue_rule(h, 'duties_per_week', [line({'max': {'value': 5, 'level': 'mandatory'}})])
    cats = h.get('admin', '/api/catalogues')
    rank_a, rank_b = cats['categories'][0], cats['categories'][1]

    code_one = _add_person(h, 'Staff Shared Code (test)', rank_a['id'], short_code='SC1')
    code_two = _add_person(h, 'Staff Shared Code (test)', rank_b['id'], short_code='SC2')
    _add_person(h, 'Staff Shared Rank (test)', rank_a['id'])
    _add_person(h, 'Staff Shared Rank (test)', rank_b['id'])
    _add_person(h, 'Staff Shared Tied (test)', rank_a['id'])
    _add_person(h, 'Staff Shared Tied (test)', rank_a['id'])
    h.configure('locations', {'name': 'Continuity clinic', 'location_type_id': cats['location_types'][0]['id'], 'starts_on': '2020-01-01'})
    tag = h.configure('tags', {'name': 'Priority', 'labels': ['people']})['record']
    h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': code_one['id']}], 'remove': [], 'reason': 'Test setup'},
              tag['id'], tag['revision'])

    context, page = sign_in(browser, live_server, 'coordinator', {'width': width, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'rules/duties_per_week')
        main = page.locator('#main')

        # 1. Same-named people with distinct short codes: told apart by code and kind, with rank shown once.
        main.get_by_role('button', name='New line: a person, rank, clinic or #tag').click()
        search = page.get_by_role('combobox', name='Search New line')
        rows = page.locator('.picker .picker-row')

        def picker_labels(search_text):
            expect(rows.filter(has_text=search_text)).not_to_have_count(0)
            return rows.locator('.picker-label').all_text_contents()

        def picker_hints():
            expect(rows.first).to_be_visible()
            return rows.locator('.picker-hint').all_text_contents()

        search.fill('Staff Shared Code (test)')
        labels = picker_labels('Staff Shared Code (test)')
        hints = picker_hints()
        assert dict(zip(labels, hints)) == {
            'Staff Shared Code (test) · SC1 · Person': rank_a['name'],
            'Staff Shared Code (test) · SC2 · Person': rank_b['name'],
            'Staff Shared Code (test) · SC1 · Usual assignee': rank_a['name'],
            'Staff Shared Code (test) · SC2 · Usual assignee': rank_b['name'],
        }
        assert len(labels) == 4
        assert [lbl.endswith('· Person') for lbl in labels] == [True, True, False, False]

        # 2. Same-named people without codes: told apart by rank and kind (never bare numbers).
        search.fill('Staff Shared Rank (test)')
        rank_labels = picker_labels('Staff Shared Rank (test)')
        assert set(rank_labels) == {
            f"Staff Shared Rank (test) · {rank_a['name']} · Person",
            f"Staff Shared Rank (test) · {rank_b['name']} · Person",
            f"Staff Shared Rank (test) · {rank_a['name']} · Usual assignee",
            f"Staff Shared Rank (test) · {rank_b['name']} · Usual assignee",
        }
        assert not any(re.search(r' · [1-4]\b', text) for text in rank_labels)

        # 3. Same-named people tied on rank with no codes: numbered per kind (1..2, never 1..4).
        search.fill('Staff Shared Tied (test)')
        tied_labels = picker_labels('Staff Shared Tied (test)')
        assert tied_labels == [
            'Staff Shared Tied (test) · 1 · Person',
            'Staff Shared Tied (test) · 2 · Person',
            'Staff Shared Tied (test) · 1 · Usual assignee',
            'Staff Shared Tied (test) · 2 · Usual assignee',
        ]

        # 4. Clinic vs Location sharing a name, and people tag vs Usual assignee tag: clearly labelled by kind.
        search.fill('Continuity clinic')
        place_labels = picker_labels('Continuity clinic')
        assert 'Continuity clinic · Clinic' in place_labels
        assert 'Continuity clinic · Location' in place_labels
        assert 'Can work at Continuity clinic' in place_labels

        search.fill('#Priority')
        tag_labels = picker_labels('#Priority')
        assert tag_labels == ['#Priority · Tags', '#Priority · Usual assignee']

        # 5. Picking SC2 as Person scopes Who to SC2; reopening still keeps Everyone first even with Recent picks.
        search.fill('Staff Shared Code (test)')
        page.locator('.picker .picker-row', has_text='SC2 · Person').click()
        panel = page.locator('.rc-line-panel')
        expect(panel.get_by_role('heading', level=2)).to_contain_text('Staff Shared Code (test)')
        panel.get_by_label('Maximum', exact=True).fill('2')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()

        main.get_by_role('button', name='New line: a person, rank, clinic or #tag').click()
        expect(page.locator('.picker').get_by_role('option').first).to_have_text('Everyone')
        page.get_by_role('combobox', name='Search New line').fill('Staff Shared Code (test)')
        page.locator('.picker .picker-row', has_text='SC1 · Usual assignee').click()
        expect(panel.get_by_role('heading', level=2)).to_contain_text('Everyone at Staff Shared Code (test)')
        panel.get_by_label('Maximum', exact=True).fill('4')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        panel.get_by_role('button', name='Close panel', exact=True).click()

        page.locator('.topbar').get_by_role('button', name=re.compile(r'^Propose \d+ changes?$')).click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Reason', exact=True).fill('Distinct person and usual assignee lines')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(main.locator('.rc-waiting')).to_contain_text('waiting for approval')
    finally:
        context.close()
    assert not errors
    entry = next(e for e in h.get('approver', '/api/rules/catalogue')['entries'] if e['id'] == 'duties_per_week')
    lines = entry['proposed']['definition']['rule']['lines']
    assert any(
        (ln.get('who') or {}).get('conditions') == [{'field': 'person_ids', 'op': 'any', 'values': [code_two['id']]}]
        and not (ln.get('where') or {}).get('conditions')
        for ln in lines
    )
    assert any(
        not (ln.get('who') or {}).get('conditions')
        and (ln.get('where') or {}).get('conditions') == [{'field': 'usual_assignee_ids', 'op': 'any', 'values': [code_one['id']]}]
        for ln in lines
    )


def test_rules_list_new_line_picker_offers_everyone_first_and_opens_editor(browser, live_server, h):
    flag(h)
    catalogue_rule(h, 'duties_per_week', [
        line({'max': {'value': 3, 'level': 'mandatory'}},
             where={'conditions': [{'field': 'service_ids', 'values': [h.seed['services'][0]]}]}),
    ])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        navigate(page, 'rules')
        main = page.locator('#main')
        main.locator('li.rt-item').filter(has_text='Duties per week').get_by_role('button', name='Duties per week lines').click()
        main.get_by_role('button', name='+ New line in Duties per week', exact=True).click()
        picker = page.locator('.picker')
        expect(picker.get_by_role('option').first).to_have_text('Everyone')
        picker.get_by_role('option').first.click()
        expect(page).to_have_url(re.compile('#rules/duties_per_week/'))
        panel = page.locator('.rc-line-panel')
        expect(panel.get_by_role('heading', level=2)).to_contain_text('Everyone at all clinics')
        who_section = panel.locator('.rc-lp-section').filter(has=page.get_by_role('heading', name=re.compile('^Who')))
        expect(who_section.locator('.cond-line')).to_have_count(0)
    finally:
        context.close()
    assert not errors
