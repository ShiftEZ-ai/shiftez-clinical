"""Issue 422: the auto-schedule run says when its worker stopped, when it restarted and on which attempt, timed from the
job's own marks (heartbeat, started, created, or search_control.requeued_at for a continued run), and never calls a
manual continuation a crash restart. Real compiled client modules in Node, with a fixed clock."""
import json

from .test_client_autoschedule_live import node

NOW = '2026-01-05T10:00:00+00:00'
FRESH = '2026-01-05T09:59:50+00:00'   # 10 s before NOW
OLD = '2026-01-05T09:50:00+00:00'     # 10 min before NOW
UP = {'worker_liveness': 'running', 'worker_heartbeat_max_age_seconds': 60}


def liveness(client_modules, cases):
    """[(job, worker)] -> the fields the panel, footer strip and announcement read."""
    out = node(client_modules, 'generation_options.js', (
        f"const now=Date.parse({json.dumps(NOW)});"
        f"console.log(JSON.stringify({json.dumps(cases)}.map(([j,w])=>{{const x=m.generationLiveness(j,w,now);"
        "return {state:x.state,nonresponding:x.nonresponding,restarted:x.restarted,attempt:x.attempt,label:x.label,"
        "queue:x.queueAgeMs};})));"))
    return out


def job(**fields):
    return {'id': 'j1', 'kind': 'generation', 'created_at': OLD, **fields}


def test_a_running_attempt_is_active_while_its_heartbeat_is_fresh_and_stalled_once_it_is_not(client_modules):
    out = liveness(client_modules, [
        (job(status='running', attempts=1, started_at=OLD, heartbeat_at=FRESH), UP),
        (job(status='running', attempts=1, started_at=OLD, heartbeat_at=OLD), UP),
        # No heartbeat yet: the start time is the last sign of life.
        (job(status='running', attempts=1, started_at=OLD), UP),
        (job(status='running', attempts=1, started_at=OLD, heartbeat_at=FRESH),
         {**UP, 'worker_liveness': 'not_responding'}),
        # No worker summary read yet: nothing to judge staleness against, so nothing is claimed.
        (job(status='running', attempts=1, started_at=OLD, heartbeat_at=OLD), None),
    ])
    assert [(x['state'], x['nonresponding'], x['label']) for x in out] == [
        ('active', False, ''),
        ('stalled', True, 'Worker not responding'),
        ('stalled', True, 'Worker not responding'),
        ('stalled', True, 'Worker not responding'),
        ('active', False, ''),
    ]


def test_a_queued_run_says_whether_a_worker_is_there_to_take_it(client_modules):
    out = liveness(client_modules, [
        (job(status='queued', attempts=0, created_at=FRESH), UP),
        (job(status='queued', attempts=0, created_at=OLD), UP),
        (job(status='queued', attempts=0, created_at=FRESH), {**UP, 'worker_liveness': 'never_seen'}),
        (job(status='queued', attempts=0, created_at=FRESH), {**UP, 'worker_liveness': 'not_responding'}),
        # A Run press still waiting for the server (no id): only "queued", never a warning.
        ({'id': '', 'status': 'queued', 'revision': 0}, {**UP, 'worker_liveness': 'never_seen'}),
    ])
    assert [(x['state'], x['nonresponding'], x['label']) for x in out] == [
        ('queued', False, ''),
        ('stalled', True, 'Worker not responding'),
        ('offline', True, 'No worker running'),
        ('offline', True, 'Worker not responding'),
        ('queued', False, ''),
    ]


def test_a_lost_lease_is_a_restart_on_the_next_attempt(client_modules):
    lost = {'error_code': 'WORKER_LEASE_EXPIRED'}
    out = liveness(client_modules, [
        # Requeued after its worker stopped: waiting for attempt 2. Its created_at is attempt 1's, so no stale wait.
        (job(status='queued', attempts=1, **lost), UP),
        # Attempt 2 picked up and beating.
        (job(status='running', attempts=2, started_at=FRESH, heartbeat_at=FRESH, **lost), UP),
        # Attempt 2's worker stopped as well: stalled, and still said to be a restart.
        (job(status='running', attempts=2, started_at=OLD, heartbeat_at=OLD, **lost), UP),
        # A legacy row (no requeue marks, no continuation): a second attempt is a restart.
        (job(status='running', attempts=2, started_at=FRESH, heartbeat_at=FRESH), UP),
    ])
    assert [(x['state'], x['nonresponding'], x['restarted'], x['attempt'], x['label']) for x in out] == [
        ('requeued', False, True, 2, 'Restarted · attempt 2'),
        ('active', False, True, 2, 'Restarted · attempt 2'),
        ('stalled', True, True, 2, 'Worker not responding'),
        ('active', False, True, 2, 'Restarted · attempt 2'),
    ]


def test_a_manual_continuation_counts_attempts_from_its_own_phase_and_times_its_wait_from_requeued_at(client_modules):
    # The server's job.continue: same row, attempts kept, search_control marks the new phase (issue 422 API fields).
    phase = lambda at: {'search_control': {'minutes': 5, 'stop': False, 'attempts_before_requeue': 3, 'requeued_at': at}}
    out = liveness(client_modules, [
        # Just continued: queued, not a restart, waiting 10 s (not since the old created_at).
        (job(status='queued', attempts=3, continuation={'from_job_id': 'j1'}, **phase(FRESH)), UP),
        # Continued 10 min ago and still not picked up: a stale wait.
        (job(status='queued', attempts=3, continuation={'from_job_id': 'j1'}, **phase(OLD)), UP),
        # The phase's first attempt running: not a restart.
        (job(status='running', attempts=4, started_at=FRESH, heartbeat_at=FRESH, **phase(OLD)), UP),
        # The phase's second attempt (its worker was lost once): a restart, numbered by the job's attempts.
        (job(status='running', attempts=5, started_at=FRESH, heartbeat_at=FRESH, **phase(OLD)), UP),
        # Lost lease within the phase, requeued: attempt 5 next.
        (job(status='queued', attempts=4, error_code='WORKER_LEASE_EXPIRED', **phase(OLD)), UP),
    ])
    assert [(x['state'], x['nonresponding'], x['restarted'], x['attempt'], x['label']) for x in out] == [
        ('queued', False, False, 3, ''),
        ('stalled', True, False, 3, 'Worker not responding'),
        ('active', False, False, 4, ''),
        ('active', False, True, 5, 'Restarted · attempt 5'),
        ('requeued', False, True, 5, 'Restarted · attempt 5'),
    ]
    assert [x['queue'] for x in out[:2]] == [10_000, 600_000]


def test_an_older_server_without_requeue_marks_keeps_the_continuation_rule(client_modules):
    """Before the API sent search_control's requeue marks: a continuation is not a restart, and its wait is not judged
    against attempt 1's created_at."""
    out = liveness(client_modules, [
        (job(status='queued', attempts=2, continuation={'from_job_id': 'j1'}, search_control={'minutes': 5}), UP),
        (job(status='running', attempts=3, started_at=FRESH, heartbeat_at=FRESH, continuation={'from_job_id': 'j1'}), UP),
    ])
    assert [(x['state'], x['nonresponding'], x['restarted']) for x in out] == [
        ('queued', False, False), ('active', False, False)]


def test_the_announcement_says_the_state_not_a_ticking_clock(client_modules):
    """The phone panel's polite live region is said again only when the words change: never per poll for the time."""
    cases = [
        job(status='running', attempts=1, started_at=OLD, heartbeat_at=FRESH,
            progress={'stage': 'improving', 'tier': 0, 'objective_names': ['coverage'], 'elapsed_seconds': 40,
                      'search_elapsed_seconds': 30}),
        job(status='running', attempts=1, started_at=OLD, heartbeat_at=OLD, progress={'stage': 'preparing'}),
        job(status='queued', attempts=1, error_code='WORKER_LEASE_EXPIRED'),
        job(status='running', attempts=2, started_at=OLD, heartbeat_at=OLD, error_code='WORKER_LEASE_EXPIRED',
            progress={'stage': 'preparing'}),
        {'id': '', 'status': 'queued', 'revision': 0},
    ]
    out = node(client_modules, 'generation_options.js', (
        f"const now=Date.parse({json.dumps(NOW)}),w={json.dumps(UP)};"
        f"console.log(JSON.stringify({json.dumps(cases)}.map(j=>[m.generationAnnouncement(j,false,w,now),"
        "m.generationAnnouncement(j,false,w,now+1000)])));"))
    said = [first for first, _ in out]
    assert all(first == later for first, later in out[:1] + out[2:3] + out[4:]), out
    assert not {'used', 'left', '%'} & set(said[0].replace('.', ' ').split()) and '%' not in said[0]
    assert said[0].startswith('3/5 ') and 'Worker' not in said[0] and 'Restarted' not in said[0]
    assert said[1].endswith('Worker not responding')
    assert said[2] == 'Waiting for the scheduler to restart. Restarted · attempt 2'
    assert said[3].endswith('Worker not responding. Restarted · attempt 2')
    assert said[4] == 'Waiting for the scheduler to start'


def test_server_clock_offset_keeps_liveness_accurate_under_client_clock_skew(client_modules):
    """A browser clock ahead of or behind the server stays aligned to X-Server-Time when judging heartbeat staleness."""
    api = json.dumps((client_modules / 'api.js').as_uri())
    fresh_job = job(status='running', attempts=1, started_at=OLD, heartbeat_at=FRESH)
    stale_job = job(status='running', attempts=1, started_at=OLD, heartbeat_at=OLD)
    out = node(client_modules, 'generation_options.js', (
        f"const api=await import({api});"
        f"const serverTs=Date.parse({json.dumps(NOW)}),w={json.dumps(UP)};"
        # Browser clock 2 h ahead of server: calibrated via X-Server-Time, a fresh heartbeat stays active.
        "let fakeNow=serverTs+7200_000;Date.now=()=>fakeNow;"
        f"api.noteServerTime({json.dumps(NOW)},fakeNow);"
        f"const aheadFresh=m.generationLiveness({json.dumps(fresh_job)},w);"
        # Browser advances 65 s after last server response without a new heartbeat -> crosses 60 s max age -> stalled.
        "fakeNow+=65_000;"
        f"const aheadAfterTick=m.generationLiveness({json.dumps(fresh_job)},w);"
        # Browser clock 2 h behind server: a genuinely 10-min-old heartbeat is still caught as stalled.
        "fakeNow=serverTs-7200_000;"
        f"api.noteServerTime({json.dumps(NOW)},fakeNow);"
        f"const behindStale=m.generationLiveness({json.dumps(stale_job)},w);"
        "console.log(JSON.stringify([aheadFresh,aheadAfterTick,behindStale].map("
        "x=>({state:x.state,nonresponding:x.nonresponding,label:x.label,age:x.heartbeatAgeMs}))));"))
    assert out == [
        {'state': 'active', 'nonresponding': False, 'label': '', 'age': 10_000},
        {'state': 'stalled', 'nonresponding': True, 'label': 'Worker not responding', 'age': 75_000},
        {'state': 'stalled', 'nonresponding': True, 'label': 'Worker not responding', 'age': 600_000},
    ]
