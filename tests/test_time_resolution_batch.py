"""A session save resolves its wall times in one authenticated request."""
import json
from collections import Counter

import pytest
from sqlalchemy import event

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.time import aware, duration_hours
from tests.test_audit_availability_dst import ZONE


def test_time_resolution_batch_matches_single_calls_with_one_authentication(h, record_property):
    client = h.client('coordinator')
    locals = [f'2026-10-{day:02d}T08:00' for day in range(4, 20)] + ['2026-10-04T24:00', '2026-10-04T08:00']
    queries = Counter()

    def count(conn, cursor, statement, parameters, context, executemany):
        queries[statement.split()[0].upper()] += 1

    event.listen(h.app.state.engine, 'before_cursor_execute', count)
    try:
        responses = [client.get('/api/time/resolve', params={'local': local}) for local in locals]
        before = dict(queries)
        queries.clear()
        response = client.post('/api/time/resolve', json={'locals': locals})
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', count)
    assert all(response.status_code == 200 for response in responses)
    assert response.status_code == 200, response.text
    body = s.TimeResolveBatchResult.model_validate(response.json())
    assert body.instants == [response.json()['instant'] for response in responses]
    assert body.timezone == responses[0].json()['timezone']
    assert queries['SELECT'] <= before['SELECT'] / len(locals)
    record_property('measurement', json.dumps({'before_requests': len(responses), 'before_sql': before,
                                             'after_requests': 1, 'after_sql': dict(queries)}))


@pytest.mark.parametrize('locals', [[], ['bad'], ['2026-02-30T08:00'], ['2026-10-04X08:00'],
                                  ['2026-10-04T25:00'], ['2026-10-04T08:00'] * 1001])
def test_time_resolution_batch_rejects_invalid_input(h, locals):
    response = h.client('coordinator').post('/api/time/resolve', json={'locals': locals})
    assert response.status_code in {400, 422}


@pytest.fixture
def clock_change_zone(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = ZONE


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_time_resolution_batch_keeps_valid_times_and_reports_clock_changes(h, clock_change_zone):
    client = h.client('coordinator')
    assert client.post('/api/time/resolve', json={'locals': ['2026-10-04T08:00']}).json() == {
        'instants': ['2026-10-04T12:00:00+00:00'], 'timezone': ZONE}
    ordinary, repeated, missing = '2027-11-07T03:30', '2027-11-07T01:30', '2027-03-14T02:30'
    for local in (repeated, missing):
        legacy = client.post('/api/time/resolve', json={'locals': [local]})
        assert legacy.status_code == 422
        assert legacy.json()['error']['code'] == 'VALUE_INVALID'
    response = client.post('/api/time/resolve', json={
        'locals': [ordinary, repeated, missing], 'include_unresolved': True})
    assert response.status_code == 200, response.text
    assert response.json() == {
        'instants': ['2027-11-07T08:30:00+00:00', None, None], 'timezone': ZONE,
        'unresolved': [
            {'index': 1, 'time': {'kind': 'ambiguous', 'date': '2027-11-07', 'time': '01:30', 'choices': [
                {'instant': '2027-11-07T05:30:00+00:00', 'utc_offset': '-04:00'},
                {'instant': '2027-11-07T06:30:00+00:00', 'utc_offset': '-05:00'}]}},
            {'index': 2, 'time': {'kind': 'nonexistent', 'date': '2027-03-14', 'time': '02:30',
                'replacement': {'date': '2027-03-14', 'time': '03:00',
                                'instant': '2027-03-14T07:00:00+00:00', 'utc_offset': '-04:00'}}},
        ]}
    assert client.post('/api/time/resolve', json={'locals': [repeated, missing],
        'choices': ['2027-11-07T01:30:00-05:00', '2027-03-14T07:00:00Z']}).json() == {
        'instants': ['2027-11-07T06:30:00+00:00', '2027-03-14T07:00:00+00:00'], 'timezone': ZONE}
    invalid = '2027-11-07T01:30:00-06:00'
    for wrong in [
        client.get('/api/time/resolve', params={'local': repeated, 'choice': invalid}),
        client.post('/api/time/resolve', json={'locals': [repeated], 'choices': [invalid], 'include_unresolved': True}),
    ]:
        assert wrong.status_code == 422
        error = wrong.json()['error']
        assert error['details']['kind'] == 'ambiguous'
        assert error['message'] == 'The chosen time does not belong to this local time. Choose one of the times offered.'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('offset,utc_hour,rest_hours', [('-04:00', '05', 2.5), ('-05:00', '06', 3.5)])
def test_shift_round_trips_the_selected_offset_and_checks_elapsed_rest(h, clock_change_zone, offset, utc_hour, rest_hours):
    rest = h.policy({'kind': 'min_rest', 'hours': 3})
    workspace = h.workspace(start='2027-11-06', end='2027-11-08')
    workspace = h.shift(workspace, start='2027-11-07T01:00:00Z', end='2027-11-07T03:00:00Z')['workspace']
    client = h.client('coordinator')
    params = {'local': '2027-11-07T01:30', 'include_unresolved': True}
    preview = client.get('/api/time/resolve', params=params)
    assert preview.status_code == 200, preview.text
    choice, = [option for option in preview.json()['unresolved']['choices'] if option['utc_offset'] == offset]
    resolved = client.get('/api/time/resolve', params={**params, 'choice': choice['instant']}).json()['instant']
    assert resolved == f'2027-11-07T{utc_hour}:30:00+00:00'
    result = h.shift(workspace, start=resolved, end='2027-11-07T08:30:00Z')
    saved, = [row for row in h.detail(result['workspace'])['shifts'] if aware(row['start']) == aware(resolved)]
    assert aware(saved['end']) == aware('2027-11-07T08:30:00Z')
    findings = [row for row in result['validation']['findings'] if row.get('rule_id') == rest['id']]
    assert [(row['code'], row['severity'], row['detail']['actual_hours']) for row in findings] == (
        [('MIN_REST', 'error', rest_hours)] if rest_hours < 3 else [])


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_overnight_duty_across_gap_preserves_elapsed_cover(h, clock_change_zone):
    typ = h.configure('assignment_types', {'name': 'Synthetic overnight cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2}]}})['record']
    workspace = h.workspace(start='2027-03-13', end='2027-03-15')
    client = h.client('coordinator')
    response = client.post('/api/time/resolve', json={'locals': ['2027-03-13T23:00', '2027-03-14T04:00']})
    assert response.status_code == 200, response.text
    start, end = response.json()['instants']
    result = h.shift(workspace, start=start, end=end, typ=typ['id'])
    saved, = h.detail(result['workspace'])['shifts']
    assert aware(saved['start']) == aware('2027-03-14T04:00:00Z')
    assert aware(saved['end']) == aware('2027-03-14T08:00:00Z')
    assert duration_hours(saved['start'], saved['end']) == 4
    # Cover gaps are reported per department-local day; together they span the whole elapsed duty.
    gaps = sorted((aware(row['start']), aware(row['end']), row['severity'], row['detail'])
                  for row in result['validation']['findings'] if row['code'] == 'COVERAGE_GAP')
    assert gaps and all(severity == 'error' and detail == {'required': 2, 'available': 1}
                        for _, _, severity, detail in gaps)
    assert all(left[1] == right[0] for left, right in zip(gaps, gaps[1:]))
    assert (gaps[0][0], gaps[-1][1]) == (aware(start), aware(end))


def test_time_resolution_batch_requires_csrf(h):
    client = h.client('coordinator')
    saved = client.headers.pop('x-csrf-token')
    try:
        response = client.post('/api/time/resolve', json={'locals': ['2026-10-04T08:00']})
    finally:
        client.headers['x-csrf-token'] = saved
    assert response.status_code == 403
