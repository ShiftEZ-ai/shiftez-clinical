"""Browser tests for Issue #3003: Schedule Export dialog UI for whole-rota 3-sheet Excel (.xlsx)
and segmented CSV (As in the list, By day, By person, By service) via POST /api/schedule/export."""
import csv
import io
import json
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

from .test_browser import browser, live_server, sign_in, navigate, planner_tool  # noqa: F401
from .test_browser_qa_planner import checked_rota, settled
from .test_browser_schedule_export import open_export
from .test_schedule_export import workbook_rows

pytestmark = pytest.mark.browser


def _open_export_dialog(page):
    planner_tool(page, 'Export…')
    dialog = page.get_by_role('dialog', name='Print or export', exact=True)
    preview = dialog.get_by_role('img', name='Preview of the pages', exact=True)
    expect(dialog).to_be_visible()
    return dialog, preview


def _published_two_session_rota(h):
    """Publish a rota with one shared session (staff + peer) and one peer-only session."""
    mine, peer, _ = h.seed['people']
    w = h.workspace('Export published rota')
    both = h.shift(w, '2026-10-04T08:00:00+03:00', '2026-10-04T12:00:00+03:00', people=[mine, peer], service=0)
    other = h.shift(both['workspace'], '2026-10-06T08:00:00+03:00', '2026-10-06T12:00:00+03:00', people=[peer], service=1)
    issued = h.publish(other['workspace'])
    return issued['publication_id'], both['shift_id'], other['shift_id']


def test_progressive_disclosure_between_pdf_png_csv_and_xlsx(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, preview = open_export(page)
        formats = dialog.get_by_role('radiogroup', name='Format', exact=True)
        # 1. Print / PDF: preset, paper, appearance, include, page break visible; no Rows control.
        expect(dialog.get_by_role('button', name=re.compile('^Preset: '))).to_be_visible()
        expect(dialog.get_by_role('region', name='Page', exact=True)).to_be_visible()
        expect(dialog.get_by_role('region', name='Appearance', exact=True)).to_be_visible()
        expect(dialog.get_by_role('region', name='Include', exact=True)).to_be_visible()
        expect(dialog.get_by_label('Page break', exact=True)).to_be_visible()
        expect(dialog.get_by_role('radiogroup', name='Rows', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('button', name='Print…', exact=True)).to_be_visible()

        # 2. Image (PNG): paper + image quality + preset visible; no Rows control.
        formats.get_by_role('radio', name='Image (PNG)', exact=True).click()
        expect(dialog.get_by_role('button', name=re.compile('^Preset: '))).to_be_visible()
        expect(dialog.get_by_role('radiogroup', name='Image quality', exact=True)).to_be_visible()
        expect(dialog.get_by_role('radiogroup', name='Rows', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('button', name='Save PNG', exact=True)).to_be_visible()

        # 3. Data (CSV): hides preset and paper/appearance/include sections; reveals 4-way Rows control.
        formats.get_by_role('radio', name='Data (CSV)', exact=True).click()
        expect(dialog.get_by_role('button', name=re.compile('^Preset: '))).to_have_count(0)
        expect(dialog.get_by_role('region', name='Page', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('region', name='Appearance', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('region', name='Include', exact=True)).to_have_count(0)
        expect(dialog.get_by_label('Page break', exact=True)).to_have_count(0)
        rows = dialog.get_by_role('radiogroup', name='Rows', exact=True)
        expect(rows).to_be_visible()
        for label in ('As in the list', 'By day', 'By person', 'By service'):
            expect(rows.get_by_role('radio', name=label, exact=True)).to_be_visible()
        expect(rows.get_by_role('radio', name='As in the list', exact=True)).to_have_attribute('aria-checked', 'true')
        expect(dialog.get_by_role('button', name='Adjust what shows…', exact=True)).to_be_visible()
        expect(dialog.get_by_role('button', name='Save CSV', exact=True)).to_be_visible()

        # Switching Rows to By day hides Adjust what shows and shows server CSV preview.
        rows.get_by_role('radio', name='By day', exact=True).click()
        expect(dialog.get_by_role('button', name='Adjust what shows…', exact=True)).to_have_count(0)
        expect(preview).to_contain_text('CSV · By day')
        expect(dialog.get_by_role('radiogroup', name='What', exact=True)).to_be_visible()

        # 4. Excel (.xlsx): hides Rows, Preset, and all print sections; shows 3-sheet workbook hint.
        formats.get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
        expect(dialog.get_by_role('button', name=re.compile('^Preset: '))).to_have_count(0)
        expect(dialog.get_by_role('region', name='Page', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('region', name='Appearance', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('region', name='Include', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('radiogroup', name='Rows', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('button', name='Adjust what shows…', exact=True)).to_have_count(0)
        expect(preview).to_contain_text('Excel workbook (.xlsx)')
        for sheet_name in ('By day', 'By person', 'By service'):
            expect(preview).to_contain_text(sheet_name)
        expect(dialog.get_by_role('status')).to_contain_text('3 sheets (By day, By person, By service)')
        expect(dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True)).to_be_visible()

        # Returning to Print / PDF restores presets and live pages; Escape closes cleanly with no dirty prompt.
        formats.get_by_role('radio', name='Print / PDF', exact=True).click()
        expect(dialog.get_by_role('button', name=re.compile('^Preset: '))).to_be_visible()
        expect(preview.locator('.export-page').first).to_be_visible()
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        expect(page.get_by_text('Not saved.')).to_have_count(0)
    finally:
        context.close()


def test_draft_xlsx_segmented_csv_and_list_csv_downloads(browser, live_server, h, tmp_path):
    workspace, typ = checked_rota(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, workspace['id']).name = 'فريق عيادة ب'
    # Add a second session on service 1 so By service ordering and multiple rows are exercised.
    w = h.get('coordinator', f'/api/workspaces/{workspace["id"]}?view=compact')['workspace']
    h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[h.seed['people'][2]], service=1, typ=typ)

    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        # 1. Download whole-rota 3-sheet .xlsx workbook.
        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
        with page.expect_request(lambda r: r.url.endswith(s.SCHEDULE_EXPORT_PATH) and r.method == 'POST') as req_info:
            with page.expect_download() as dl_info:
                dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        body = req_info.value.post_data_json
        assert body['source']['kind'] == 'draft' and body['source']['id'] == workspace['id']
        assert isinstance(body['source']['revision'], int) and body['source']['revision'] >= 1
        assert body['format'] == 'xlsx'
        assert 'grouping' not in body and 'shift_ids' not in body and 'range' not in body
        assert dl_info.value.suggested_filename.endswith('.xlsx')
        assert 'فريق-عيادة-ب' in dl_info.value.suggested_filename
        xlsx_path = tmp_path / 'draft.xlsx'
        dl_info.value.save_as(str(xlsx_path))
        wb = workbook_rows(xlsx_path.read_bytes())
        assert list(wb) == ['By day', 'By person', 'By service']
        assert len(wb['By day']) >= 3
        assert len(wb['By person']) == len(wb['By day']) == len(wb['By service'])
        people_in_wb = {row['Person'] for row in wb['By day'] if row['Person']}
        assert {'Staff 01(test)', 'Staff 02(test)'} <= people_in_wb
        expect(dialog).to_have_count(0)

        # 2. Download segmented CSV for By day, By person, and By service.
        for label, grouping in (('By day', 'day'), ('By person', 'person'), ('By service', 'service')):
            dialog, _ = _open_export_dialog(page)
            dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio', name='Data (CSV)', exact=True).click()
            dialog.get_by_role('radiogroup', name='Rows', exact=True).get_by_role('radio', name=label, exact=True).click()
            with page.expect_request(lambda r: r.url.endswith(s.SCHEDULE_EXPORT_PATH) and r.method == 'POST') as req_info:
                with page.expect_download() as dl_info:
                    dialog.get_by_role('button', name='Save CSV', exact=True).click()
            body = req_info.value.post_data_json
            assert body['format'] == 'csv' and body['grouping'] == grouping
            assert body['source']['kind'] == 'draft'
            csv_path = tmp_path / f'draft-{grouping}.csv'
            dl_info.value.save_as(str(csv_path))
            raw = csv_path.read_bytes()
            assert raw.startswith(b'\xef\xbb\xbf') and raw.endswith(b'\r\n')
            assert b'\n' not in raw.replace(b'\r\n', b'')
            parsed = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline='')))
            assert parsed == wb[label]
            expect(dialog).to_have_count(0)

        # 3. As in the list CSV stays client-side (zero POST /api/schedule/export calls).
        server_calls = []
        page.on('request', lambda r: server_calls.append(r.url) if r.url.endswith(s.SCHEDULE_EXPORT_PATH) else None)
        navigate(page, 'schedule/list'); settled(page)
        dialog, _ = _open_export_dialog(page)
        dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio', name='Data (CSV)', exact=True).click()
        expect(dialog.get_by_role('radiogroup', name='Rows', exact=True).get_by_role('radio', name='As in the list', exact=True)).to_have_attribute('aria-checked', 'true')
        with page.expect_download() as dl_info:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        raw = (tmp_path / 'list.csv')
        dl_info.value.save_as(str(raw))
        data = raw.read_bytes()
        assert data.startswith(b'\xef\xbb\xbf') and data.endswith(b'\r\n')
        header = data.decode('utf-8-sig').splitlines()[0]
        assert header.startswith('When,')
        assert server_calls == []
    finally:
        context.close()


def test_published_rota_sequence_and_staff_phone_role_scoped_downloads(browser, live_server, h, tmp_path):
    pub_id, both_id, other_id = _published_two_session_rota(h)
    screen = h.get('coordinator', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    staff_name = screen['people'][h.seed['people'][0]]['display_name']
    peer_name = screen['people'][h.seed['people'][1]]['display_name']

    # 1. Coordinator downloads published rota .xlsx and verifies PublishedScheduleSource with sequence.
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/week/2026-10-04?edit=none'); settled(page)
        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio', name='Excel (.xlsx)', exact=True).click()
        with page.expect_request(lambda r: r.url.endswith(s.SCHEDULE_EXPORT_PATH) and r.method == 'POST') as req_info:
            with page.expect_download() as dl_info:
                dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        body = req_info.value.post_data_json
        assert body['source'] == {
            'kind': 'published', 'id': pub_id, 'sequence': 1, 'current': True, 'in_force_until': '2026-10-11',
        }
        assert body['format'] == 'xlsx' and 'grouping' not in body
        path = tmp_path / 'coordinator-published.xlsx'
        dl_info.value.save_as(str(path))
        wb = workbook_rows(path.read_bytes())
        assert list(wb) == ['By day', 'By person', 'By service']
        assert {r['Session ID'] for r in wb['By day']} == {both_id, other_id}
        assert {r['Person'] for r in wb['By person']} == {staff_name, peer_name}
        expect(dialog).to_have_count(0)
    finally:
        context.close()

    # 2. Staff user on phone (390×844 with phone_notice=True) downloads own published .xlsx and grouped CSV.
    context, page = sign_in(browser, live_server, 'staff', {'width': 390, 'height': 844}, phone_notice=True)
    try:
        navigate(page, 'schedule/week/2026-10-04')
        expect(page.locator(f'#schedule-view .ag-item[data-session="{both_id}"]')).to_be_visible()
        dialog, preview = open_export(page)
        dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio', name='Excel', exact=True).click()
        what = dialog.get_by_role('radiogroup', name='What', exact=True)
        expect(what.get_by_role('radio', name='My duties', exact=True)).to_have_attribute('aria-checked', 'true')
        expect(what.get_by_role('radio', name='Whole rota', exact=True)).to_have_count(0)
        expect(preview).to_contain_text('Includes only your own published duties.')
        with page.expect_request(lambda r: r.url.endswith(s.SCHEDULE_EXPORT_PATH) and r.method == 'POST') as req_info:
            with page.expect_download() as dl_info:
                dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        body = req_info.value.post_data_json
        assert body['source'] == {
            'kind': 'published', 'id': pub_id, 'sequence': 1, 'current': True, 'in_force_until': '2026-10-11',
        }
        assert body['person_id'] == h.seed['people'][0]
        assert 'grouping' not in body
        staff_xlsx = tmp_path / 'staff-published.xlsx'
        dl_info.value.save_as(str(staff_xlsx))
        wb = workbook_rows(staff_xlsx.read_bytes())
        assert list(wb) == ['By day', 'By person', 'By service']
        for sheet_rows in wb.values():
            assert [r['Session ID'] for r in sheet_rows] == [both_id]
            assert [r['Person'] for r in sheet_rows] == [staff_name]
        expect(dialog).to_have_count(0)

        # Also download segmented CSV (By day) as staff on phone.
        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio', name='CSV', exact=True).click()
        dialog.get_by_role('radiogroup', name='Rows', exact=True).get_by_role('radio', name='By day', exact=True).click()
        with page.expect_download() as dl_info:
            dialog.get_by_role('button', name='Save CSV', exact=True).click()
        staff_csv = tmp_path / 'staff-day.csv'
        dl_info.value.save_as(str(staff_csv))
        raw = staff_csv.read_bytes()
        assert raw.startswith(b'\xef\xbb\xbf') and raw.endswith(b'\r\n')
        rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline='')))
        assert [r['Session ID'] for r in rows] == [both_id]
        assert [r['Person'] for r in rows] == [staff_name]
        assert peer_name not in raw.decode('utf-8-sig')
    finally:
        context.close()


def test_server_export_surfaces_422_range_409_stale_and_429_rate_limit_errors(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'planner'); settled(page)
        dialog, _ = open_export(page)
        dialog.get_by_role('radiogroup', name='Format', exact=True).get_by_role('radio', name='Excel (.xlsx)', exact=True).click()

        # 1. Real backend 422 EXPORT_RANGE: Choose dates outside the rota.
        dialog.get_by_label('Range', exact=True).select_option('dates')
        group = dialog.get_by_role('group', name='Dates', exact=True)
        group.get_by_label('First day', exact=True).fill('2026-09-01')
        group.get_by_label('First day', exact=True).press('Tab')
        group.get_by_label('Last day', exact=True).fill('2026-09-05')
        group.get_by_label('Last day', exact=True).press('Tab')
        dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        alert = dialog.get_by_role('alert')
        expect(alert).to_be_visible()
        expect(alert).to_contain_text('Choose dates within the selected rota.')
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True)).to_be_enabled()

        # 2. 409 STALE_REVISION surfaces reload instruction clearly.
        dialog.get_by_label('Range', exact=True).select_option('rota')
        expect(alert).to_have_count(0)
        page.route(f'**{s.SCHEDULE_EXPORT_PATH}', lambda route: route.fulfill(
            status=409, content_type='application/json',
            body=json.dumps({'error': {'code': 'STALE_REVISION', 'message': 'The rota changed. Reload the schedule and try again.'}}),
        ))
        dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        expect(alert).to_be_visible()
        expect(alert).to_contain_text('The rota changed. Reload the schedule and try again.')
        page.unroute(f'**{s.SCHEDULE_EXPORT_PATH}')

        # 3. 429 RATE_LIMITED surfaces Retry-After clearly.
        page.route(f'**{s.SCHEDULE_EXPORT_PATH}', lambda route: route.fulfill(
            status=429, content_type='application/json',
            headers={'Retry-After': '45'},
            body=json.dumps({'error': {'code': 'RATE_LIMITED', 'message': 'Too many requests'}}),
        ))
        dialog.get_by_role('button', name='Save Excel (.xlsx)', exact=True).click()
        expect(alert).to_be_visible()
        expect(alert).to_contain_text('Try again in 45 seconds.')
        page.unroute(f'**{s.SCHEDULE_EXPORT_PATH}')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()
