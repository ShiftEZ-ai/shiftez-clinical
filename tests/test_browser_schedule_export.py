"""Schedule › Print or export: one dialog with a live paged preview (the pages that print), presets (built-in and saved,
shared, defaults) and page settings; PDF through the print window on the chosen paper, PNG and CSV. Light colours in
either theme. See docs/design/schedule-views.md (Export) and docs/design/view-defaults-and-print-presets.md."""
import csv
from datetime import date, timedelta
import io
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse
import zipfile

import pypdfium2
import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

from .governance_support import identity
from .test_browser import browser, live_server, sign_in, navigate, planner_tool, pick_view  # noqa: F401
from .test_browser_pairs import paired
from .test_browser_qa_planner import checked_rota, clinic, settled
from .test_leave_disclosure import setting

pytestmark = pytest.mark.browser


def open_export(page):
    planner_tool(page, 'Export…')
    dialog = page.get_by_role('dialog', name='Print or export', exact=True)
    preview = dialog.get_by_role('img', name='Preview of the pages', exact=True)
    expect(preview.locator('.export-page').first).to_be_visible()
    return dialog, preview


def dates(dialog, label, first, last):
    group = dialog.get_by_role('group', name=label, exact=True)
    for field, day in (('First day', first), ('Last day', last)):
        group.get_by_label(field, exact=True).fill(day)
        group.get_by_label(field, exact=True).press('Tab')


def sessions_reads(page):
    """The [start, end) of every published sessions read the page makes from now on."""
    spans = []

    def seen(request):
        if '/api/schedule/sessions?' in request.url:
            q = parse_qs(urlparse(request.url).query)
            spans.append((q['start'][0], q['end'][0]))
    page.on('request', seen)
    return spans


def later(day, days):
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def within_one_read(spans):
    assert spans and all((date.fromisoformat(b) - date.fromisoformat(a)).days <= s.SCHEDULE_SESSIONS_MAX_DAYS for a, b in spans)


def preset(page, dialog, name):
    dialog.get_by_role('button', name=re.compile('^Preset: ')).click()
    return page.get_by_role('menu', name='Presets', exact=True).get_by_role('menuitemradio', name=re.compile('^' + re.escape(name)))


def test_export_pages_the_view_and_saves_pdf_and_png(browser, live_server, h, tmp_path):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        page.evaluate('() => { window.print = () => { window.__printed = document.body.classList.contains("exporting") && document.querySelectorAll("#export-print .export-page").length; }; }')
        page.evaluate("() => document.documentElement.setAttribute('data-theme', 'dark')")
        dialog, preview = open_export(page)
        # Pages of the view under a title block that says it is a draft, in light colours, numbered.
        expect(preview.locator('.export-page').first.locator('.export-head')).to_contain_text('Draft, not published')
        expect(preview.locator('.export-body .wk-grid').first).to_be_visible()
        assert preview.locator('.export-page').first.evaluate('n => getComputedStyle(n).backgroundColor') == 'rgb(255, 255, 255)'
        expect(preview.locator('.dt-resize')).to_have_count(0)
        expect(preview.locator('.view-legend .code-chip')).to_have_count(0)
        expect(preview).to_contain_text('Staff 01(test)')
        expect(preview.locator('.view-legend')).not_to_contain_text('Staff 01(test)')
        pages = preview.locator('.export-page')
        expect(pages.last.locator('.export-foot')).to_contain_text(re.compile(r'Page \d+ of \d+'))
        expect(dialog.get_by_role('status')).to_contain_text(re.compile(r'^\d+ pages? · A4 landscape'))
        # Every page repeats the column headers; Key off drops the legend.
        expect(pages.locator('.wk-head')).to_have_count(pages.count())
        dialog.get_by_role('checkbox', name='Key', exact=True).uncheck()
        expect(preview.locator('.view-legend')).to_have_count(0)
        # Paper and orientation size the pages; the preset is marked changed.
        dialog.get_by_label('Paper', exact=True).select_option('a3')
        dialog.get_by_label('Orientation', exact=True).select_option('portrait')
        expect(dialog.get_by_role('status')).to_contain_text('A3 portrait')
        expect(dialog.get_by_role('button', name=re.compile('^Preset: Standard.*, changed$'))).to_be_visible()
        # PDF: the pages alone go to the print window on the chosen paper, then everything is put back.
        dialog.get_by_role('button', name='Print…', exact=True).click()
        page.wait_for_function('() => window.__printed > 0')
        assert page.evaluate('() => [...document.adoptedStyleSheets].some(s => [...s.cssRules].some(r => r.cssText.includes("297mm 420mm")))')
        folder = Path(os.getenv('PW_TRACE_DIR', str(tmp_path))).parent / 'exports'
        folder.mkdir(parents=True, exist_ok=True)
        pdf = page.pdf(path=str(folder / 'schedule-a3-portrait.pdf'), prefer_css_page_size=True, print_background=True)
        assert pdf.startswith(b'%PDF-')
        with pypdfium2.PdfDocument(pdf) as document:
            assert len(document) == page.evaluate('window.__printed')
            # Paper wraps a name between whole words (c879b084c): the PDF's text breaks the line there, never the word.
            text = ' '.join(''.join(document[i].get_textpage().get_text_range() for i in range(len(document))).split())
            assert 'Staff 01(test)' in text and 'Staff 02(test)' in text
            width, height = document.get_page_size(0)
            assert abs(width - 297 * 72 / 25.4) < 1 and abs(height - 420 * 72 / 25.4) < 1
        page.evaluate("() => window.dispatchEvent(new Event('afterprint'))")
        expect(page.locator('#export-print')).to_have_count(0)
        assert not page.evaluate('() => [...document.adoptedStyleSheets].some(s => [...s.cssRules].some(r => r.cssText.includes("@page")))')
        assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == 'dark'
        # The settings stay for the session: the next dialog opens with them.
        dialog, preview = open_export(page)
        expect(dialog.get_by_label('Paper', exact=True)).to_have_value('a3')
        # PNG: one image per page; only a single-page document completes the dialog.
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        page_count = preview.locator('.export-page').count()
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save PNG', exact=True).click()
        assert download.value.suggested_filename.endswith('.png')
        download.value.save_as(str(folder / 'schedule.png'))
        with open(download.value.path(), 'rb') as f:
            head = f.read(24)
        assert head[:8] == b'\x89PNG\r\n\x1a\n'
        assert int.from_bytes(head[16:20], 'big') > 400  # width in pixels
        if page_count == 1:
            expect(dialog).to_have_count(0)
        else:
            expect(dialog).to_be_visible()
            expect(page.get_by_text(f'Page 1 of {page_count} saved.', exact=True)).to_be_visible()
            dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


def test_presets_save_share_default_and_delete(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        # The first built-in has the API's null target; a saved preset below must use its actual id.
        dialog.get_by_role('button', name=re.compile('^Preset: ')).click()
        menu = page.get_by_role('menu', name='Presets', exact=True)
        expect(menu.get_by_role('menuitem', name='Set as my default', exact=True)).to_have_count(1)
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json.get('kind') == 'table_view.set_default') as changed:
            menu.get_by_role('menuitem', name='Set as my default', exact=True).click()
        assert changed.value.ok
        assert changed.value.request.post_data_json['payload'] == {'table_key': 'schedule_print', 'scope': 'personal', 'view_id': None}
        # A built-in preset sets every field at once: Handout is greyscale.
        preset(page, dialog, 'Handout').click()
        expect(preview.locator('.export-doc')).to_have_class(re.compile(r'\bgrey\b'))
        expect(dialog.get_by_role('radiogroup', name='Colour').get_by_role('radio', name='Greyscale')).to_have_attribute('aria-checked', 'true')
        dialog.get_by_role('button', name=re.compile('^Preset: ')).click()
        menu = page.get_by_role('menu', name='Presets', exact=True)
        expect(menu.get_by_role('menuitem', name=re.compile('^Set as .*default$'))).to_have_count(0)
        expect(menu.get_by_role('menuitem', name='New preset…', exact=True)).to_have_count(1)
        page.keyboard.press('Escape')
        # Save as a new shared preset, then make it the department's default.
        dialog.get_by_role('radiogroup', name='Margins').get_by_role('radio', name='Wide', exact=True).click()
        dialog.get_by_role('button', name=re.compile('^Preset: ')).click()
        page.get_by_role('menu', name='Presets').get_by_role('menuitem', name='New preset…').click()
        form = page.get_by_role('dialog', name='New preset', exact=True)
        form.get_by_label('Preset name', exact=True).fill('Ward handout')
        form.get_by_role('checkbox', name='Share with the department').check()
        form.get_by_role('button', name='Save preset', exact=True).click()
        expect(dialog.get_by_role('button', name='Preset: Ward handout', exact=True)).to_be_visible()
        dialog.get_by_role('button', name='Preset: Ward handout', exact=True).click()
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json.get('kind') == 'table_view.set_default') as changed:
            page.get_by_role('menu', name='Presets').get_by_role('menuitem', name='Set as department default').click()
        assert changed.value.ok
        expect(page.get_by_text('This list now opens with this view for the department.', exact=True)).to_be_visible()
        stored = page.evaluate("() => fetch('/api/table-views?table=schedule_print').then(r => r.json())")
        view = next(v for v in stored['views'] if v['name'] == 'Ward handout')
        assert view['scope'] == 'department' and view['definition']['print']['margins'] == 'wide'
        assert stored['defaults']['department_view_id'] == view['id']
        assert changed.value.request.post_data_json['payload'] == {'table_key': 'schedule_print', 'scope': 'department', 'view_id': view['id']}
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()
    # Someone else in the department opens Print with the department's default preset.
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        expect(dialog.get_by_role('button', name='Preset: Ward handout', exact=True)).to_be_visible()
        expect(dialog.get_by_role('radiogroup', name='Margins').get_by_role('radio', name='Wide')).to_have_attribute('aria-checked', 'true')
        # Delete is reversible, so it acts at once (D42), then Undo brings it back.
        dialog.get_by_role('button', name='Preset: Ward handout', exact=True).click()
        page.get_by_role('menu', name='Presets').get_by_role('menuitem', name='Delete “Ward handout”').click()
        expect(dialog.get_by_role('button', name=re.compile('^Preset: Standard'))).to_be_visible()
        # Undo restores it on the server, then the dialog reads its presets again: open the menu once that read is in.
        with page.expect_response(lambda r: r.request.method == 'GET' and '/api/table-views?table=schedule_print' in r.url):
            page.get_by_role('button', name='Undo', exact=True).click()
        preset(page, dialog, 'Ward handout')
        expect(page.get_by_role('menu', name='Presets').get_by_role('menuitemradio', name=re.compile('^Ward handout'))).to_be_visible()
    finally:
        context.close()


def test_a_saved_view_keeps_the_print_settings_last_used_from_it(browser, live_server, h):
    checked_rota(h)
    wide = h.command('coordinator', 'table_view.create', {'table_key': 'schedule_print', 'name': 'Wide margins',
        'definition': {'print': {'margins': 'wide'}}})['view']
    h.command('coordinator', 'table_view.set_default', {'table_key': 'schedule_print', 'scope': 'personal',
        'view_id': wide['id'], 'clear': False})
    weekly = h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': 'Weekly print',
        'definition': {'planner': {'mode': 'week', 'range': 'week'}}})['view']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        page.evaluate('() => { window.print = () => { window.__printed = true; }; }')
        pick_view(page, 'Weekly print'); settled(page)
        dialog, _ = open_export(page)
        # Nothing printed from the view yet: the personal default preset applies.
        expect(dialog.get_by_role('button', name='Preset: Wide margins', exact=True)).to_be_visible()
        dialog.get_by_label('Paper', exact=True).select_option('a3')
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json.get('kind') == 'table_view.update') as kept:
            dialog.get_by_role('button', name='Print…', exact=True).click()
        assert kept.value.ok
        page.wait_for_function('() => window.__printed === true')
        page.evaluate("() => window.dispatchEvent(new Event('afterprint'))")
        stored = page.evaluate("() => fetch('/api/table-views?table=planner').then(r => r.json())")
        definition = next(v for v in stored['views'] if v['id'] == weekly['id'])['definition']
        assert definition['print']['paper'] == 'a3' and definition['print']['margins'] == 'wide'
        assert definition['planner']['mode'] == 'week' and definition['planner']['range'] == 'week'
    finally:
        context.close()
    # A new session: the view's own settings come before this session's and the personal default.
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        dialog, _ = open_export(page)
        expect(dialog.get_by_label('Paper', exact=True)).to_have_value('a4')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        pick_view(page, 'Weekly print'); settled(page)
        dialog, _ = open_export(page)
        expect(dialog.get_by_label('Paper', exact=True)).to_have_value('a3')
        expect(dialog.get_by_role('radiogroup', name='Margins').get_by_role('radio', name='Wide')).to_have_attribute('aria-checked', 'true')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


def test_range_page_breaks_and_csv(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        # This month, a page per week: the Week view drawn once per week, each week starting a page.
        dialog.get_by_label('Range', exact=True).select_option('month')
        dialog.get_by_label('Page break', exact=True).select_option('week')
        heads = preview.locator('.export-page .export-head')
        expect(heads.nth(3)).to_be_visible()
        assert len(set(heads.all_text_contents())) == heads.count()  # each a different week
        # Closing puts the Schedule back as it was.
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', 'Week view')
        # CSV of the List: every row and person, without the actions column.
        navigate(page, 'schedule/list'); settled(page)
        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Data (CSV)', exact=True).click()
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        text = open(download.value.path(), encoding='utf-8-sig').read()
        head = text.splitlines()[0]
        assert head.startswith('When,') and 'Actions' not in head
        assert 'Staff 01(test)' in text and 'Staff 02(test)' in text
    finally:
        context.close()


def test_several_views_and_date_ranges_save_one_zip_with_its_contents(browser, live_server, h):
    checked_rota(h)
    for name, extra in (('Every day', {}), ('Weekdays only', {'weekdays': [0, 1, 2, 3, 4]})):
        h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': name,
            'definition': {'planner': {'mode': 'week', 'range': 'week', 'week_start': 0, **extra}}})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        # What: two saved views, in the order picked; Range › Choose dates: two weeks.
        dialog.get_by_role('button', name=re.compile('^What:')).click()
        choices = page.locator('.picker')
        choices.get_by_role('option', name='Every day', exact=True).check()
        choices.get_by_role('option', name='Weekdays only', exact=True).check()
        choices.get_by_role('option', name='Current view', exact=True).uncheck()
        page.keyboard.press('Escape')
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dates(dialog, 'Dates', '2026-10-05', '2026-10-11')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 2', '2026-10-12', '2026-10-18')
        # A row per set (view × dates), each with every day asked for and those the view hides.
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(4)
        expect(sets.nth(0)).to_contain_text('Every day')
        expect(sets.nth(0)).to_contain_text('7 days')
        expect(sets.nth(2)).to_contain_text('Weekdays only')
        expect(sets.nth(2)).to_contain_text('5 of 7 days')
        expect(sets.nth(2)).to_contain_text('Saturdays and Sundays hidden by this view')
        expect(dialog.get_by_role('status')).to_contain_text('4 sets · 2 views × 2 date ranges')
        # The selected row is the one previewed.
        sets.nth(3).click()
        expect(sets.nth(3)).to_have_attribute('aria-selected', 'true')
        expect(preview.locator('.export-page').first).to_be_visible()
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save images (.zip)', exact=True).click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            names = bundle.namelist()
            assert names[0] == '00 Contents.csv'
            rows = list(csv.DictReader(io.StringIO(bundle.read(names[0]).decode('utf-8-sig'))))
            assert [r['File'] for r in rows] == names[1:]
            # A draft says so in its file's name and status, and in the ZIP's name.
            draft = any(r['Status'] == 'Draft, not published' for r in rows)
            assert download.value.suggested_filename.endswith('5–18 Oct 2026' + (' (includes draft)' if draft else '') + '.zip')
            for n, (name, row) in enumerate(zip(names[1:], rows), 1):
                assert name.startswith(f'{n:02d} {row["View"]} · ') and name.endswith('.png')
                assert name.endswith(' (draft, not published).png') == (row['Status'] == 'Draft, not published')
                assert bundle.read(name)[:8] == b'\x89PNG\r\n\x1a\n'
        # Every day of both weeks is accounted for in each view, in the order chosen; the weekend the view hides is said so.
        assert sorted({(r['View'], r['First day'], r['Last day'], r['Days not shown']) for r in rows}) == [
            ('Every day', '2026-10-05', '2026-10-11', ''), ('Every day', '2026-10-12', '2026-10-18', ''),
            ('Weekdays only', '2026-10-05', '2026-10-11', '2026-10-10 2026-10-11 hidden by the view'),
            ('Weekdays only', '2026-10-12', '2026-10-18', '2026-10-17 2026-10-18 hidden by the view')]
        assert [r['View'] for r in rows] == sorted((r['View'] for r in rows), key=['Every day', 'Weekdays only'].index)
        assert {r['Group'] for r in rows} == {''}
        expect(dialog).to_have_count(0)
    finally:
        context.close()


def group_rota(h):
    """A published week with two people on one duty, and a People view whose filter is those two."""
    a, b, _ = h.seed['people']
    h.publish(h.shift(h.workspace('Group export'), people=[a, b])['workspace'])
    h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': 'Pair group', 'definition': {
        'planner': {'mode': 'person', 'range': 'week', 'week_start': 0, 'filters': {'person_ids': [a, b]}}}})


def people_export(browser, live_server, role):
    """The People view of the published week, in Print or export as an image."""
    context, page = sign_in(browser, live_server, role)
    navigate(page, 'schedule/people/2026-10-04?edit=none'); settled(page)
    dialog, preview = open_export(page)
    dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
    return context, page, dialog, preview


def test_each_group_saves_one_zip_of_people_images_by_group(browser, live_server, h):
    group_rota(h)
    context, page, dialog, preview = people_export(browser, live_server, 'coordinator')
    try:
        dialog.get_by_role('radiogroup', name='Images for').get_by_role('radio', name='Each group', exact=True).click()
        save = dialog.get_by_role('button', name='Save images', exact=True)
        expect(dialog.get_by_role('status')).to_contain_text('Add a group or choose Everyone else.')
        expect(save).to_be_disabled()
        dialog.get_by_role('button', name=re.compile('^Add group')).click()
        page.locator('.picker').get_by_role('option', name=re.compile('^Pair group')).check()
        page.keyboard.press('Escape')
        dialog.get_by_role('checkbox', name='Everyone else', exact=True).check()
        groups = dialog.get_by_role('list', name='Groups', exact=True).get_by_role('listitem')
        expect(groups).to_have_count(1)
        expect(groups.first).to_contain_text('Pair group')
        expect(groups.first).to_contain_text('2 people')
        expect(dialog.get_by_role('status')).to_contain_text('Published schedule · 2 groups')
        expect(dialog.get_by_role('status')).not_to_contain_text('without leave')
        # One page at a time, by group: its members alone, rebuilt from what a group image may show.
        expect(dialog.get_by_label('Group and page', exact=True)).to_contain_text('Pair group · page 1 of')
        expect(preview.locator('.export-body .person-group')).to_have_count(2)
        expect(preview.locator('.export-body :is([data-session],[data-person],[data-row-person],.pg-open-row,.pg-bar,.pg-more)')).to_have_count(0)
        with page.expect_download() as download:
            save.click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            names = bundle.namelist()
            assert names[0] == '00 Contents.csv'
            rows = list(csv.DictReader(io.StringIO(bundle.read(names[0]).decode('utf-8-sig'))))
            assert [r['File'] for r in rows] == names[1:]
            assert list(dict.fromkeys(r['Group'] for r in rows)) == ['Pair group', 'Everyone else']
            assert {r['Status'] for r in rows} == {'Published'}
            for n, (name, row) in enumerate(zip(names[1:], rows), 1):
                assert name.startswith(f'{n:02d} {row["Group"]} · {row["View"]} · ')
                assert bundle.read(name)[:8] == b'\x89PNG\r\n\x1a\n'
        expect(dialog).to_have_count(0)
    finally:
        context.close()


# Leave is drawn for the roles the server gives colleagues' leave (coordinator or approver; an administrator holds
# coordinator). A team reader without them, staff on top included, reads only its own: the images say they are without leave.
@pytest.mark.parametrize('roles,offered,drawn', [(['staff'], False, False), (['admin'], True, True), (['admin', 'staff'], True, True),
                                                 (['programme_lead', 'staff'], True, False), (['auditor', 'staff'], True, False)])
def test_each_group_is_for_team_readers_and_says_when_leave_is_not_drawn(browser, live_server, h, roles, offered, drawn):
    group_rota(h)
    role = '_'.join(roles)
    if len(roles) > 1:
        identity(h, role, roles, h.seed['people'][0])
    context, page, dialog, _ = people_export(browser, live_server, role)
    try:
        images_for = dialog.get_by_role('radiogroup', name='Images for')
        if not offered:  # a staff reader sees their own and paired duties only: never a whole group
            expect(images_for).to_have_count(0)
            return
        images_for.get_by_role('radio', name='Each group', exact=True).click()
        dialog.get_by_role('checkbox', name='Everyone else', exact=True).check()
        status = dialog.get_by_role('status')
        expect(status).to_contain_text('Published schedule · 1 group')
        if drawn:
            expect(status).not_to_contain_text('without leave')
        else:
            expect(status).to_contain_text('without leave')
    finally:
        context.close()


# Whatever the department shows planners of leave, a group image says Away alone: never the type or the reason.
@pytest.mark.parametrize('mode', ['type', 'details'])
def test_group_images_draw_leave_as_away_alone_whatever_the_leave_display(browser, live_server, h, mode):
    group_rota(h)
    setting(h, mode)
    kind = next(t for t in h.get('admin', '/api/catalogues')['leave_types'] if t.get('counts_as_unavailable', True))
    reason = 'Synthetic leave note'
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave',
              'leave_type_id': kind['id'], 'start': '2026-10-04T14:00:00+02:00', 'end': '2026-10-04T20:00:00+02:00',
              'private_reason': reason})
    context, page, dialog, preview = people_export(browser, live_server, 'coordinator')
    try:
        dialog.get_by_role('radiogroup', name='Images for').get_by_role('radio', name='Each group', exact=True).click()
        dialog.get_by_role('checkbox', name='Everyone else', exact=True).check()
        expect(dialog.get_by_role('status')).not_to_contain_text('without leave')
        leave = preview.locator('.export-body .pg-cell.leave')
        expect(leave).to_have_count(1)
        expect(leave).to_have_attribute('aria-label', 'Away')
        labels = preview.locator('[aria-label]').evaluate_all('els => els.map(e => e.getAttribute("aria-label"))')
        for word in (kind['name'], reason):
            expect(preview).not_to_contain_text(word)
            assert not [x for x in labels if word in x]
    finally:
        context.close()


# One draw per set when pages do not break by week or month (CSV always, images with Page break None): a set longer than
# one read of the sessions is read in pieces within the limit, and saved.
@pytest.mark.parametrize('format_label,save,page_break', [('Data (CSV)', 'Save CSV (.zip)', None), ('Image (PNG)', 'Save images (.zip)', 'none')])
def test_a_set_longer_than_one_read_is_read_in_pieces_and_saved(browser, live_server, h, format_label, save, page_break):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    reads = sessions_reads(page)
    try:
        navigate(page, 'planner'); settled(page)
        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name=format_label, exact=True).click()
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dates(dialog, 'Dates', '2026-10-05', '2026-10-11')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 2', '2026-10-05', '2027-02-01')  # 120 days, more than one read of the sessions
        if page_break:
            dialog.get_by_label('Page break', exact=True).select_option(page_break)
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(2)
        expect(sets.nth(1)).to_contain_text('120 days')
        with page.expect_download() as download:
            dialog.get_by_role('button', name=save, exact=True).click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            rows = list(csv.DictReader(io.StringIO(bundle.read('00 Contents.csv').decode('utf-8-sig'))))
        assert {(r['First day'], r['Last day']) for r in rows} == {('2026-10-05', '2026-10-11'), ('2026-10-05', '2027-02-01')}
        cut = later('2026-10-05', s.SCHEDULE_SESSIONS_MAX_DAYS)
        assert {('2026-10-05', cut), (cut, '2027-02-02')} <= set(reads)
        within_one_read(reads)
        expect(dialog).to_have_count(0)
    finally:
        context.close()


# A set whose read fails (here the second piece of the long set, with no connection, in every draw of it, Save's too):
# nothing is saved, the set is Not drawn and says why, and Save waits for a set that can be drawn.
@pytest.mark.parametrize('format_label,save,page_break', [('Data (CSV)', 'Save CSV (.zip)', None), ('Image (PNG)', 'Save images (.zip)', 'none')])
def test_a_set_whose_read_fails_is_not_drawn_and_nothing_is_saved(browser, live_server, h, format_label, save, page_break):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    downloads = []
    page.on('download', lambda download: downloads.append(download))
    try:
        navigate(page, 'planner'); settled(page)
        dialog, _ = open_export(page)
        cut = later('2026-10-05', s.SCHEDULE_SESSIONS_MAX_DAYS)
        page.route(re.compile(rf'/api/schedule/sessions\?start={cut}&'), lambda route: route.abort())
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name=format_label, exact=True).click()
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dates(dialog, 'Dates', '2026-10-05', '2026-10-11')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 2', '2026-10-05', '2027-02-01')  # 120 days: two reads of the sessions
        if page_break:
            dialog.get_by_label('Page break', exact=True).select_option(page_break)
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(2)
        expect(sets.nth(1)).to_contain_text('120 days')
        sets.nth(0).click()
        expect(dialog.get_by_role('button', name=save, exact=True)).to_be_enabled()
        dialog.get_by_role('button', name=save, exact=True).click()
        expect(dialog.get_by_role('status')).to_contain_text('Nothing saved · set 2 of 2 could not be drawn')
        expect(sets.nth(0)).to_contain_text('Ready')
        expect(sets.nth(1)).to_contain_text('Not drawn')
        expect(sets.nth(1)).to_contain_text('Couldn’t load the published sessions')
        # The preview of that set says the same, and Save waits for a set that can be drawn.
        expect(dialog.get_by_role('img', name='Preview of the pages', exact=True)).to_contain_text('Couldn’t load the published sessions')
        expect(dialog.get_by_role('button', name=save, exact=True)).to_be_disabled()
        assert downloads == []
    finally:
        context.close()


# This rota is the rota's own days, not from its week start: here the longest rota (93 days) from a Wednesday, more
# than one read of the sessions, read in pieces and saved.
def test_this_rota_is_its_own_days_read_in_pieces(browser, live_server, h):
    typ = clinic(h)
    w = h.workspace('Long rota', '2026-10-07', '2027-01-08')
    for day, person in (('2026-10-07', 0), ('2027-01-07', 1)):
        w = h.shift(w, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[h.seed['people'][person]], typ=typ)['workspace']
    h.lifecycle(w, 'validate')
    context, page = sign_in(browser, live_server, 'coordinator')
    reads = sessions_reads(page)
    try:
        navigate(page, 'planner'); settled(page)
        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Data (CSV)', exact=True).click()
        dialog.get_by_label('Range', exact=True).select_option('rota')
        expect(dialog.get_by_role('status')).to_contain_text(re.compile(r'\d+ rows? · columns as in the List'))
        cut = later('2026-10-07', s.SCHEDULE_SESSIONS_MAX_DAYS)
        assert {('2026-10-07', cut), (cut, '2027-01-08')} <= set(reads)
        within_one_read(reads)
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        assert download.value.suggested_filename.endswith('.csv')
    finally:
        context.close()


# A failed read inside an export draw (here the rota's own read, with no connection) fails the set with that read's
# words: never the page kept on screen, the failure note or a programming error.
def test_a_draw_whose_rota_read_fails_says_why_and_cannot_be_saved(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    downloads = []
    page.on('download', lambda download: downloads.append(download))
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        page.route(re.compile(r'/api/workspaces/[^/?]+\?view=schedule'), lambda route: route.abort())
        # CSV draws the List, which reads the rota whole again.
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Data (CSV)', exact=True).click()
        expect(preview).to_contain_text('Couldn’t load the schedule')
        expect(dialog.get_by_role('button', name='Save CSV', exact=True)).to_be_disabled()
        assert downloads == []
    finally:
        context.close()


def test_choosing_adding_and_removing_dates_are_settings_so_escape_closes(browser, live_server, h):
    # Range, Add dates and Remove these dates redraw the settings; none of them is an unsaved edit.
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        expect(dialog.get_by_role('group', name='Dates 2', exact=True)).to_have_count(1)
        dialog.get_by_role('button', name='Remove these dates').last.click()
        expect(dialog.get_by_role('group', name='Dates', exact=True)).to_have_count(1)
        dialog.get_by_label('Range', exact=True).select_option('week')
        expect(dialog.get_by_role('group', name='Dates', exact=True)).to_have_count(0)
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        expect(page.get_by_text('Not saved.')).to_have_count(0)
    finally:
        context.close()


def test_picking_another_set_while_one_draws_shows_the_set_picked(browser, live_server, h):
    # Issue 2242: a set of two weekly pages still drawing when another set is picked stops before its next page,
    # so its redraw never replaces the picked set's (which then copied no view).
    checked_rota(h)
    for name, extra in (('Every day', {}), ('Weekdays only', {'weekdays': [0, 1, 2, 3, 4]})):
        h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': name,
            'definition': {'planner': {'mode': 'week', 'range': 'week', 'week_start': 0, **extra}}})
    held, hold = [], [True]

    def release(match=lambda url: True):
        for route in [r for r in held if match(r.request.url)]:
            held.remove(route)
            route.continue_()
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        dialog.get_by_role('button', name=re.compile('^What:')).click()
        choices = page.locator('.picker')
        choices.get_by_role('option', name='Every day', exact=True).check()
        choices.get_by_role('option', name='Weekdays only', exact=True).check()
        choices.get_by_role('option', name='Current view', exact=True).uncheck()
        page.keyboard.press('Escape')
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dialog.get_by_label('Page break', exact=True).select_option(label='Each week')

        def dates(label, first, last):
            group = dialog.get_by_role('group', name=label, exact=True)
            for field, day in (('First day', first), ('Last day', last)):
                group.get_by_label(field, exact=True).fill(day)
                group.get_by_label(field, exact=True).press('Tab')
        dates('Dates', '2026-10-05', '2026-10-18')
        expect(preview.locator('.export-page').first).to_be_visible()
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates('Dates 2', '2026-10-19', '2026-10-25')
        # Sets: Every day × each dates, then Weekdays only × each dates; the first is the one drawn so far.
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(4)
        expect(preview.locator('.export-page').first).to_be_visible()
        # Weekdays only, 5-18 Oct: its first week waits for its sessions while Weekdays only, 19-25 Oct, is picked.
        page.route(re.compile(r'/api/schedule/sessions\?'), lambda route: held.append(route) if hold[0] else route.continue_())
        older = re.compile(r'/api/schedule/sessions\?start=2026-10-05&end=2026-10-10(&|$)')
        with page.expect_request(older):
            sets.nth(2).click()
        sets.nth(3).click()
        expect(sets.nth(3)).to_have_attribute('aria-selected', 'true')
        # The older set's read answers first, as in the failure; only then are the other reads let through.
        with page.expect_response(older):
            release(older.search)
        hold[0] = False
        release()
        # The Schedule behind the dialog ends on the picked set's week, and its page is previewed.
        expect(page.get_by_role('group', name='Schedule', exact=True)).to_contain_text(re.compile(r'Mon 19 Oct\W+Fri 23 Oct'))
        expect(preview.locator('.export-page').first).to_be_visible()
        expect(preview.locator('.export-wait')).to_have_count(0)
    finally:
        hold[0] = False
        release()
        context.close()


def test_a_phone_export_names_everyone_on_my_duties(browser, live_server, h):
    trainee, supervisor, coordinator = h.seed['people']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['coordinator']).person_id = coordinator
    workspace = paired(h, h.workspace())
    duty, = h.detail(workspace)['shifts']
    publication = h.publish(workspace)['publication_id']
    window = '/api/schedule/sessions?start=2026-10-04&end=2026-10-11'
    team_schedule = h.get('coordinator', window)
    people = team_schedule['people']

    for role, viewer, permitted in (('coordinator', coordinator, {trainee, supervisor, coordinator}),
                                    ('staff', trainee, {trainee, supervisor})):
        assert h.get(role, '/api/me')['person_id'] == viewer
        schedule = team_schedule if role == 'coordinator' else h.get(role, window)
        published = next(row for row in schedule['shifts'] if row['id'] == duty['id'])
        assert published['publication_id'] == publication
        assert {p['person_id'] for p in published['participants']} == permitted

        context, page = sign_in(browser, live_server, role, {'width': 390, 'height': 844}, phone_notice=True)
        try:
            navigate(page, 'schedule/week/2026-10-04')
            item = page.locator(f'#schedule-view .ag-item[data-session="{duty["id"]}"]')
            expect(item).to_be_visible()
            expect(item).not_to_contain_text(people[viewer]['display_name'])
            if role == 'staff':
                expect(item.locator('.ag-teams')).to_contain_text(people[supervisor]['display_name'])
                expect(item.locator('.team-box')).to_contain_text('You')
            expect(page.get_by_role('button', name='Schedule tools', exact=True)).to_be_visible()
            dialog, preview = open_export(page)
            # Paper may strip the session id from the row, but keeps its duty name and time.
            row = preview.locator('.export-body .ag-item').filter(
                has=page.get_by_text('08:00–12:00', exact=True), has_text=duty['type_snapshot']['name'])
            expect(row).to_be_visible()
            names = row.locator('[data-part="people"], .ag-teams .pchip-name')
            for person_id in sorted(permitted):
                expect(names.filter(has_text=schedule['people'][person_id]['display_name'])).to_be_visible()
            expect(row).not_to_contain_text(re.compile(r'\bYou\b'))
            for person_id in sorted(people.keys() - permitted):
                expect(preview).not_to_contain_text(people[person_id]['display_name'])
            dialog.get_by_role('button', name='Cancel', exact=True).click()
        finally:
            context.close()


def test_bundle_serializes_in_flight_preview_and_defers_late_presets(browser, live_server, h):
    # Scenario (a) + late preset read: a set change during an in-flight preview draw before Save never lets
    # the preview overlap the bundle draws, and a late saved-preset read landing mid-save never rebuilds the form.
    typ = clinic(h)
    a, b, _ = h.seed['people']
    w = h.workspace('Two week export', '2026-10-04', '2026-10-18')
    w = h.shift(w, '2026-10-05T08:00:00+03:00', '2026-10-05T12:00:00+03:00', people=[a], typ=typ)['workspace']
    w = h.shift(w, '2026-10-12T08:00:00+03:00', '2026-10-12T12:00:00+03:00', people=[b], typ=typ)['workspace']
    h.publish(w)
    preset_view = h.command('coordinator', 'table_view.create', {'table_key': 'schedule_print', 'name': 'Wide margins',
        'definition': {'print': {'format': 'print', 'margins': 'wide', 'orientation': 'portrait'}}})['view']
    h.command('coordinator', 'table_view.set_default', {'table_key': 'schedule_print', 'scope': 'personal',
        'view_id': preset_view['id'], 'clear': False})
    held_presets, hold_presets = [], [True]
    held_sessions, hold_sessions = [], [False]

    def release(bucket):
        for route in list(bucket):
            bucket.remove(route)
            route.continue_()

    context, page = sign_in(browser, live_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda err: errors.append(str(err)))
    try:
        navigate(page, 'schedule/week/2026-10-04?edit=none'); settled(page)
        page.route(re.compile(r'/api/table-views\?table=schedule_print'),
                   lambda route: held_presets.append(route) if hold_presets[0] else route.continue_())
        dialog, preview = open_export(page)
        # First saved-preset read is still in flight while the user switches to a two-week image bundle.
        assert len(held_presets) >= 1
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dates(dialog, 'Dates', '2026-10-04', '2026-10-10')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 2', '2026-10-11', '2026-10-17')
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(2)
        expect(preview.locator('.export-head').first).to_contain_text('4 Oct')
        # Record the rendered page header text for each PNG rendered off-screen during Save.
        page.evaluate('''() => {
            window.__renderedHeads = [];
            const origAppend = document.body.append.bind(document.body);
            document.body.append = function(...nodes) {
                for (const n of nodes) {
                    if (n instanceof HTMLElement && n.classList.contains('export-offscreen')) {
                        const head = n.querySelector('.export-head');
                        if (head && n.querySelector('.export-doc')) window.__renderedHeads.push(head.textContent || '');
                    }
                }
                return origAppend(...nodes);
            };
        }''')
        week2 = re.compile(r'/api/schedule/sessions\?start=2026-10-11&')
        page.route(week2, lambda route: held_sessions.append(route) if hold_sessions[0] else route.continue_())
        hold_sessions[0] = True
        with page.expect_request(week2):
            sets.nth(1).click()
        # Switch back to set 1 while set 2's preview draw is still in flight, then press Save.
        sets.nth(0).click()
        save = dialog.get_by_role('button', name='Save images (.zip)', exact=True)
        expect(save).to_be_enabled()
        save.click()
        expect(dialog.get_by_label('Range', exact=True)).to_be_disabled()
        # Release the first saved-preset read mid-save: it must not rebuild the form or mutate sets.
        hold_presets[0] = False
        with page.expect_response(re.compile(r'/api/table-views\?table=schedule_print')):
            release(held_presets)
        expect(dialog.get_by_label('Range', exact=True)).to_be_disabled()
        expect(sets).to_have_count(2)
        # Release the held preview draw so the serialized bundle completes and downloads.
        hold_sessions[0] = False
        with page.expect_download() as download:
            release(held_sessions)
        with zipfile.ZipFile(download.value.path()) as bundle:
            names = bundle.namelist()
            assert names[0] == '00 Contents.csv'
            rows = list(csv.DictReader(io.StringIO(bundle.read(names[0]).decode('utf-8-sig'))))
            assert [(r['First day'], r['Last day']) for r in rows] == [('2026-10-04', '2026-10-10'), ('2026-10-11', '2026-10-17')]
            for name in names[1:]:
                assert bundle.read(name)[:8] == b'\x89PNG\r\n\x1a\n'
        heads = page.evaluate('() => window.__renderedHeads')
        assert len(heads) == 2
        assert '4 Oct' in heads[0] and '11 Oct' not in heads[0]
        assert '11 Oct' in heads[1] and '4 Oct' not in heads[1]
        expect(dialog).to_have_count(0)
        assert errors == []
    finally:
        hold_presets[0] = False
        hold_sessions[0] = False
        release(held_presets)
        release(held_sessions)
        context.close()


def test_export_dialog_serializes_host_draws_when_set_changes_before_save(browser, live_server, h):
    # Direct shared-host proof for scenario (a): a stateful host mutated across awaits never sees overlapping
    # draw calls when the user switches sets during an in-flight preview draw and presses Save.
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda err: errors.append(str(err)))
    try:
        navigate(page, 'schedule/week/2026-10-05?edit=none'); settled(page)
        page.evaluate('''async () => {
            const {exportDialog} = await window.importBundle('schedule_export.js');
            const {session} = await window.importBundle('print_presets.js');
            const {el} = await window.importBundle('dom.js');
            session.last = null;
            const hostState = {range: ''};
            const probe = window.__hostProbe = {
                active: 0, maxActive: 0, draws: 0, log: [], pending: [], rendered: []
            };
            const origAppend = document.body.append.bind(document.body);
            document.body.append = function(...nodes) {
                for (const n of nodes) {
                    if (n instanceof HTMLElement && n.classList.contains('export-offscreen') && n.querySelector('.export-doc')) {
                        const marker = n.querySelector('[data-marker]');
                        if (marker) probe.rendered.push(marker.getAttribute('data-marker'));
                    }
                }
                return origAppend(...nodes);
            };
            exportDialog({
                views: [],
                days: ['2026-10-05', '2026-10-11'],
                rota: false,
                canShare: false,
                restore: () => {},
                draw: o => {
                    const id = ++probe.draws;
                    const tag = `${o.from || 'view'}..${o.to || 'view'}`;
                    probe.active++;
                    probe.maxActive = Math.max(probe.maxActive, probe.active);
                    probe.log.push(`start:${id}:${tag}`);
                    hostState.range = tag;
                    return new Promise(resolve => {
                        const finish = () => {
                            const captured = hostState.range;
                            probe.log.push(`end:${id}:${captured}`);
                            probe.active--;
                            const view = el('div', {class: 'wk-grid'}, el('div', {class: 'wk-row', 'data-marker': captured}, captured));
                            const asked = o.from && o.to ? [o.from, o.to] : ['2026-10-05', '2026-10-11'];
                            resolve([{title: 'Week', period: captured, department: 'Department', status: 'Published',
                                draft: false, by: 'Coordinator', filters: [], view, days: {asked, shown: asked}}]);
                        };
                        probe.pending.push(finish);
                    });
                }
            });
        }''')
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        page.wait_for_function('() => window.__hostProbe.pending.length === 1')
        page.evaluate('() => window.__hostProbe.pending.shift()()')
        expect(dialog.locator('.export-page').first).to_be_visible()
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dates(dialog, 'Dates', '2026-10-05', '2026-10-11')
        page.wait_for_function('() => window.__hostProbe.pending.length === 1')
        page.evaluate('() => window.__hostProbe.pending.shift()()')
        expect(dialog.locator('.export-page').first).to_be_visible()
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 2', '2026-10-12', '2026-10-18')
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(2)
        # Click set 2: its preview draw starts and stays held in flight.
        sets.nth(1).click()
        page.wait_for_function('() => window.__hostProbe.pending.length === 1')
        # Switch back to set 1 (already cached) and press Save while set 2's preview draw is still in flight.
        sets.nth(0).click()
        save = dialog.get_by_role('button', name='Save images (.zip)', exact=True)
        expect(save).to_be_enabled()
        save.click()
        # Bundle must NOT have started a concurrent host.draw while set 2's preview draw is still active.
        assert page.evaluate('() => ({active: window.__hostProbe.active, maxActive: window.__hostProbe.maxActive, pending: window.__hostProbe.pending.length})') == {
            'active': 1, 'maxActive': 1, 'pending': 1}
        # Release set 2's in-flight preview draw; only then does bundle set 1 draw start.
        page.evaluate('() => window.__hostProbe.pending.shift()()')
        page.wait_for_function('() => window.__hostProbe.pending.length === 1')
        page.evaluate('() => window.__hostProbe.pending.shift()()')
        page.wait_for_function('() => window.__hostProbe.pending.length === 1')
        with page.expect_download() as download:
            page.evaluate('() => window.__hostProbe.pending.shift()()')
        with zipfile.ZipFile(download.value.path()) as bundle:
            rows = list(csv.DictReader(io.StringIO(bundle.read('00 Contents.csv').decode('utf-8-sig'))))
            assert [(r['First day'], r['Last day']) for r in rows] == [('2026-10-05', '2026-10-11'), ('2026-10-12', '2026-10-18')]
        probe = page.evaluate('() => ({maxActive: window.__hostProbe.maxActive, log: window.__hostProbe.log, rendered: window.__hostProbe.rendered})')
        assert probe['maxActive'] == 1
        assert [entry.split(':')[0] for entry in probe['log']] == ['start', 'end'] * (len(probe['log']) // 2)
        assert probe['rendered'] == ['2026-10-05..2026-10-11', '2026-10-12..2026-10-18']
        expect(dialog).to_have_count(0)
        assert errors == []
    finally:
        context.close()


def test_preview_triggered_during_bundle_redraws_cleanly_after_bundle_finishes(browser, live_server, h):
    # Scenario (b): a preview triggered during an active bundle export (and a late preset read) is held until
    # the bundle finishes without overlapping it, then redraws cleanly once the bundle is idle.
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda err: errors.append(str(err)))
    try:
        navigate(page, 'schedule/week/2026-10-05?edit=none'); settled(page)
        page.evaluate('''async () => {
            const {exportDialog} = await window.importBundle('schedule_export.js');
            const {session} = await window.importBundle('print_presets.js');
            const {el} = await window.importBundle('dom.js');
            session.last = null;
            const probe = window.__bundlePreview = {
                active: 0, maxActive: 0, draws: 0, log: [], pending: [], triggerPreview: null, label: 'Initial', emptyNext: false
            };
            const peopleGrid = label => el('div', {class: 'people-grid'},
                el('div', {class: 'pg-row pg-head', role: 'row'},
                    el('div', {class: 'pg-name', role: 'columnheader'}, '1 person'),
                    el('div', {class: 'pg-day', role: 'columnheader', 'aria-label': 'Mon 5 Oct'}, el('span', {}, 'Mon 5'))),
                el('div', {class: 'pg-row person-group', role: 'row', 'data-row-person': 'p1'},
                    el('div', {class: 'pg-name', role: 'rowheader'}, el('strong', {}, label), el('small', {}, 'P1')),
                    el('div', {class: 'pg-cell', role: 'gridcell', 'data-day': '2026-10-05'})));
            exportDialog({
                views: [],
                days: ['2026-10-05', '2026-10-11'],
                rota: false,
                canShare: false,
                restore: () => {},
                groups: {views: [{id: 'g1', name: 'Cohort one', filtered: true}], people: () => true, leave: false},
                adjust: (_panel, _close, changed) => { probe.triggerPreview = changed; },
                draw: () => {
                    const id = ++probe.draws;
                    probe.active++;
                    probe.maxActive = Math.max(probe.maxActive, probe.active);
                    probe.log.push(`start:${id}:${probe.label}`);
                    return new Promise(resolve => {
                        probe.pending.push(() => {
                            const hasMember = !probe.emptyNext;
                            probe.emptyNext = false;
                            const members = hasMember ? new Set(['p1']) : new Set();
                            const group = {everyone: new Set(members), of: () => ({members, keeps: () => true})};
                            probe.log.push(`end:${id}:${probe.label}`);
                            probe.active--;
                            resolve([{title: 'People', period: '5–11 Oct 2026', department: 'Department', status: 'Published',
                                draft: false, by: 'Coordinator', filters: [], view: el('div', {}, peopleGrid(probe.label)),
                                days: {asked: ['2026-10-05'], shown: ['2026-10-05']}, group}]);
                        });
                    });
                }
            });
        }''')
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        # Initial preview draw #1.
        page.wait_for_function('() => window.__bundlePreview.pending.length === 1')
        page.evaluate('() => window.__bundlePreview.pending.shift()()')
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        dialog.get_by_role('radiogroup', name='Images for').get_by_role('radio', name='Each group', exact=True).click()
        dialog.get_by_role('checkbox', name='Everyone else', exact=True).check()
        page.wait_for_function('() => window.__bundlePreview.pending.length === 1')
        page.evaluate('() => window.__bundlePreview.pending.shift()()')
        expect(dialog.get_by_role('button', name='Save images', exact=True)).to_be_enabled()
        # Capture the adjust changed callback via Adjust what shows… popover, then close the popover.
        dialog.get_by_role('button', name='Adjust what shows…', exact=True).click()
        page.wait_for_function('() => typeof window.__bundlePreview.triggerPreview === "function"')
        page.keyboard.press('Escape')
        # Start bundle save: bundle draw finds no one so it completes cleanly without closing the dialog.
        page.evaluate('() => { window.__bundlePreview.emptyNext = true; }')
        dialog.get_by_role('button', name='Save images', exact=True).click()
        page.wait_for_function('() => window.__bundlePreview.pending.length === 1')
        # Trigger a preview redraw mid-bundle; it must NOT overlap the active bundle draw.
        page.evaluate('''() => {
            window.__bundlePreview.label = 'Updated after bundle';
            window.__bundlePreview.triggerPreview();
        }''')
        assert page.evaluate('() => ({active: window.__bundlePreview.active, maxActive: window.__bundlePreview.maxActive, pending: window.__bundlePreview.pending.length})') == {
            'active': 1, 'maxActive': 1, 'pending': 1}
        # Finish the bundle draw: bundle finishes cleanly (nobody in group -> dialog stays open),
        # and the held preview redraws cleanly AFTER the bundle finishes.
        page.evaluate('() => window.__bundlePreview.pending.shift()()')
        page.wait_for_function('() => window.__bundlePreview.pending.length === 1')
        page.evaluate('() => window.__bundlePreview.pending.shift()()')
        expect(dialog.get_by_role('img', name='Preview of the pages', exact=True)).to_contain_text('Updated after bundle')
        probe = page.evaluate('() => ({maxActive: window.__bundlePreview.maxActive, log: window.__bundlePreview.log})')
        assert probe['maxActive'] == 1
        assert [entry.split(':')[0] for entry in probe['log']] == ['start', 'end'] * (len(probe['log']) // 2)
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)
        assert errors == []
    finally:
        context.close()


@pytest.mark.parametrize('exit_path', ['cancel', 'escape'])
def test_closing_export_dialog_mid_bundle_stops_remaining_sets_and_restores_schedule(browser, live_server, h, exit_path):
    # Scenario (c): closing the export dialog mid-bundle stops remaining sets cleanly, restores the Schedule
    # behind the dialog, leaks no offscreen nodes or rejections, and allows reopening export cleanly.
    checked_rota(h)
    held, hold = [], [False]
    requested_spans = []

    def release():
        for route in list(held):
            held.remove(route)
            route.continue_()

    context, page = sign_in(browser, live_server, 'coordinator')
    downloads, errors = [], []
    page.on('download', lambda d: downloads.append(d))
    page.on('pageerror', lambda err: errors.append(str(err)))
    try:
        navigate(page, 'schedule/week/2026-10-04'); settled(page)
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', 'Week view')
        expect(page.get_by_role('group', name='Schedule', exact=True)).to_contain_text('Oct')
        dialog, preview = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dates(dialog, 'Dates', '2026-10-04', '2026-10-10')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 2', '2026-10-11', '2026-10-17')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 3', '2026-10-18', '2026-10-24')
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(3)
        expect(preview.locator('.export-page').first).to_be_visible()

        def handle_sessions(route):
            q = parse_qs(urlparse(route.request.url).query)
            requested_spans.append((q['start'][0], q['end'][0]))
            if hold[0] and q['start'][0] == '2026-10-11':
                held.append(route)
            else:
                route.continue_()

        page.route(re.compile(r'/api/schedule/sessions\?'), handle_sessions)
        hold[0] = True
        with page.expect_request(re.compile(r'/api/schedule/sessions\?start=2026-10-11&')):
            dialog.get_by_role('button', name='Save images (.zip)', exact=True).click()
        # Close dialog mid-bundle while set 2 of 3 is in flight.
        if exit_path == 'cancel':
            dialog.get_by_role('button', name='Cancel', exact=True).click()
        else:
            page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        hold[0] = False
        release()
        # Schedule is restored cleanly, set 3 was never requested, and no download or error occurred.
        expect(page.locator('#schedule-view')).to_have_attribute('aria-label', 'Week view')
        expect(page.get_by_role('group', name='Schedule', exact=True)).to_contain_text(re.compile(r'Mon 5 Oct|Sun 4 Oct'))
        assert not any(start == '2026-10-18' for start, _ in requested_spans)
        assert downloads == []
        assert errors == []
        expect(page.locator('.export-offscreen')).to_have_count(0)
        # Re-opening export works cleanly with no stuck busy state.
        dialog, preview = open_export(page)
        expect(dialog.get_by_role('button', name='Save images (.zip)', exact=True)).to_be_enabled()
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)
    finally:
        hold[0] = False
        release()
        context.close()


def test_set_draw_error_surfaces_releases_queue_and_recovers(browser, live_server, h):
    # Scenario (d): a set draw that throws surfaces the error, releases the draw queue/mutex,
    # unlocks controls, and allows subsequent previews and bundle saves to succeed.
    checked_rota(h)
    fail_second = [True]
    context, page = sign_in(browser, live_server, 'coordinator')
    downloads, errors = [], []
    page.on('download', lambda d: downloads.append(d))
    page.on('pageerror', lambda err: errors.append(str(err)))
    try:
        navigate(page, 'schedule/week/2026-10-04'); settled(page)
        dialog, preview = open_export(page)
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        dialog.get_by_label('Range', exact=True).select_option('dates')
        dates(dialog, 'Dates', '2026-10-04', '2026-10-10')
        dialog.get_by_role('button', name='Add dates', exact=True).click()
        dates(dialog, 'Dates 2', '2026-10-11', '2026-10-17')
        sets = dialog.get_by_role('listbox', name='Sets', exact=True).get_by_role('option')
        expect(sets).to_have_count(2)
        expect(preview.locator('.export-page').first).to_be_visible()
        page.route(re.compile(r'/api/schedule/sessions\?start=2026-10-11&'),
                   lambda route: route.abort() if fail_second[0] else route.continue_())
        save = dialog.get_by_role('button', name='Save images (.zip)', exact=True)
        expect(save).to_be_enabled()
        save.click()
        expect(dialog.get_by_role('status')).to_contain_text('Nothing saved · set 2 of 2 could not be drawn')
        expect(sets.nth(0)).to_contain_text('Ready')
        expect(sets.nth(1)).to_contain_text('Not drawn')
        expect(preview).to_contain_text('Couldn’t load the published sessions')
        expect(dialog.get_by_label('Range', exact=True)).to_be_enabled()
        expect(save).to_be_disabled()
        assert downloads == []
        assert errors == []
        # Clear the failure: subsequent preview draws and a retry bundle save must succeed cleanly.
        fail_second[0] = False
        sets.nth(0).click()
        expect(preview.locator('.export-page').first).to_be_visible()
        expect(save).to_be_enabled()
        sets.nth(1).click()
        expect(preview.locator('.export-head').first).to_contain_text('11 Oct')
        expect(sets.nth(1)).not_to_contain_text('Not drawn')
        expect(save).to_be_enabled()
        with page.expect_download() as download:
            save.click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            rows = list(csv.DictReader(io.StringIO(bundle.read('00 Contents.csv').decode('utf-8-sig'))))
            assert [(r['First day'], r['Last day']) for r in rows] == [('2026-10-04', '2026-10-10'), ('2026-10-11', '2026-10-17')]
        expect(dialog).to_have_count(0)
        assert errors == []
    finally:
        fail_second[0] = False
        context.close()


def test_fit_width_never_falsely_warns_on_wide_people_export(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'schedule/people/2026-10-04?edit=none'); settled(page)
        dialog, preview = open_export(page)
        # Full month in People × Days is >2,000 px wide at zoom=1 and must scale down sharply under Fit width.
        dialog.get_by_label('Range', exact=True).select_option('month')
        expect(preview.locator('.export-page').first).to_be_visible()
        status = dialog.get_by_role('status')
        for scale in ('fit_width', 'fit_page'):
            dialog.get_by_label('Scale', exact=True).select_option(scale)
            for orientation in ('landscape', 'portrait'):
                dialog.get_by_label('Orientation', exact=True).select_option(orientation)
                expect(status).to_contain_text(f'A4 {orientation}')
                expect(status).not_to_contain_text('choose Fit width')
                expect(status).not_to_contain_text('wider than the page')
        # Actual size on A4 portrait genuinely overflows and rightly advises Fit width; returning to Fit width clears it.
        dialog.get_by_label('Scale', exact=True).select_option('actual')
        expect(status).to_contain_text('wider than the page: choose Fit width')
        dialog.get_by_label('Scale', exact=True).select_option('fit_width')
        expect(status).not_to_contain_text('wider than the page')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()
