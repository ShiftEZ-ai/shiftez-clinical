"""What v0.1.4 stored about an open rota is out of date after #4592, also where the rota's inputs did not change.

A trainee is one only by a rank that ended after the draft was made. The rule on continuity names the person, not the
rank, so nothing in the stored inputs says that the answer is another one now: only the engine numbers do.
"""
from contextlib import contextmanager
from functools import partial

import pytest

from apps.worker import main as worker
from packages.domain import supervision_continuity
from packages.domain.cp_sat import generate
from .test_blank_strength_stored import breaches, numbered, stored
from .test_generation_superseded_apply import apply
from .test_template_scheduler_audit import use_cp_sat

WEEKS = (('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'), ('2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00'))


@contextmanager
def version_0_1_4(patch):
    """Its engine numbers, and its reading: whoever is a trainee by either list counts."""
    with numbered(patch, 'manual-core-77', 'cp-sat-77', 'bounded-greedy-55') as past:
        past.setattr(supervision_continuity, '_trainee_ranks', lambda data, policy: data)
        yield


def paired_rota(h, *, open_place=False):
    """One pairing in each of two weeks, a rule that asks for just that, and then the rank ends."""
    trainee, supervisor = h.seed['people'][0], h.seed['people'][2]
    rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']
    h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank['id'], 'starts_on': '2020-01-01'})
    duty = h.configure('assignment_types', {'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01', 'definition': {
        'maximum_duration_minutes': 960, 'supervision': {'trainee_category_ids': [rank['id']], 'require_pairing': False,
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': None}}})['record']
    rule = h.policy({'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 7, 'same_supervisor': False}, {'person_id': trainee})
    rota = h.workspace('Synthetic two weeks', '2026-10-04', '2026-10-18')
    for start, end in WEEKS:
        seats = [{'person_id': pid, 'start': start, 'end': end} for pid in (supervisor, trainee)]
        rota = h.shift(rota, start, end, typ=duty['id'], people=[seats[0], {**seats[1], 'supervisor_person_id': supervisor}])['workspace']
    if open_place:
        rota = h.shift(rota, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[])['workspace']
    now = next(row for row in h.get('admin', '/api/catalogues?include=categories')['categories'] if row['id'] == rank['id'])
    h.configure('categories', {'name': rank['name'], 'starts_on': '2020-01-01', 'ends_on': '2026-10-01'}, now['id'], now['revision'])
    return h.detail(rota)['workspace'], rule


def test_a_stored_check_is_out_of_date_and_says_the_breach_when_asked_again(h, monkeypatch):
    with version_0_1_4(monkeypatch):
        rota, rule = paired_rota(h)
        assert not breaches(h.lifecycle(rota, 'validate')['validation']['findings'], rule)
        rota = h.detail(rota)['workspace']
        assert rota['validation_current'] is True
    assert stored(h, rota)[1]['engine_version'] == 'manual-core-77'
    assert h.detail(rota)['workspace']['validation_current'] is False
    assert breaches(h.lifecycle(rota, 'validate')['validation']['findings'], rule) == {'SUPERVISION_CONTINUITY'}


@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
def test_a_finished_auto_schedule_result_is_never_applied(h, monkeypatch, engine):
    if engine == 'cp_sat':
        use_cp_sat(h)
    with version_0_1_4(monkeypatch):
        rota, _ = paired_rota(h, open_place=True)
        job = h.command('coordinator', 'job.create', {'workspace_id': rota['id'], 'kind': 'generation',
                        'generation_options': {'mode': 'fill_gaps'}}, revision=rota['revision'])['job']
        options = {'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}
        assert worker.process_one(h.app.state.engine, settings=h.settings, **options)
        job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
        assert job['status'] == 'succeeded' and job['result']['additions'] and job['result_stale'] is False, job.get('error_code')
    assert h.get('coordinator', '/api/jobs/' + job['id'])['job']['result_stale'] is True
    assert apply(h, h.detail(rota)['workspace'], job, status=409)['error']['code'] == 'STALE_SCHEDULER'


@pytest.mark.parametrize('updated', [False, True])
def test_a_trial_of_a_rule_has_to_be_run_once_more(h, monkeypatch, updated):
    use_cp_sat(h)

    def activate(proposal, job):
        reply = h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review', 'check_job_ids': [job['id']]},
                          proposal['id'], proposal['revision'], status=(200, 409, 422))
        return (reply.get('error') or {}).get('code')

    with version_0_1_4(monkeypatch):
        rota, _ = paired_rota(h)
        proposal = h.command('coordinator', 'policy.create', {
            'name': 'Synthetic proposal', 'owner': 'Test policy owner', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
            'definition': {'rule': {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}, 'severity': 'mandatory'}})['record']
        job = h.command('approver', 'job.create', {'workspace_id': rota['id'], 'kind': 'feasibility', 'rule_changes': [
            {'policy_id': proposal['id'], 'expected_revision': proposal['revision']}]}, revision=rota['revision'])['job']
        assert worker.process_one(h.app.state.engine, settings=h.settings)
        if not updated:
            assert activate(proposal, job) is None
    if updated:
        assert activate(proposal, job) == 'RULE_CHECK_REQUIRED'


def test_a_published_rota_stays_as_it_is(h, monkeypatch):
    with version_0_1_4(monkeypatch):
        rota, rule = paired_rota(h)
        h.publish(rota)
        [publication] = h.get('coordinator', '/api/publications')['publications']
        issued = h.get('coordinator', f"/api/publications/{publication['id']}")
    before = stored(h, rota)
    after = h.get('coordinator', f"/api/publications/{publication['id']}")
    assert h.detail(rota)['workspace']['status'] == 'published' and stored(h, rota) == before
    assert after['snapshot'] == issued['snapshot'] and after['original_validation'] == issued['original_validation']
    assert not breaches(after['original_validation']['findings'], rule)
