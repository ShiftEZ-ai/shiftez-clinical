"""Job reads expose the auto-schedule requeue marks the planner times its liveness by, and nothing else (issue 422)."""
from datetime import datetime

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record

PRIVATE = {'spent_seconds': 41, 'stop_requested_at': '2026-01-05T09:00:00+00:00'}


def search_control(row):
    return record(m.Job(kind='generation', status='queued', search_control=row))['search_control']


def test_record_keeps_requeue_marks_and_drops_private_search_state():
    assert search_control(None) is None
    assert search_control({}) == {}
    assert search_control({'minutes': 5, 'stop': False, **PRIVATE}) == {'minutes': 5, 'stop': False}
    requeued = {'minutes': 5, 'stop': False, 'attempts_before_requeue': 2,
                'requeued_at': '2026-01-05T09:30:00+00:00', **PRIVATE}
    assert search_control(requeued) == {'minutes': 5, 'stop': False, 'attempts_before_requeue': 2,
                                        'requeued_at': '2026-01-05T09:30:00+00:00'}
    # A first phase that was requeued before any attempt still says so: zero is a value, not absence.
    assert search_control({'attempts_before_requeue': 0, 'requeued_at': None}) == {
        'attempts_before_requeue': 0, 'requeued_at': None}


def test_every_job_read_shows_the_requeue_marks_of_a_continued_run(h):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                    revision=workspace['revision'])['job']

    def reads():
        detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
        listed = next(row for row in h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
                      if row['id'] == job['id'])
        status = h.get('coordinator', '/api/jobs/' + job['id'] + '/status')['job']
        return [row.get('search_control') for row in (detail, listed, status)]

    # A first attempt has no requeue marks: the planner times its queue wait from created_at.
    for control in reads():
        assert control is None or not {'requeued_at', 'attempts_before_requeue'} & set(control)

    requeued_at = '2026-01-05T09:30:00+00:00'
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.attempts = 2
        row.search_control = {'minutes': 5, 'stop': False, 'attempts_before_requeue': 2,
                              'requeued_at': requeued_at, **PRIVATE}
        row.revision += 1
    for control in reads():
        assert control is not None
        assert control['attempts_before_requeue'] == 2
        assert datetime.fromisoformat(control['requeued_at']) == datetime.fromisoformat(requeued_at)
        assert not set(PRIVATE) & set(control)


def test_authenticated_api_reads_send_server_time_including_304(h):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    client = h.client('coordinator')
    first = client.get('/api/jobs?workspace_id=' + workspace['id'])
    assert first.status_code == 200
    assert datetime.fromisoformat(first.headers['X-Server-Time'])
    etag = first.headers.get('ETag')
    assert etag
    revalidated = client.get('/api/jobs?workspace_id=' + workspace['id'], headers={'If-None-Match': etag})
    assert revalidated.status_code == 304
    assert datetime.fromisoformat(revalidated.headers['X-Server-Time'])
