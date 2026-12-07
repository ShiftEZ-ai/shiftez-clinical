"""Auto-schedule stop and resume (run card, D76): Stop when sits in Setup › Change as one line while the department's
conditions hold and a run sends stop options only when they differ; a run that stopped with a saved checkpoint offers
Continue (job.continue with the minutes chosen); why a search stopped is said once, in the solver receipt, in the contract's words
(GENERATION_STOP_REASONS); a run continued past a rule conflict says its breaks are must-fixes; a rules conflict says
where and when each cause is, offers each cause's smallest fix, and two choices (nothing goes on by itself). Results are real stored results
written by the worker (process_one with a scheduler), never browser edits; the server's own continue, conflict and
stop logic is tested in tests/test_autoschedule_stop_conditions.py and test_autoschedule_conflict_policy.py."""
import re

import pytest
from playwright.sync_api import expect
from sqlalchemy import update

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.api.serialization import JOB_RESULT_VISIBILITY
from apps.worker.main import (checkpoint_job, claim_job, finish_job, heartbeat_job, needs_more_time,
                              prepare_deferred_generation, prepare_generation_finish, process_one)
from packages.contracts.rule_catalogue import FIX_LIST_WORDS
from packages.contracts.schemas import GENERATION_CONFLICT_CHOICES, GENERATION_STOP_REASONS
from packages.domain import cp_sat
from packages.domain.rota_summary import generation_fix_lists
from .test_browser import auto_setup, open_rota, open_scheduling, sign_in, wait_run_created, browser, live_server  # noqa: F401
from .test_browser_autoschedule_budget import confirm
from .test_browser_autoschedule_live import STEP, rota, seen_done
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_autoschedule_review import _open, DESKTOP, FOUR, TWO

pytestmark = pytest.mark.browser


def _commands(page, kind):
    return page.expect_request(lambda r: r.url.endswith('/api/commands') and (r.post_data_json or {}).get('kind') == kind)


def _stored(h, w, make, checkpoint=False):
    """A generation run created through the API and finished by the worker with the result `make(snapshot)` builds."""
    h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=h.detail(w)['workspace']['revision'])
    assert process_one(h.app.state.engine, scheduler=lambda snapshot, **options: {
        'algorithm_version': snapshot['compiler_version'], 'input_fingerprint': snapshot['fingerprint'],
        'additions': [], 'removals': [], **make(snapshot)})
    if checkpoint:
        job_id = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id']
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Job, job_id)
            indexed = {key: value for key, value in row.read_metadata.items() if key != JOB_RESULT_VISIBILITY}
            db.execute(update(m.Job).where(m.Job.id == job_id).values(
                result={**row.result, 'resume_available': True, 'checkpointed': True},
                resume_state={'hint': [0]},
                resume_checkpoint={'key': 'private-checkpoint', 'hint': [0], 'has_solution': True},
                read_metadata=indexed, revision=m.Job.revision + 1))
    return h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]


def _claim_generation(h, w):
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation',
        'generation_options': {'on_conflict': 'report'}}, revision=h.detail(w)['workspace']['revision'])['job']
    engine = h.app.state.engine
    claim = retry_write(engine, claim_job)
    assert claim['id'] == job['id']
    prepare_deferred_generation(engine, claim, h.settings)
    return engine, claim


def _stopped(h, w, reason):
    engine, claim = _claim_generation(h, w)

    class CheckpointSaved(Exception):
        pass

    def save(state):
        assert retry_write(engine, lambda db: checkpoint_job(db, claim, state))
        compact = state.get('result') or {}
        if state.get('provisional') is False and compact.get('checkpointed') and compact.get('additions'):
            raise CheckpointSaved

    with pytest.raises(CheckpointSaved):
        cp_sat.generate(claim['input'], 3, deterministic=True, checkpoint=save)
    with transaction(engine) as db:
        row = db.get(m.Job, claim['id'])
        assert row.result is None and row.resume_checkpoint['result']['checkpointed']
        terminal = {**needs_more_time(row), 'stop_reason': reason, 'search_elapsed_seconds': 42,
                    'search_stop': {'reason': reason, 'search_seconds': 42, 'detail': ''}}
    prepared = prepare_generation_finish(engine, claim, terminal, None, progress=None, error_detail=None)
    assert retry_write(engine, lambda db: finish_job(db, {**claim, '_generation_finish': prepared}, terminal, None))
    job = h.get('coordinator', '/api/jobs/' + claim['id'])['job']
    assert job['result']['resume_available'] and job['result']['validation']['valid']
    assert job['result']['additions'] and not job['result']['score_completed']
    return job


def _clean(h, w):
    for job in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']:
        if job['status'] in ('queued', 'running'):  # left for no later test's worker
            h.command('coordinator', 'job.cancel', {'reason': 'Browser test clean-up'}, job['id'], job['revision'])


def test_stopped_run_finishes_while_the_rota_check_is_running(browser, cp_server, h):
    _check_stopped_run_without_fix_list(browser, cp_server, h, has_changes=True)


def test_stopped_run_with_no_changes_shows_one_outcome_when_fix_list_is_missing(browser, cp_server, h):
    _check_stopped_run_without_fix_list(browser, cp_server, h, has_changes=False)


def _check_stopped_run_without_fix_list(browser, cp_server, h, *, has_changes):
    assigned, extra = h.seed['people'][:2]
    w, (shift_id,) = rota(h, [(5, 8, [assigned])], name='Stop during a rota check')
    engine = h.app.state.engine
    check = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'},
                      revision=w['revision'])['job']
    assert retry_write(engine, claim_job)['id'] == check['id']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])['job']
    claim = retry_write(engine, claim_job)
    assert claim['id'] == job['id']
    prepare_deferred_generation(engine, claim, engine.get_execution_options()['rota_write_settings'])
    assert retry_write(engine, lambda db: heartbeat_job(db, claim, {'stage': 'finding'}))

    context, page = sign_in(browser, cp_server, 'coordinator', viewport=DESKTOP, color_scheme='light')
    try:
        open_rota(page, w['id'])
        # The running job opens the panel as it loads. Pressing the toggle can close it instead.
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()
        strip = page.locator('.app-footer .asl-strip')
        expect(strip.locator(STEP)).to_have_text('3/5 Searching')
        panel.get_by_role('button', name='Stop and keep best', exact=True).click()
        stopped = confirm(page, 'Stop and keep best', 'Stop and keep best', 'Keep the best schedule found')['job']
        assert stopped['id'] == job['id'] and stopped['search_control']['stop']

        # Hold finalisation until the footer has seen Scoring, with the rota check still running.
        assert retry_write(engine, lambda db: heartbeat_job(db, claim, {'stage': 'scoring'}))
        expect(strip.locator(STEP)).to_have_text('4/5 Scoring')
        shift = h.detail(w)['shifts'][0]
        result = {
            'status': 'candidate_feasible', 'solver_status': 'FEASIBLE', 'input_fingerprint': claim['input_fingerprint'],
            'stop_reason': 'operator_stop', 'search_stop': {'reason': 'operator_stop'},
            'score': None, 'score_completed': False,
            'validation': {'valid': True, 'error_count': 0, 'warning_count': 0, 'findings': [], 'coverage': []},
            'summary': {'required_places': 1, 'filled_places': 1,
                        'score_saved': {'score': 80, 'score_completed': False}},
            'additions': [{'shift_id': shift_id, 'participant': {
                'person_id': extra, 'start': shift['start'], 'end': shift['end']}}] if has_changes else [],
            'removals': [],
        }
        result.update(generation_fix_lists(claim['input'], result))
        assert result['fix_list_before']['summary']['must'] == result['fix_list_after']['summary']['must'] == 0
        assert retry_write(engine, lambda db: finish_job(db, claim, result, None))
        assert seen_done(page)['step'] == '5/5 Done'
        expect(strip).to_have_count(0)
        assert h.get('coordinator', '/api/jobs/' + check['id'])['job']['status'] == 'running'

        panel.get_by_role('button', name='Review latest result', exact=True).click()
        dialog = page.get_by_role('dialog', name='Auto-schedule results', exact=True)
        review = dialog.get_by_role('region', name='Review', exact=True)
        sentence = review.get_by_text(FIX_LIST_WORDS['generation_fallback'], exact=True)
        expect(sentence).to_be_visible()
        expect(sentence).to_have_count(1)
        expect(review.locator('.auto-outcome')).to_contain_text(FIX_LIST_WORDS['generation_fallback'])
        expect(review).to_contain_text('Run auto-schedule again')
        expect(review).not_to_contain_text('Nothing to change')
        expect(review).not_to_contain_text(re.compile('Nothing must be fixed', re.IGNORECASE))
        stats = review.get_by_role('group', name='Result')
        expect(stats.get_by_text('Score now', exact=True)).to_be_visible()
        expect(stats.get_by_text('Score', exact=True)).to_have_count(0)
    finally:
        context.close()
        _clean(h, w)


@pytest.mark.parametrize('view,scheme', FOUR)
def test_stop_when_is_one_line_until_changed_and_a_run_sends_only_a_change(browser, cp_server, h, view, scheme):
    w = h.shift(h.workspace(f"Stop when {view['width']} {scheme}"), people=[])['workspace']
    context, page, panel = _open(browser, cp_server, h, w, view, scheme)
    try:
        auto_setup(panel)
        stops = panel.get_by_role('group', name='Stop when')
        line = stops.locator('.rl-done .grow')
        toggle = stops.get_by_role('button', name='Change stop conditions')
        score = stops.get_by_role('spinbutton', name='Stop at score', exact=True)
        # The department's conditions: one line, the conditions closed under it.
        expect(line).to_have_text(re.compile(r'^After \d+ min, or \d+ s without improvement$'))
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        expect(score).to_be_hidden()
        # Run with them: the run sends none of its own (the department's are the server's).
        with _commands(page, 'job.create') as sent:
            panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
        assert 'generation_options' not in sent.value.post_data_json['payload']
        wait_run_created(page)
        job = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]
        h.command('coordinator', 'job.cancel', {'reason': 'Browser test: next run'}, job['id'], job['revision'])
        expect(panel.get_by_text('Auto-schedule cancelled', exact=True)).to_be_visible(timeout=15000)

        # Changed for this run: the line says it, the conditions stay open (no way to hide a changed one).
        auto_setup(panel)
        toggle.click()
        expect(toggle).to_have_attribute('aria-expanded', 'true')
        for name in ('Stop after no improvement', 'Stop when within (%)', 'Stop at score', 'Stop by'):
            expect(stops.get_by_label(name, exact=True)).to_be_visible()
        expect(stops.get_by_label('If rules conflict', exact=True)).to_have_value('report')
        score.fill('90')
        expect(line).to_have_text(re.compile(r', or at score 90$'))
        expect(toggle).to_be_hidden()
        # Stop by: a time already past today is refused before anything is sent.
        clock = stops.get_by_label('Stop by', exact=True)
        clock.fill('00:00')
        panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
        assert not clock.evaluate('(input) => input.checkValidity()')
        assert h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id'] == job['id']
        clock.fill('')
        # Continue with fewest broken rules warns that every broken rule is a must-fix.
        stops.get_by_label('If rules conflict', exact=True).select_option('continue_flagged')
        expect(stops.get_by_text('Every broken rule is a must-fix and blocks publishing until fixed.')).to_be_visible()
        expect(line).to_contain_text(GENERATION_CONFLICT_CHOICES['continue_flagged'].lower())
        # The setup's one line says the changed conditions once the fields close.
        panel.locator('.auto-body > .rl-done').get_by_role('button', name='Done', exact=True).click()
        expect(panel.locator('.auto-body > .rl-done')).to_contain_text('stops after')
        with _commands(page, 'job.create') as sent:
            panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
        options = sent.value.post_data_json['payload']['generation_options']
        assert options['target_score'] == 90 and options['on_conflict'] == 'continue_flagged'
        assert options['target_gap_percent'] is None and options['stop_by'] is None
        wait_run_created(page)
    finally:
        context.close()
        _clean(h, w)


@pytest.mark.parametrize('view,scheme', TWO)
def test_a_stopped_run_with_a_checkpoint_continues_for_the_minutes_chosen(browser, cp_server, h, view, scheme):
    w = h.shift(h.workspace(f"Resume {view['width']} {scheme}"), people=[])['workspace']
    job = _stopped(h, w, 'operator_stop')
    context, page, panel = _open(browser, cp_server, h, w, view, scheme)
    try:
        card = panel.get_by_role('region', name='Best found before it stopped')
        expect(card).to_be_visible()
        expect(panel.locator('.solver-receipt')).to_contain_text('Stop reason: ' + GENERATION_STOP_REASONS['operator_stop'])
        expect(panel.get_by_role('button', name='Review latest result', exact=True)).to_be_visible()  # its review
        more = card.get_by_role('textbox', name='More search time', exact=True)
        more.fill('4')
        go = panel.get_by_role('button', name='Continue for 4 min', exact=True)
        expect(go).to_have_class(re.compile(r'\bsecondary\b'))  # Apply stays primary for a validated proposal
        go.click()
        dialog = page.get_by_role('dialog', name='Continue auto-schedule', exact=True)
        dialog.get_by_label('Reason', exact=True).fill('More time for the stopped run')
        with _commands(page, 'job.continue') as sent:
            dialog.get_by_role('button', name='Continue', exact=True).click()
        # The command must continue the run with its saved preparation and the minutes chosen.
        assert sent.value.post_data_json['target_id'] == job['id']
        assert sent.value.post_data_json['payload']['minutes'] == 4
        assert sent.value.post_data_json['payload']['reason'] == 'More time for the stopped run'
        wait_run_created(page)
        next_job = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]
        assert next_job['continuation']['from_job_id'] == job['id'] and next_job['search_control']['minutes'] == 4
        with transaction(h.app.state.engine) as db:
            continued = db.get(m.Job, next_job['id'])
            assert continued.resume_state and continued.resume_checkpoint['provisional'] is False
            assert continued.resume_checkpoint['result']['checkpointed']
    finally:
        context.close()
        _clean(h, w)


@pytest.mark.parametrize('view,scheme', TWO)
def test_why_a_search_stopped_is_said_in_the_contract_words(browser, cp_server, h, view, scheme):
    """An older run keeps its reason and Continue even when its proposed edits are private."""
    w = h.shift(h.workspace(f"Stop reasons {view['width']} {scheme}"), people=[])['workspace']
    context, page, panel = _open(browser, cp_server, h, w, view, scheme)
    try:
        # A proven model cannot improve with more search, so it offers no best-so-far card (#34).
        for reason in sorted(set(GENERATION_STOP_REASONS) - {'optimal', 'model_proven', 'cancelled', 'conflict'}):
            _stored(h, w, lambda _: {'status': 'candidate_with_gaps', 'stop_reason': reason,
                'search_stop': {'reason': reason, 'search_seconds': 42, 'detail': ''}}, checkpoint=True)
            page.reload()
            open_scheduling(page)
            open_rota(page, w['id'])
            expect(panel.get_by_role('region', name='Best found before it stopped')).to_have_count(0)
            expect(panel.get_by_role('button', name='Show proposal on grid', exact=True)).to_have_count(0)
            expect(panel.get_by_role('button', name=re.compile('^Continue for '))).to_have_class(re.compile(r'\bprimary\b'))
            expect(panel.locator('.solver-receipt')).to_have_count(1)  # said once
            expect(panel.locator('.solver-receipt')).to_contain_text('Stop reason: ' + GENERATION_STOP_REASONS[reason])
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', TWO)
def test_the_receipt_lists_each_priority_stage_with_its_proof(browser, cp_server, h, view, scheme):
    """Each stage the engine searched, in its order, with the contract's name and stop words; Best proven only for a
    proven stage; no worker count; a run that placed nothing lists no stage."""
    w = h.shift(h.workspace(f"Stage receipt {view['width']} {scheme}"), people=[])['workspace']
    stage = {'value': 0, 'stopped_without_improvement': False}
    _stored(h, w, lambda _: {'status': 'candidate_with_gaps', 'solver_status': 'FEASIBLE', 'solver_workers': 8,
        'validation': {'valid': False, 'error_count': 1},
        'stop_reason': 'time_limit', 'search_stop': {'reason': 'time_limit', 'search_seconds': 42, 'detail': ''},
        'objectives': [
            {**stage, 'tier': 0, 'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
            {**stage, 'tier': 1, 'name': 'weighted', 'proven_optimal': False, 'search_status': 'FEASIBLE'}]}, checkpoint=True)
    context, page, panel = _open(browser, cp_server, h, w, view, scheme)
    try:
        receipt = panel.locator('.solver-receipt')
        expect(receipt).to_have_count(1)
        rows = receipt.locator('.stage-receipt li')
        expect(rows).to_have_count(2)
        for i, words in enumerate((('Required cover', GENERATION_STOP_REASONS['optimal'], 'Best proven'),
                                   ('Schedule score', GENERATION_STOP_REASONS['time_limit'], 'A better one may exist'))):
            for part in words:
                expect(rows.nth(i)).to_contain_text(part)
        expect(rows.nth(1)).not_to_contain_text('Best proven')
        expect(receipt).not_to_contain_text('worker')
        expect(receipt.locator('.badge').first).to_have_text(re.compile('^(OPTIMAL|FEASIBLE|INFEASIBLE|UNKNOWN)$'))
        # Issue 2469: a run that placed nothing measured no stage, so no score row and no "A better one may exist".
        _stored(h, w, lambda snapshot: {'status': 'requirements_conflict', 'solver_status': 'INFEASIBLE', 'on_conflict': 'report',
            'stop_reason': 'conflict', 'search_stop': {'reason': 'conflict', 'search_seconds': 3, 'detail': ''},
            'summary': {'open_places_count': 1, 'sessions_affected': 1}, 'objectives': [
                {**stage, 'tier': 1, 'name': 'weighted', 'value': None, 'proven_optimal': False, 'search_status': 'NOT_RUN'}]})
        page.reload()
        open_scheduling(page)
        open_rota(page, w['id'])
        expect(receipt).to_have_count(1)
        expect(receipt).to_contain_text('INFEASIBLE')
        expect(receipt).to_contain_text('no score: nothing placed')
        expect(receipt.locator('.stage-receipt')).to_have_count(0)
        expect(receipt).not_to_contain_text('Schedule score')
        expect(receipt).not_to_contain_text('A better one may exist')
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', TWO)
def test_a_run_continued_past_a_conflict_says_its_breaks(browser, cp_server, h, view, scheme):
    w = h.shift(h.workspace(f"Breaks {view['width']} {scheme}"), people=[])['workspace']
    shift = h.detail(w)['shifts'][0]['id']
    _stored(h, w, lambda snapshot: {'status': 'candidate_with_gaps', 'on_conflict': 'continue_flagged',
        'breaks': [{'rule_id': None, 'session_id': shift, 'person_id': None}, {'rule_id': None, 'session_id': shift, 'person_id': None}],
        'search_stop': {'reason': 'plateau', 'search_seconds': 12, 'detail': ''},
        'validation': {'valid': False, 'error_count': 2, 'warning_count': 0, 'findings': [], 'coverage': []}, 'summary': {}})
    context, page, panel = _open(browser, cp_server, h, w, view, scheme)
    try:
        review = panel.get_by_role('region', name='Review')
        expect(review.locator('.auto-breaks')).to_have_text('Continued past 2 rule conflicts · each blocks publishing until fixed')
        expect(panel.locator('.solver-receipt')).to_have_count(1)  # the run card's, not again in its review
        expect(panel.locator('.solver-receipt')).to_contain_text('Stop reason: ' + GENERATION_STOP_REASONS['plateau'])
    finally:
        context.close()


@pytest.mark.parametrize('view,scheme', TWO)
def test_a_rules_conflict_offers_each_cause_its_smallest_fix_and_two_choices(browser, cp_server, h, view, scheme):
    one_a_day = h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, exception=True)['id']
    cap = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'})['id']
    rest = h.policy({'kind': 'min_rest', 'hours': 11})['id']
    person = h.seed['people'][0]
    w = h.shift(h.workspace(f"Conflict {view['width']} {scheme}"), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    shifts = sorted(h.detail(w)['shifts'], key=lambda s: s['start'])
    first, second = shifts[0], shifts[1]
    day = lambda s: s['start'][:10]

    def decision(kind, rule=None, s=first, **extra):
        return {'kind': kind, 'rule_id': rule, 'person_id': person if kind == 'person_exception' else None,
                'person_ids': [person] if kind in ('person_exception', 'propose_cap_change') else [], 'session_ids': [s['id']],
                'starts_on': day(s), 'ends_on': day(s), 'requires_approval': kind != 'leave_open', **extra}

    def cause(key, message, rules, decisions, s):
        return {'key': key, 'message': message, 'requirements': [{'kind': 'policy', 'rule_id': r, 'name': n, 'safety': safe} for r, n, safe in rules],
                'evidence': {'complete': True, 'required_places': 2, 'maximum_possible': 1, 'message': ''}, 'decisions': decisions,
                'session_ids': [s['id']], 'service_ids': s.get('service_ids') or [], 'starts_on': day(s), 'ends_on': day(s)}
    conflict = {'strict_status': 'INFEASIBLE', 'explanation_status': 'INFEASIBLE', 'proven': True, 'message': 'These rules cannot all be met.',
        'causes': [cause('a', 'One duty a day leaves the clinic short', [(one_a_day, 'One duty a day', False), (cap, 'Weekly cap', False)],
                         [decision('person_exception', one_a_day), decision('leave_open'), decision('open_rule', one_a_day)], first),
                   cause('b', 'The weekly cap leaves Monday short', [(cap, 'Weekly cap', False)], [decision('propose_cap_change', cap, second)], second),
                   cause('c', 'Rest between duties leaves Monday short', [(rest, 'Minimum rest', True)],
                         [decision('propose_cap_change', rest, second), decision('leave_open', s=second)], second)]}
    job = _stored(h, w, lambda snapshot: {'status': 'requirements_conflict', 'on_conflict': 'report', 'stop_reason': 'conflict', 'resume_available': True,
        'search_stop': {'reason': 'conflict', 'search_seconds': 3, 'detail': conflict['message']}, 'conflict': conflict,
        'summary': {'open_places_count': 2, 'sessions_affected': 2}}, checkpoint=True)
    context, page, panel = _open(browser, cp_server, h, w, view, scheme)
    sent = []

    def refuse(route):  # what each choice would start, without starting it (the card stays to try the next)
        body = route.request.post_data_json or {}
        if body.get('kind') in ('job.create', 'job.continue'):
            sent.append(body['payload'])
            route.fulfill(status=503, json={'error': {'code': 'CATALOGUE_BUSY', 'message': 'The system is busy, so this change was not saved. Try again.'}})
        else:
            route.continue_()
    try:
        clash = panel.get_by_role('region', name='Clash')
        expect(clash).to_be_visible()
        # Where and when the first cause is; its own fixes: an exception for the person, and leaving the place open.
        expect(clash.locator('.clash-where')).to_contain_text(re.compile(r'\b' + str(int(day(first)[8:])) + r' Oct'))
        decisions = clash.locator('ul.decisions').first
        expect(decisions.get_by_role('button', name='Allow an exception…', exact=True)).to_be_visible()
        expect(decisions.get_by_role('button', name='Leave as open place', exact=True)).to_be_visible()
        # Each further cause: its smallest fix, one button; never a relax for a safety rule.
        causes = clash.locator('ul.clash-causes > li')
        expect(causes).to_have_count(2)
        expect(causes.nth(0)).to_contain_text('The weekly cap leaves Monday short')
        expect(causes.nth(0).get_by_role('button', name='Allow for this rota…', exact=True)).to_be_visible()
        expect(causes.nth(1).get_by_role('button', name='Allow for this rota…', exact=True)).to_have_count(0)
        expect(causes.nth(1).get_by_role('button', name='Leave as open place', exact=True)).to_be_visible()
        causes.nth(0).get_by_role('button', name='Allow for this rota…', exact=True).click()
        relax = page.get_by_role('dialog', name='Allow for this rota')
        expect(relax).to_be_visible()
        page.keyboard.press('Escape')
        expect(relax).to_have_count(0)

        # The two choices, nothing started by itself; Fill everything else (the primary) warns that every break blocks
        # publishing and continues this run (job.continue: the server flags every break).
        assert h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id'] == job['id']
        choices = panel.get_by_role('region', name='Rules conflict')
        expect(choices.get_by_role('button', name='Stop and fix rules', exact=True)).to_be_visible()
        expect(choices).to_contain_text('Every broken rule is a must-fix and blocks publishing until fixed.')
        fill = choices.get_by_role('button', name='Fill everything else', exact=True)
        expect(fill).to_have_class(re.compile(r'\bprimary\b'))
        expect(panel.get_by_role('button', name='Fill everything else', exact=True)).to_have_count(1)  # one way on, not two
        expect(panel.get_by_role('button', name=GENERATION_CONFLICT_CHOICES['continue_flagged'], exact=True)).to_have_count(0)
        page.route(cp_server + '/api/commands', refuse)
        for press in (lambda: fill.click(),  # Leave as open place is the same way on, from its cause
                      lambda: panel.get_by_role('region', name='Clash').locator('ul.decisions').first.get_by_role('button', name='Leave as open place', exact=True).click()):
            with _commands(page, 'job.continue') as continued:
                press()  # no dialog: the press is the choice, recorded as the run's reason
            assert continued.value.post_data_json['target_id'] == job['id']
            assert continued.value.post_data_json['payload'] == {'reason': 'Chosen: Fill everything else (broken rules flagged Must fix)'}
            expect(page.get_by_role('dialog')).to_have_count(0)
            expect(panel.get_by_role('region', name='Rules conflict')).to_be_visible()  # the refused start leaves the card
        assert len(sent) == 2  # nothing started
        # Stop and fix rules opens this rota's rules beside the schedule.
        panel.get_by_role('region', name='Rules conflict').get_by_role('button', name='Stop and fix rules', exact=True).click()
        expect(page.get_by_role('dialog', name='Rules in this rota', exact=True)).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
        _clean(h, w)
