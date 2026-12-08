"""Issue 2252: a place's or service's short code on paper, in images and in spreadsheets. Each printed page and image
explains only the codes it draws, each beside its name; a group image keeps its own; a People spreadsheet cell says the
names, never the codes; a code another active record holds is refused in its form with the server's words. Synthetic
records only."""
import csv
import io
import re
import zipfile
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, pick_view  # noqa: F401
from .test_browser_qa_planner import settled
from .test_browser_export_tag_replacement import tag_people
from .test_browser_export_display import format_as
from .test_browser_schedule_export import open_export

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
# Row A's service and place, then row B's: codes, and full names holding none of them (one with a comma, for quoting).
A = {'service': ('ZA1', 'Fictional Alpha Service'), 'location': ('ZL1', 'Fictional Clinic, North')}
B = {'service': ('ZA2', 'Fictional Beta Service'), 'location': ('ZL2', 'Fictional Clinic South')}
PROPS = [{'key': 'code', 'on': True, 'form': 'chip'}, {'key': 'time', 'on': False, 'form': 'text'},
         {'key': 'service', 'on': True, 'form': 'text'}, {'key': 'location', 'on': True, 'form': 'text'}]
# Per page: the place and service words its body draws, and its key's entries as [symbol, words].
PAGES = '''ps=>ps.map(p=>[[...p.querySelectorAll('.export-body :is([data-part=service],[data-part=location])')].map(n=>n.textContent),
  [...p.querySelectorAll('.export-key li[data-lg-entry]')].map(l=>[l.firstElementChild?.textContent||'',l.querySelector('.lg-words')?.textContent||''])])'''
# Every page each saved image is drawn from (pagePng's offscreen copy of the document), as PAGES reads them.
SAVED = '''()=>{window.saved=[];new MutationObserver(ms=>{for(const m of ms)for(const n of m.addedNodes)
  if(n instanceof HTMLElement&&n.isConnected&&n.matches('.export-offscreen.export-png')&&n.querySelector('.export-doc'))
    window.saved.push((PAGES)([...n.querySelectorAll('.export-doc>.export-page')]));}).observe(document.body,{childList:true});}'''.replace('PAGES', PAGES)


def coded(h, kind, index, code, name):
    catalogue = kind + 's'
    row = next(r for r in h.get('admin', '/api/catalogues')[catalogue] if r['id'] == h.seed[catalogue][index])
    value = {'name': name, 'starts_on': '2020-01-01', 'active': True, 'short_code': code}
    if kind == 'location':
        value['location_type_id'] = row['location_type_id']
    h.configure(catalogue, value, row['id'], row['revision'])


def coded_week(h):
    """Published: person A on 4 and 6 Oct at A's service and place, person B on 5 Oct at B's, codes set before the rota
    is made; A carries a tag, so a People view grouped by tag puts the two on separate pages of one week. Views: both
    people, and each person alone (the groups of Each group)."""
    a, b, _ = h.seed['people']
    for index, row in enumerate((A, B)):
        for kind, (code, name) in row.items():
            coded(h, kind, index, code, name)
    tag_people(h, [a])
    w = h.workspace('Fictional coded week')
    for person, day, index in ((a, '04', 0), (b, '05', 1), (a, '06', 0)):
        w = h.shift(w, f'2026-10-{day}T08:00:00+03:00', f'2026-10-{day}T12:00:00+03:00', people=[person],
                    service=index, location=index)['workspace']
    h.publish(w)
    # Views store weekdays from Monday (0); 6 starts the week on Sunday 4 Oct, so the three duties share one week.
    view = {'mode': 'person', 'range': 'week', 'week_start': 6, 'group_by': 'tag', 'properties': PROPS}
    for name, people in (('Fictional coded people', [a, b]), ('Fictional coded A', [a]), ('Fictional coded B', [b])):
        h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': name,
                                                      'definition': {'planner': {**view, 'filters': {'person_ids': people}}}})


def coded_people(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    navigate(page, 'schedule/people/2026-10-04?edit=none'); settled(page)
    pick_view(page, 'Fictional coded people'); settled(page)
    expect(page.locator('#schedule-view .pg-chip [data-part=service]', has_text='ZA1').first).to_be_visible()
    expect(page.locator('#schedule-view .pg-chip [data-part=location]', has_text='ZL2').first).to_be_visible()
    return context, page


def keyed(pages):
    """Each page drawing a row's codes lists each of them once, beside its full name, and none of the other row's.
    Returns the service codes drawn."""
    seen = set()
    for body, pairs in pages:
        for row, other in ((A, B), (B, A)):
            if row['service'][0] not in body:
                continue
            seen.add(row['service'][0])
            for code, name in row.values():
                assert code in body and pairs.count([code, name]) == 1, (body, pairs)
            for code, name in other.values():
                assert code not in body and [code, name] not in pairs, (body, pairs)
        assert not any(name in body for row in (A, B) for _, name in row.values()), body  # ink says codes
    return seen


def test_each_printed_page_and_image_keys_only_the_codes_it_draws(browser, live_server, h):
    coded_week(h)
    context, page = coded_people(browser, live_server)
    try:
        dialog, preview = open_export(page)
        dialog.get_by_label('Page break', exact=True).select_option('group')
        pages = preview.locator('.export-page')
        expect(pages).to_have_count(2)
        # A's group and B's group on separate pages of the same week: each key follows its own page.
        assert keyed(pages.evaluate_all(PAGES)) == {'ZA1', 'ZA2'}
        # The print window prints the same pages.
        page.evaluate('() => { window.print = () => {}; }')
        dialog.get_by_role('button', name='Print…', exact=True).click()
        printed = page.locator('#export-print .export-page')
        expect(printed).to_have_count(2)
        assert keyed(printed.evaluate_all(PAGES)) == {'ZA1', 'ZA2'}
        page.evaluate("() => window.dispatchEvent(new Event('afterprint'))")
        expect(page.locator('#export-print')).to_have_count(0)
        # The schedule image: every saved page is drawn from pages keyed the same way.
        dialog, preview = open_export(page)
        dialog.get_by_label('Page break', exact=True).select_option('group')
        expect(preview.locator('.export-page')).to_have_count(2)
        format_as(dialog, 'Image (PNG)')
        dialog.get_by_label('Page to save', exact=True).select_option('all')
        page.evaluate(SAVED)
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save PNG', exact=True).click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            images = [n for n in bundle.namelist() if n.endswith('.png')]
            assert len(images) == 2 and all(bundle.read(n)[:8] == b'\x89PNG\r\n\x1a\n' for n in images), images
        saved = page.evaluate('window.saved')
        assert len(saved) == 2, saved
        for drawn in saved:
            assert keyed(drawn) == {'ZA1', 'ZA2'}
    finally:
        context.close()


def test_each_group_image_keys_only_its_own_codes(browser, live_server, h):
    coded_week(h)
    context, page = coded_people(browser, live_server)
    try:
        dialog, preview = open_export(page)
        format_as(dialog, 'Image (PNG)')
        dialog.get_by_role('radiogroup', name='Images for').get_by_role('radio', name='Each group', exact=True).click()
        for name in ('Fictional coded A', 'Fictional coded B'):
            dialog.get_by_role('button', name=re.compile('^Add group')).click()
            page.locator('.picker').get_by_role('option', name=re.compile('^' + name)).check()
            page.keyboard.press('Escape')
        choose = dialog.get_by_label('Group and page', exact=True)
        for name, row in (('Fictional coded A', 'ZA1'), ('Fictional coded B', 'ZA2')):
            choose.select_option(choose.locator('option', has_text=re.compile(f'^{name} · page 1 of')).get_attribute('value'))
            pages = preview.locator('.export-page')
            expect(pages.first.locator('.export-body [data-part=service]').first).to_have_text(row)
            assert keyed(pages.evaluate_all(PAGES)) == {row}
        page.evaluate(SAVED)
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save images', exact=True).click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            images = [n for n in bundle.namelist() if n.endswith('.png')]
            assert all(any(f' Fictional coded {x} · ' in n for n in images) for x in 'AB'), images
            assert all(bundle.read(n)[:8] == b'\x89PNG\r\n\x1a\n' for n in images)
        saved = page.evaluate('window.saved')
        # Each image, in the ZIP's order, is drawn from its own group's document: that group's codes and names only.
        assert [keyed(drawn) for drawn in saved] == [{'ZA1'} if ' Fictional coded A · ' in n else {'ZA2'} if ' Fictional coded B · ' in n
                                                     else set() for n in images], (images, saved)
    finally:
        context.close()


def test_people_spreadsheet_cells_say_names_never_codes(browser, live_server, h):
    coded_week(h)
    context, page = coded_people(browser, live_server)
    try:
        dialog, _ = open_export(page)
        format_as(dialog, 'Data (CSV)')
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        rows = list(csv.reader(io.StringIO(Path(download.value.path()).read_text(encoding='utf-8-sig'), newline='')))
        header, body = rows[0], rows[1:]
        assert header[0] == 'Person' and not any('code' in c.lower() for c in header), header  # no code column
        column = {day: next(i for i, c in enumerate(header) if re.search(rf'\b{day} Oct\b', c)) for day in (4, 5, 6)}
        for row, other, days in ((A, B, (4, 6)), (B, A, (5,))):
            line = next(r for r in body if any(row['service'][1] in c for c in r))
            for day in days:
                cell = line[column[day]]
                for code, name in row.values():
                    assert name in cell and code not in cell, cell
            for day in {4, 5, 6} - set(days):
                assert not line[column[day]].strip() or line[column[day]] == '—', line
            for code, name in other.values():
                assert not any(name in c or code in c for c in line), line
    finally:
        context.close()


@pytest.mark.parametrize('kind', ['service', 'location'])
def test_a_code_another_active_record_holds_is_refused_in_its_form(browser, live_server, h, kind):
    catalogue = kind + 's'

    def value(name, code):
        v = {'name': name, 'starts_on': '2020-01-01', 'active': True, 'short_code': code}
        if kind == 'location':
            v['location_type_id'] = h.get('admin', '/api/catalogues')['location_types'][0]['id']
        return v
    h.configure(catalogue, value(f'Fictional {kind} code owner', 'ZQC1'))
    other = h.configure(catalogue, value(f'Fictional {kind} code taker', ''))['record']
    context, page = sign_in(browser, live_server, 'admin', viewport=DESKTOP)
    try:
        navigate(page, f'configuration/{catalogue}?open={other["id"]}')
        dialog = page.get_by_role('dialog', name=re.compile(f'^Edit {kind}'))
        dialog.get_by_label('Short code', exact=True).fill('zqc1')
        expect(dialog.get_by_label('Short code', exact=True)).to_have_value('ZQC1')
        dialog.get_by_role('button', name='Save version', exact=True).click()
        # The server's own words (SERVICE_CODE_TAKEN / LOCATION_CODE_TAKEN), as for a duty type's code.
        expect(page.get_by_text(f'{kind.title()} short code ZQC1 is already used by an active {kind} in this department').first).to_be_visible()
        expect(dialog).to_be_visible()
        assert next(r for r in h.get('admin', '/api/catalogues')[catalogue] if r['id'] == other['id'])['short_code'] == ''
    finally:
        context.close()
