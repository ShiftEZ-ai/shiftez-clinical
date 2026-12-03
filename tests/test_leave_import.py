from datetime import datetime
from uuid import uuid4

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.leave_import import read_file
from .test_bulk import preview
from .test_score_check_parser import workbook


def test_day_grid_groups_only_consecutive_written_codes_and_keeps_source_row():
    data = workbook({'First': {'A1': 'Person', 'B1': 'Leave type'}, 'Days': {
        'A2': 'Staff number', 'B2': '31/01/2027', 'C2': '01/02/2027', 'D2': '02/02/2027',
        'E2': '03/02/2027', 'F2': '04/02/2027', 'G2': '05/02/2027', 'H2': 'Day six',
        'A4': '10423', 'B4': 'A', 'C4': 'A', 'D4': {'s': 3}, 'E4': 'A', 'F4': 'B',
        'G4': 'Unmapped', 'H4': 'B',
    }})
    assert read_file(data, 'Leaves.xlsx')['sheets'] == ['First', 'Days']
    grid = read_file(data, 'Leaves.xlsx', 'Days', 0)
    assert grid['date_columns'] == [1, 2, 3, 4, 5, 6]
    assert grid['codes'] == [{'code': 'A', 'days': 3}, {'code': 'B', 'days': 1}, {'code': 'Unmapped', 'days': 1}]
    assert grid['findings'] == ['Column H has no readable date.']
    assert [(row['number'], *row['cells'].values()) for row in grid['rows']] == [
        (4, '10423', 'A', '2027-01-31', '2027-02-01'),
        (4, '10423', 'A', '2027-02-03', '2027-02-03'),
        (4, '10423', 'B', '2027-02-04', '2027-02-04'),
        (4, '10423', 'Unmapped', '2027-02-05', '2027-02-05'),
    ]


def test_leave_file_reader_is_coordinator_only_and_retains_row_and_read_problems(h):
    data = workbook({'Rows': {'A2': 'Person', 'B2': 'Type', 'A5': '10423',
                              'B5': {'formula': '1+1', 'value': '2'}}})
    files = {'file': ('Leave.xlsx', data, 'application/octet-stream')}
    url = '/api/bulk/leave-file'
    assert h.client('staff').post(url, files=files).status_code == 403
    response = h.client('coordinator').post(url, files=files)
    assert response.status_code == 200, response.text
    assert response.json()['rows'] == [{'number': 5, 'cells': {'0': '10423'},
        'problems': {'1': 'Formula cells are not evaluated; replace with a value'}}]
    for name, contents, error in [('Leave.xlsx', b'not a workbook', 'LEAVE_FILE_INVALID'),
                                  ('Leave.csv', b'\n\n', 'LEAVE_FILE_HEADER'),
                                  ('Leave.xls', b'data', 'LEAVE_FILE_FORMAT')]:
        refused = h.client('coordinator').post(url, files={'file': (name, contents)})
        assert refused.status_code == 400 and refused.json()['error']['code'] == error


def test_leave_file_bounds_worksheet_names_and_multipart_fields(h):
    sheet = 'é' * 31
    data = workbook({sheet: {'A1': 'Person', 'A2': '10423'}})
    files = {'file': ('Leave.xlsx', data)}
    client = h.client('coordinator')
    url = '/api/bulk/leave-file'
    accepted = client.post(url, files=files, data={'sheet': sheet})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()['sheet'] == sheet
    invalid = client.post(url, files=files, data={'sheet': 'x' * 32})
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()['error']['code'] == 'LEAVE_FILE_SHEET'
    assert client.post(url, files=files, data={'sheet': 'x' * 125}).status_code == 400


def test_import_requires_review_skips_duplicates_and_preserves_other_leave(h):
    role = 'coordinator'
    person, other, *_ = h.seed['people']
    first, second, *_ = h.get('admin', '/api/catalogues')['leave_types']
    check_url = '/api/bulk/leave-file/check'

    def line(person_id, leave_type_id, start, end):
        return {'person_id': person_id, 'leave_type_id': leave_type_id,
                'start': start + 'T00:00:00+03:00', 'end': end + 'T00:00:00+03:00'}

    def recorded(candidate):
        return {**candidate, 'kind': 'recorded_leave', 'private_reason': 'Synthetic planner note'}

    def check(*candidates):
        response = h.client(role).post(check_url, json=candidates)
        assert response.status_code == 200, response.text
        return response.json()

    first_line = line(person, first['id'], '2027-01-12', '2027-01-14')
    overlap = line(person, second['id'], '2027-01-13', '2027-01-14')
    unaffected = line(other, first['id'], '2027-01-15', '2027-01-16')
    untouched = h.command(role, 'availability.record', recorded(unaffected))['record']
    old = h.command(role, 'availability.record', recorded(first_line))['record']
    h.command(role, 'availability.retract', {'reason': 'Synthetic retraction'}, old['id'], old['revision'])
    retraction, new, duplicate, unknown = check(first_line, overlap, overlap,
        {**first_line, 'leave_type_id': str(uuid4())})
    assert datetime.fromisoformat(retraction['retraction']['date'])
    assert new == {'overlaps': []} and duplicate == {'duplicate': True}
    assert unknown == {'problem': 'No leave type named like this.'}
    assert h.client('staff').post(check_url, json=[overlap]).status_code == 403

    body = {'item_kind': 'availability.record', 'items': [{'payload': recorded(first_line)}, {'payload': recorded(overlap)}],
            'leave_import_retractions': {}, 'reason': 'Synthetic leave spreadsheet'}
    refused = h.client(role).post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': body})
    assert refused.status_code == 409 and refused.json()['error']['code'] == 'STALE_PREVIEW'
    body['leave_import_retractions']['0'] = retraction['retraction']['token']
    not_reviewed = h.command(role, 'bulk.apply', body, status=428)
    assert not_reviewed['error']['code'] == 'PREVIEW_REQUIRED'
    reviewed = preview(h, role, body)
    assert reviewed['counts']['ready'] == 2
    assert check(overlap) == [{'overlaps': []}]
    applied = h.command(role, 'bulk.apply', body, expected_fingerprint=reviewed['source_fingerprint'])
    assert applied['counts']['changed'] == 2
    assert check(first_line, overlap) == [{'duplicate': True}, {'duplicate': True}]
    shorter = line(person, first['id'], '2027-01-12', '2027-01-13')
    assert [leave['starts_on'] for leave in check(shorter)[0]['overlaps']] == ['2027-01-12']
    mixed = check({**overlap, 'leave_type_id': first['id']})[0]['overlaps']
    assert [leave['starts_on'] for leave in mixed] == ['2027-01-12', '2027-01-13']
    replay = h.command(role, 'bulk.apply', body, expected_fingerprint=reviewed['source_fingerprint'], status=409)
    assert replay['error']['code'] == 'STALE_PREVIEW'
    h.command(role, **applied['undo'])
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.Availability).where(m.Availability.id.in_([untouched['id'], old['id']]))))
        assert {row.id: row.retracted for row in rows} == {untouched['id']: False, old['id']: True}
    assert check(overlap) == [{'overlaps': []}]
