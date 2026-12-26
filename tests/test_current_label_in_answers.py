"""The current label for people who have left, also in withdrawn or issued rota changes, finished runs and the inbox.

Each answer is made on a copy: the stored change, run and notification stay as they were."""
import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import inspect
import sys
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event, select

from apps.api import main, models as m
from apps.api.db import transaction
from apps.api.services import former_staff, notification_names as names
from apps.api.services.audit_log import former_staff_label
from apps.api.services.common import neutral_notification_title
from apps.api.serialization import CANDIDATE_EVIDENCE_REF
from apps.worker import main as worker
from packages.contracts.tenancy import JOB_PAYLOADS
from packages.domain.candidate_evidence import candidate_evidence
from .api_command_cases import at
from .governance_support import identity
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS
from .outbox_support import process_one_after_undo
from .test_former_staff_label import FIRST, STAYS, leave, person
from .test_leave_disclosure import setting
from .test_leave_wording_everywhere import PERIOD, kinds_named, table, world  # noqa: F401
from .test_perf5_edit_reply import merge_setup, queued_preview
from .test_published_changes import change
from .test_staff_swaps import _build_source_pair, fixed_clock  # noqa: F401
from .test_swap_name_privacy import SUFFIX, published_swap

# A changed row of a Fix list patch says the new sentence only: no person's id is beside the name.
PATCH = {'base': '0' * 64, 'result': '1' * 64, 'rows': {'cause': {'in': {'sentence': {'set': FIRST + ' needs more duties.'}}}}, 'place': []}
BACKENDS = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
SECOND = 'Synthetic Zebedee and Sons'  # " and " also joins the two names of a swap


def named_people(h):
    people = h.seed['people'][:3]
    for ident, name in zip(people, (FIRST, SECOND, STAYS)):
        person(h, ident, display_name=name)
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'target', 'amount': 10, 'period': 'rota', 'tolerance_percent': 0,
              'tolerance_units': 0}, severity='advisory')  # everybody misses it, so a check names each of them
    return people


def saved(h, model, ident, *fields):
    with transaction(h.app.state.engine) as db:
        row = db.get(model, ident)
        return json.dumps([getattr(row, field) for field in fields], sort_keys=True, default=str)


@pytest.mark.parametrize('state', ['withdrawn', 'issued'])
def test_changes_that_are_no_longer_open(h, state):
    people = named_people(h)
    workspace = h.shift(h.workspace(), people=people[:2])['workspace']
    publication = h.publish(h.shift(workspace, at(6), at(6, '12:00'), people=people[1:2])['workspace'])['publication_id']
    shift = next(row for row in h.get('coordinator', f'/api/publications/{publication}')['snapshot']['shifts'] if len(row['participants']) == 2)
    slot = next(row['id'] for row in shift['participants'] if row['person_id'] == people[0])
    changed = change(h, publication, shift, assignment_id=slot, person_id=people[2])
    if state == 'withdrawn':
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, changed['workspace']['id']).archived_at = m.now()
    else:
        sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review this cover'}, target=publication,
                         revision=changed['workspace']['revision'])
        h.lifecycle(h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace'], 'publish')
    path = f'/api/publications/{publication}/pending-changes'
    assert FIRST in h.client('coordinator').get(path).text
    before = saved(h, m.Workspace, changed['workspace']['id'], 'validation')
    label = leave(h, people[0])
    for role in ('coordinator', 'approver', 'admin', 'auditor'):
        text = h.client(role).get(path).text
        assert FIRST not in text and label in text, role
        assert SECOND in text, role
    assert FIRST in before and saved(h, m.Workspace, changed['workspace']['id'], 'validation') == before


@BACKENDS
def test_the_current_label_and_the_general_leave_words(h, request):
    """Somebody has left who was on leave in a published rota, with a rule for them alone. A reader outside planning gets the
    label and, where the department hides the kind of leave, the general words for it."""
    ident = h.seed['people'][0]
    person(h, ident, display_name=FIRST)
    made = request.getfixturevalue('world')
    answers = {name: table(made)[name] for name in ('published rota', 'coverage', 'waiting changes', 'schedule', 'timeline', 'person timeline')}
    setting(h, 'none')

    def read(role):
        found = {}
        for name, (path, params) in answers.items():
            reply = h.client(role).get(path, params=params)
            assert reply.status_code == 200, (role, name)
            found[name] = reply.json()
        return found
    before = {role: read(role) for role in ('auditor', 'coordinator')}
    assert all(any(FIRST in json.dumps(answer) for answer in found.values()) for found in before.values())
    alone = [row for row in before['auditor']['published rota']['original_validation']['fix_list_context']['sources'].values() if row['who_label'] == FIRST]
    assert alone and 'on leave or away' in json.dumps(before['auditor']['waiting changes'])
    label = leave(h, ident)
    for role, was in before.items():
        for name, answer in read(role).items():
            text = json.dumps(answer, ensure_ascii=False)
            assert FIRST not in text and label in text, (role, name)
            kinds = set(kinds_named(answer))
            assert 'on leave or away' in text or (role, name) != ('auditor', 'waiting changes')
            assert bool(kinds) == bool(set(kinds_named(was[name]))) and not (kinds and role == 'auditor'), (role, name)


HELPERS = {'with_current_labels', 'checked', 'published_check', 'publication_checks', 'of_run', 'of_job_reply', 'of_reply'}
# Who else makes an answer with the helper, and the test that reads it.
READ_ELSEWHERE = {
    'job_detail': 'test_a_finished_run_and_its_parts', 'job_status': 'test_each_kind_of_job_about_a_rule_for_one_person',
    'job_reconciliation': 'test_what_changed_since_a_run',
    'job_input_changes': 'test_former_staff_history.test_what_changed_since_a_run_holds_no_removed_details', 'job_evidence': 'test_a_finished_run_and_its_parts',
    'operation': 'test_a_job_in_the_reply_to_a_command', 'receipt_result': 'test_a_job_in_the_reply_to_a_command',
    'pending': 'test_changes_that_are_no_longer_open',
    'download': 'test_former_staff_label.test_published_answers_and_downloads_show_the_current_label',
}
# Rotas that are still being planned have a rule of their own (former_staff.published_check).
NOT_PUBLISHED = {('/api/workspaces/{workspace_id}', state) for state in ('draft', 'submitted')} | {
    ('/api/workspaces/{workspace_id}/review', state) for state in ('draft', 'submitted')}


def callers():
    """The functions of the API that make an answer with the helper. A function inside another counts for itself only."""
    found = set()
    for path in Path(names.__file__).parents[1].rglob('*.py'):
        if path.name == 'former_staff.py' or not any(name in (source := path.read_text(encoding='utf-8')) for name in HELPERS) or 'former_staff' not in source:
            continue
        todo = [(ast.parse(source), '')]
        while todo:
            node, inside = todo.pop()
            if isinstance(node, ast.Call) and getattr(node.func, 'attr', getattr(node.func, 'id', '')) in HELPERS:
                found.add(inside)
            inner = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else inside
            todo += [(child, inner) for child in ast.iter_child_nodes(node)]
    return found


def test_no_answer_of_any_route_has_an_earlier_name(h, request, monkeypatch):
    """The whole answer is searched, every level, texts and keys, so a new shape or a new place cannot be missed."""
    ident = h.seed['people'][0]
    person(h, ident, display_name=FIRST)
    made = request.getfixturevalue('world')
    monkeypatch.setattr(main, 'asset_url', lambda *_: '/assets/print.css')
    leave(h, ident)
    called, real = set(), former_staff.with_current_labels

    def watched(db, value, people, **more):
        frame = sys._getframe(1)
        while frame.f_code.co_filename == former_staff.__file__:
            frame = frame.f_back
        called.add(frame.f_code.co_name)
        return real(db, value, people, **more)
    monkeypatch.setattr(former_staff, 'with_current_labels', watched)
    ids = {'publication_id': made.publication, 'person_id': ident, 'shift_id': made.shift, 'request_id': made.request, 'result_id': made.comparison}
    more = {'/api/benchmark': {'workspace': made.submitted}, '/api/fairness/sessions': {'person_id': ident}, '/api/policies/applies': {'person_id': ident},
            '/api/search/references': {'collection': 'people', 'kind': 'people', 'q': 'Staff'},
            '/api/reports/{publication_id}': {'format': 'print', 'on': '2026-10-05', 'layout': 'week'},
            '/api/workspaces/{workspace_id}/parts': {**PERIOD, 'part': 'validation'},
            '/api/bulk/rows': {'query': json.dumps({'selection': {'collection': 'people'}, 'limit': 50})}}
    issued = {**ids, 'shift_id': h.detail(made.issued)['shifts'][0]['id']}
    states, found, count = {'draft': made.draft, 'submitted': made.submitted, 'published': made.issued}, set(), 0
    days = {'draft': '2026-10-12', 'submitted': '2026-10-19', 'published': '2026-10-05'}  # their duty in each rota
    for route, spec in GET_EXPECTATIONS.items():
        roles = [role for role in ('coordinator', 'auditor', 'admin') if spec.expected_status(role) == 200]
        if route in ('/api/events', '/api/openapi.json', '/api/contracts') or not set(re.findall(r'{(\w+)}', route)) <= {*ids, 'workspace_id', 'day'}:
            continue
        for role in roles[:2]:
            for state in states if '{workspace_id}' in route else ('',):
                reply = h.client(role).get(route.format_map({**(issued if state == 'published' else ids), 'workspace_id': states.get(state), 'day': days.get(state)}), params={**spec.params, **more.get(route, {}),
                    **(PERIOD if 'start' in spec.params else {}), **({'other_id': made.issued} if route.endswith('/compare') else {})})
                count += reply.status_code == 200
                if FIRST in reply.text:
                    found.add((route, state))
    for fmt in ('diagnostics_csv', 'diagnostics_html'):
        for role in ('coordinator', 'auditor'):
            reply = h.client(role).get(f'/api/reports/{made.publication}', params={'format': fmt})
            assert reply.status_code == 200, (role, fmt, reply.text)
            assert FIRST not in reply.text, (role, fmt)
    assert found == NOT_PUBLISHED
    assert count > 150
    assert callers() - called == set(READ_ELSEWHERE), 'Read the new answer here, or name its own test'


@BACKENDS
def test_a_colleague_on_the_same_rota(h):
    """Staff get the current label, and nothing of the saved check but whether the rota was valid."""
    people = named_people(h)
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties',
              'comparison': 'minimum', 'amount': 3}, {'person_id': people[0]}, severity='advisory')
    identity(h, 'staff_two', ['staff'], people[1])
    publication = h.publish(h.shift(h.workspace(), people=people[:2])['workspace'])['publication_id']
    paths = [f'/api/publications/{publication}', f'/api/publications/{publication}/coverage', f'/api/reports/{publication}?format=csv',
             '/api/schedule/sessions?start=2026-10-04&end=2026-10-11&include_colleagues=true']
    before = [h.client('staff_two').get(path) for path in paths]
    assert {reply.status_code for reply in before} == {200} and FIRST in before[-1].text  # the schedule names colleagues
    assert FIRST in json.dumps(h.get('auditor' if 'auditor' in h.seed['identities'] else 'approver', paths[0])['original_validation']['fix_list_context']['sources'])
    leave(h, people[0])
    for path in paths:
        reply = h.client('staff_two').get(path)
        assert reply.status_code == 200 and FIRST not in reply.text and 'fix_list_context' not in reply.text, path
    assert h.get('staff_two', paths[0])['original_validation'].keys() == {'valid_at_publication'}


@BACKENDS
def test_a_finished_run_and_its_parts(h):
    people = named_people(h)
    h.policy({'kind': 'max_hours', 'hours': 3, 'window': 'week'})
    workspace = h.shift(h.workspace(), people=people[:2])['workspace']
    workspace = h.shift(workspace, at(6), at(6, '12:00'), people=[])['workspace']
    run = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'}, revision=workspace['revision'])['job']['id']
    for _ in range(4):
        process_one_after_undo(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, run)
        assert job.status == 'succeeded'
        turn = {'pool': {'goal_id': 'synthetic', 'supervisor_person_id': None}, 'person_id': people[0], 'tier': 1, 'rank_category_id': None,
                'prior': 0, 'earlier': 0, 'turns': 1, 'links': []}
        # A run keeps its evidence only where a place stays open: make it for this one, as the solver does.
        evidence = [candidate_evidence(job.input_snapshot, ident, job.input_snapshot['shifts'][0]) for ident in people]
        assert FIRST not in json.dumps(evidence)  # codes and ids only; a row with words is read all the same
        evidence.append({**evidence[0], 'exclusions': [{'code': 'SYNTHETIC', 'detail': {'message': f'{FIRST} and {SECOND} are away'}}]})
        job.result = {**{key: value for key, value in job.result.items() if key != CANDIDATE_EVIDENCE_REF}, 'candidate_evidence': evidence, 'validation': {
            **job.result['validation'], 'fix_list_delta': {**job.result['validation'].get('fix_list_delta', {}), 'lean_patch': PATCH}, 'ranked_turns': {'decision': 'proven', 'reason': 'OPTIMAL', 'rows': [turn]}}}
    path = '/api/jobs/' + run
    details, parts = (path, path + '?full=true'), (path + '/status', path + '/evidence', path + '/ranked-turns', '/api/jobs?workspace_id=' + workspace['id'])
    evidence, turns = (h.get('coordinator', part) for part in parts[1:3])
    assert people[0] in {row['person_id'] for row in evidence['candidates']} and turns['rows'][0]['person_id'] == people[0]
    kept = {part: h.client('coordinator').get(part).text for part in details}
    assert all(FIRST in text and SECOND in text for text in kept.values()) and FIRST in json.dumps(evidence)
    assert 'lean_patch' in kept[details[1]]
    before = saved(h, m.Job, run, 'result', 'result_summary', 'input_snapshot')
    label = leave(h, people[0])
    for role in ('coordinator', 'admin'):
        for part in details:
            text = h.client(role).get(part).text
            assert FIRST not in text and label in text and SECOND in text and 'lean_patch' not in text, (role, part)
            assert json.loads(text)['job']['proposal_identity'] == json.loads(kept[part])['job']['proposal_identity']
        for part in parts:
            reply = h.client(role).get(part)
            assert reply.status_code == 200 and FIRST not in reply.text, (role, part)
            assert not part.endswith('/evidence') or f'{label} and {SECOND} are away' in reply.text
    assert saved(h, m.Job, run, 'result', 'result_summary', 'input_snapshot') == before


@BACKENDS
@pytest.mark.parametrize('left_first', [True, False])
def test_a_job_in_the_reply_to_a_command(h, left_first):
    """Discarding a finished run, and cancelling a check that was faster, hand back the job with its result. So do the same
    request sent again and its receipt, also one from before the person left."""
    people = named_people(h)
    runs = {kind: start_job(h, kind, *people[:2])['id'] for kind in ('generation', 'validation')}
    assert h.process_jobs()
    label = leave(h, people[0]) if left_first else FIRST
    before = {kind: saved(h, m.Job, run, 'result') for kind, run in runs.items()}
    assert all(FIRST in text for text in before.values())
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Job, runs['generation']).revision
    bodies = [{'kind': 'job.dismiss', 'target_id': runs['generation'], 'expected_revision': revision, 'payload': {'reason': 'Synthetic'}},
              {'kind': 'job.cancel', 'target_id': runs['validation'], 'payload': {'reason': 'Synthetic', 'only_if_queued': True}}]
    keys = [str(uuid.uuid4()) for _ in bodies]

    def send():
        return [h.client('coordinator').post('/api/commands', headers={'idempotency-key': key}, json=body) for key, body in zip(keys, bodies)]

    def named(replies, name):
        for reply in replies:
            assert reply.status_code == 200, reply.text
            assert name in reply.text and (name == FIRST or FIRST not in reply.text)
    named(send(), label)
    label = label if left_first else leave(h, people[0])
    named(send(), label)
    named([h.client('coordinator').get('/api/commands/' + key) for key in keys], label)
    assert {kind: saved(h, m.Job, run, 'result') for kind, run in runs.items()} == before


def test_the_first_options_of_a_job_that_still_runs(h):
    people = named_people(h)
    first = {'options': [{'person_id': people[0], 'person_name': FIRST, 'reason': FIRST + ' is free'}]}
    run = start_job(h, 'fill_options', people[0], people[1])['id']
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, run)
        job.status, job.progress = 'running', {'stage': 'checking', 'result': first}
    path = f'/api/jobs/{run}/status'
    assert FIRST in h.client('coordinator').get(path).text
    label = leave(h, people[0])
    text = h.client('coordinator').get(path).text
    assert FIRST not in text and label + ' is free' in text


@BACKENDS
def test_a_reason_that_somebody_typed_for_a_duty(h):
    """A record about the person has their label in the typed words too. Names of colleagues and other words there stay, and the
    record itself does not change."""
    people = named_people(h)
    first, last = FIRST.split()
    typed = f'{FIRST} asked for it, {SECOND} agreed; {last}s and {first.lower()} are other words'
    workspace = h.shift(h.workspace(), people=people[:2])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(m.Shift.workspace_id == workspace['id'])):
            row.override_reason = typed
    publication = h.publish(workspace)['publication_id']

    def reasons():
        return {row['person_id']: row['override_reason'] for shift in h.get('coordinator', f'/api/publications/{publication}')['snapshot']['shifts']
                for row in shift['participants']}
    assert reasons() == dict.fromkeys(people[:2], typed)
    before = saved(h, m.Publication, publication, 'snapshot')
    label = leave(h, people[0])
    assert reasons()[people[0]] == typed.replace(FIRST, label)
    assert saved(h, m.Publication, publication, 'snapshot') == before


@BACKENDS
def test_what_carries_the_name_of_a_person_keeps_it(h):
    """A place, a clinic, a duty type or a rota is not the person. In a record about both, only the person has the label."""
    people = named_people(h)
    about_one_person(h, people[0])
    places = {kind: f'{FIRST} {kind}' for kind in ('Place', 'Clinic', 'Duty', 'Rota')}
    with transaction(h.app.state.engine, write=True) as db:
        for model, ident, kind in ((m.Location, h.seed['locations'][0], 'Place'), (m.Service, h.seed['services'][0], 'Clinic'),
                                   (m.AssignmentType, h.seed['type'], 'Duty')):
            db.get(model, ident).name = places[kind]
    workspace = h.shift(h.workspace(places['Rota']), people=people[:2])['workspace']
    workspace = h.shift(workspace, at(6), at(6, '12:00'), people=[])['workspace']
    run = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'}, revision=workspace['revision'])['job']['id']
    assert h.process_jobs()
    issued = h.shift(h.workspace(places['Rota']), people=people[:2])['workspace']
    causes = [row['id'] for row in h.get('coordinator', f"/api/workspaces/{issued['id']}/fix-list")['causes'] if row['level'] == 'must']
    submitted = h.command('coordinator', 'workspace.submit', {'reason': 'Synthetic', 'acknowledgements': [{'cause_id': ident, 'reason': 'Synthetic'} for ident in causes]},
                          issued['id'], issued['revision'])
    approved = h.command('approver', 'workspace.approve', {'reason': 'Synthetic', 'decisions': [
        {'item_id': row['id'], 'kind': 'gap', 'accept': True} for row in submitted['review_items']]}, issued['id'], submitted['workspace']['revision'])
    publication = h.lifecycle(approved['workspace'], 'publish')['publication_id']
    paths = {'job': f'/api/jobs/{run}?full=true', 'published': f'/api/publications/{publication}', 'coverage': f'/api/publications/{publication}/coverage'}

    def read():
        texts = {name: json.dumps(h.get('coordinator', path)) for name, path in paths.items()}
        return texts, {name: {kind: text.count(place) for kind, place in places.items()} for name, text in texts.items()}
    before, counts = read()
    assert all(counts[name][kind] for name, kinds in (('job', ('Place', 'Clinic', 'Duty')), ('published', places)) for kind in kinds), counts
    label = leave(h, people[0])
    after, now = read()
    assert now == counts
    for name in ('job', 'published'):
        rest = after[name]
        for place in places.values():
            rest = rest.replace(place, '')
        assert FIRST not in rest and label in rest and SECOND in rest, name


@pytest.mark.parametrize('field,stays', [('location_name', True), ('home_ward_name', True), ('clinic_names', True), ('name', True), ('person_name', False),
                                         ('rule_name', False), ('who_label', False), ('approved_by_name', False), ('sentence', False)])
def test_a_field_that_names_something_else(field, stays):
    """A field nobody listed ("home_ward_name") is not a person's either."""
    text = [FIRST] if field.endswith('names') else FIRST
    value = {'rows': [{'person_ids': ['a'], 'site': {field: text}, 'reason': f'{FIRST} at {FIRST} Clinic', 'other_place_name': f'{FIRST} Clinic'}]}
    [row] = former_staff.with_current_labels(None, value, {'a': FIRST}, gone={'a': 'Label'})['rows']
    assert row['site'][field] == (text if stays else 'Label')
    assert row['reason'] == f'Label at {FIRST} Clinic' and row['other_place_name'] == f'{FIRST} Clinic'


def test_a_patch_is_the_only_place_with_the_name(h):
    """Nobody is mentioned by id, and the reader still gets no patch. Where nobody was removed, it is passed on as it is."""
    ident = h.seed['people'][0]
    person(h, ident, display_name=FIRST)
    answer = {'result': {'validation': {'findings': [], 'fix_list_delta': {'changed': ['cause'], 'lean_patch': PATCH}}}}

    def shown():
        with transaction(h.app.state.engine) as db:
            organisation = db.get(m.Person, ident).organisation_id
            return former_staff.of_run(db, SimpleNamespace(organisation_id=organisation), "no-such-run", answer)
    assert shown() is answer
    leave(h, ident)
    assert shown() == {'result': {'validation': {'findings': [], 'fix_list_delta': {'changed': ['cause']}}}}


JOBS_WITHOUT_A_NAME = {
    'catalogue_proof': 'compares rules and scores of whole rotas; its result has ids, counts and yes or no',
    'generation_sequence': 'its own answer has ids and fixed sentences, and /api/jobs/{id} refuses it',
    'swap_audience': 'keeps a count only',
}


def about_one_person(h, person_id):
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties',
              'comparison': 'minimum', 'amount': 3}, {'person_id': person_id})


def start_job(h, kind, person_id, colleague):
    """Queue one job of this kind that is about the person."""
    if kind in ('merge_preview', 'merge_apply'):
        target, source = merge_setup(h)
        about_one_person(h, person_id)
        preview = queued_preview(h, target, source)
        if kind == 'merge_preview':
            return preview
        assert h.process_jobs()
        merge = h.get('coordinator', '/api/jobs/' + preview['id'])['job']['result']['merge']['id']
        return h.command('coordinator', 'workspace.merge.apply', {'merge_id': merge, 'reason': 'Synthetic merge'}, target['id'], target['revision'])['job']
    about_one_person(h, person_id)
    workspace = h.shift(h.workspace(), people=[person_id])['workspace']
    workspace = h.shift(workspace, at(6), at(6, '12:00'), people=[] if kind == 'fill_options' else [colleague])['workspace']
    body = {'workspace_id': workspace['id'], 'expected_revision': workspace['revision']}
    if kind == 'fill_options':
        shift = next(row['id'] for row in h.detail(workspace['id'])['shifts'] if not row['participants'])
        reply = h.client('coordinator').post('/api/planner/fill-options?async_options=true', json={**body, 'shift_id': shift})
    elif kind == 'planner_preview':
        when = {'start': at(7), 'end': at(7, '12:00')}
        reply = h.client('coordinator').post('/api/planner/preview?async_preview=true', json={'kind': 'shift.create', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
            **when, 'participants': [{'person_id': person_id, **when}], 'attributes': {}, 'override_reason': 'Synthetic assignment for a preview'}})
    else:
        return h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': kind}, revision=workspace['revision'])['job']
    assert reply.status_code == 202, reply.text
    return reply.json()['job']


@BACKENDS
@pytest.mark.parametrize('kind', sorted(JOB_PAYLOADS.keys() - JOBS_WITHOUT_A_NAME))
def test_each_kind_of_job_about_a_rule_for_one_person(h, kind):
    """The kinds come from the list that scripts/check_tenancy.py holds complete. A new one is tried here, or gets its reason."""
    people = named_people(h)
    run = start_job(h, kind, *people[:2])['id']
    assert h.process_jobs()
    path = '/api/jobs/' + run

    def answers():
        replies = {part: h.client('coordinator').get(path + part) for part in ('', '?full=true', '/status')}
        # Nothing for a browser to keep, so there is no older answer to show again.
        assert all(reply.headers['cache-control'] == 'no-store' and 'etag' not in reply.headers for reply in replies.values())
        shown = {part: reply.json()['job'] for part, reply in replies.items()}
        return {**shown, 'list': h.get('coordinator', '/api/jobs?workspace_id=' + shown['']['workspace_id'])}
    kept = answers()
    named = {part for part, answer in kept.items() if FIRST in json.dumps(answer)}
    assert named == {'', '?full=true'} | ({'/status'} if kind in ('validation', 'fill_options') else set())
    assert kept['']['status'] == 'succeeded'
    before = saved(h, m.Job, run, 'result', 'result_summary', 'input_snapshot')
    label = leave(h, people[0])
    # A run that was stopped or failed later may still have the result it had by then.
    for status in ('succeeded', 'running', 'failed', 'cancelled'):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Job, run).status = status
        for part, shown in answers().items():
            assert FIRST not in json.dumps(shown), (part, status)
            if status == 'succeeded':
                assert (label in json.dumps(shown)) == (part in named), part
                assert (SECOND in json.dumps(shown)) == (SECOND in json.dumps(kept[part])), part
        if status == 'succeeded' and kind == 'generation':
            grouped, earlier = (job['result']['changes_by_cause'] for job in (h.get('coordinator', path)['job'], kept['']))
            assert any(label in str(row['sentence']) for row in grouped)
            assert [{**row, 'sentence': str(row['sentence']).replace(label, FIRST)} for row in grouped] == [
                {**row, 'sentence': str(row['sentence'])} for row in earlier]
    assert saved(h, m.Job, run, 'result', 'result_summary', 'input_snapshot') == before


@BACKENDS
def test_what_changed_since_a_run(h):
    """The saved comparison of a run names people beside their id, and in the words of a finding."""
    people = named_people(h)
    workspace = h.shift(h.workspace(), people=people[:2])['workspace']
    run = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'}, revision=workspace['revision'])['job']['id']
    process_one_after_undo(h.app.state.engine)
    shift = h.detail(workspace['id'])['shifts'][0]['id']
    facts = [{'id': f'wish-{index}', 'kind': 'wishes', 'change': 'added', 'person_id': pid, 'person_name': name,
              'before': None, 'after': {'person_id': pid}} for index, (pid, name) in enumerate(zip(people, (FIRST, SECOND)))]
    conflicts = [{'bundle_id': 'synthetic', 'shift_id': shift, 'person_ids': people[:2], 'addition_indexes': [], 'removal_indexes': [],
                  'code': 'UNAVAILABLE', 'findings': [{'code': 'UNAVAILABLE', 'person_ids': people[:2], 'message': f'{FIRST} and {SECOND} are away'}]}]
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, run)
        assert job.status == 'succeeded'
        job.result = {**job.result, 'reconciliation': {'id': 'synthetic', 'status': 'ready', 'changed_facts': facts, 'changed_fact_count': 2,
                                                       'conflicting_placements': conflicts, 'conflicting_placement_count': 1}}
    path = f'/api/jobs/{run}/reconciliation?section='
    sections = {'changed_facts': 2, 'conflicting_placements': 1}
    for section, count in sections.items():
        shown = h.get('coordinator', path + section)
        assert len(shown[section]) == count and FIRST in json.dumps(shown) and SECOND in json.dumps(shown)
    before = saved(h, m.Job, run, 'result')
    label = leave(h, people[0])
    for section, count in sections.items():
        shown = h.get('coordinator', path + section)
        assert len(shown[section]) == shown['total'] == count
        assert FIRST not in json.dumps(shown) and label in json.dumps(shown) and SECOND in json.dumps(shown), section
    now = h.client('coordinator').get(f'/api/jobs/{run}/input-changes')
    assert now.status_code == 200 and FIRST not in now.text and any(row.get('id') == people[0] for row in now.json()['changes'])
    assert saved(h, m.Job, run, 'result') == before


def deliver(h, rows):
    """Store each event and its notifications as the worker does, and say what it would write."""
    with transaction(h.app.state.engine, write=True) as db:
        for index, (kind, key, payload, readers) in enumerate(rows):
            outbox = m.Outbox(department_id=h.seed['department_id'], kind=kind, event_key=key, payload=payload, state='available_in_app')
            db.add(outbox)
            db.flush()
            for role in readers:
                reader = db.get(m.Identity, h.seed['identities'][role])
                title, message = worker.describe(db, outbox, None, reader)
                db.add(m.Notification(outbox_id=outbox.id, identity_id=reader.id, title=title, message=message))


def written(h):
    """What the worker would write today: the oracle for what a reader sees."""
    with transaction(h.app.state.engine) as db:
        return {note.id: worker.describe(db, outbox, None, db.get(m.Identity, note.identity_id)) for note, outbox in db.execute(
            select(m.Notification, m.Outbox).join(m.Outbox, m.Outbox.id == m.Notification.outbox_id)
            .where(m.Outbox.event_key.startswith('synthetic:')))}


def inbox(h, role):
    return {row['id']: (row['title'], row['message']) for row in h.get(role, '/api/notifications')['notifications']}


@BACKENDS
def test_every_fixed_sentence_in_the_inbox(h):
    people = h.seed['people'][:2]
    person(h, people[0], display_name=FIRST)
    person(h, people[1], display_name=SECOND)
    publication, first, _, _ = _build_source_pair(h)
    swap = h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': first, 'reason': 'Synthetic',
        'recipient_person_id': people[1], 'expires_at': (m.now() + timedelta(hours=6)).isoformat()})['swap']['id']
    start = datetime(2026, 10, 20, 8, tzinfo=timezone.utc)
    with transaction(h.app.state.engine, write=True) as db:
        actor = db.get(m.Identity, h.seed['identities']['staff'])
        actor.display_name = FIRST
        request = m.RequestRecord(department_id=h.seed['department_id'], person_id=people[0], kind='leave', start=start, end=start + timedelta(hours=8),
                                  private_reason='', created_by=actor.id)
        db.add(request)
        workspace = db.get(m.Publication, publication).workspace_id
        db.get(m.Workspace, workspace).return_note = {'by_name': FIRST, 'reason': f'{FIRST} typed this'}
        db.flush()
        request = request.id
    who, about = {'person_id': people[0]}, {'request_id': request, 'person_id': people[0]}
    team = ('coordinator', 'approver')
    duty = {'type': 'Clinic', 'start': start.isoformat(), 'end': (start + timedelta(hours=4)).isoformat()}
    single = [('absence_approved', 'a', who), ('credential_impact', 'b', {**who, 'count': 2, 'sessions': [duty]}),
              ('self_approval', 'd', {'actor_id': actor.id, 'action': 'synthetic'}), ('returned', 'e', {'actor_id': actor.id, 'workspace_id': workspace}),
              ('availability', 'f', who), ('request', 'pattern', who), ('request', 'pattern:active', {**who, 'pattern_status': 'active'}),
              ('request', 'pattern:declined', {**who, 'pattern_status': 'declined'}),
              *(('request', f'{kind}:{status}', {**about, 'request_kind': kind, 'request_status': status})
                for kind in ('leave', 'overtime_availability', 'absence_report') for status in ('submitted', 'approved', 'rejected', 'withdrawn'))]
    deliver(h, [(kind, 'synthetic:' + key, payload, team) for kind, key, payload in single])
    deliver(h, [('swap', f'synthetic:{index}:{step}', {'swap_id': swap}, (*team, 'staff_two'))
                for index, step in enumerate([*names.SWAP_STEP['exchange'], 'another'])])
    before = {role: inbox(h, role) for role in (*team, 'staff_two')}
    assert all(FIRST in ' '.join(words) for role in before for ident, words in before[role].items() if ident in written(h))
    with transaction(h.app.state.engine) as db:
        rows = sorted((note.id, note.title, note.message, note.revision) for note in db.scalars(select(m.Notification)))
    label = leave(h, people[0])
    now = written(h)
    typed = f'“{FIRST} typed this”'
    for role in (*team, 'staff_two'):
        shown = inbox(h, role)
        assert shown.keys() == before[role].keys()
        for ident, (title, message) in shown.items():
            assert FIRST not in title and label in title + message, (role, title, message)
            assert FIRST not in message.replace(typed, ''), (role, message)  # what a person typed stays as typed
            if ident in now and typed not in message:
                assert (title, message) == now[ident], role
    with transaction(h.app.state.engine) as db:
        assert sorted((note.id, note.title, note.message, note.revision) for note in db.scalars(select(m.Notification))) == rows


# Every sentence a release has written about a swap. Stored messages keep theirs, so a line never leaves this list: a changed
# sentence is added here, and its earlier form in names.EARLIER_STEP.
WRITTEN = (
    ('exchange', 'offered', '{a} offered a duty to {b}. {b} can offer a duty in return.'),
    ('exchange', 'counteroffer', '{b} offered a duty in return. {a} confirms the exact pair.'),
    ('exchange', 'counteroffer', '{b} offered a duty in return. Confirmation from {a} is still needed.'),
    ('exchange', 'confirm', '{a} and {b} agreed the pair. The published duties change only after review and publication.'),
    ('exchange', 'prepare', 'The swap between {a} and {b} is waiting for approval.'),
    ('exchange', 'prepare_again', 'The swap between {a} and {b} is waiting for approval again: another change was made meanwhile. The swap itself is the same.'),
    ('exchange', 'prepare_refused', 'The agreed swap between {a} and {b} could not be prepared automatically. A coordinator can read the reason and arrange the amendment.'),
    ('exchange', 'publish_refused', 'The swap between {a} and {b} was approved but could not be published automatically. A coordinator can read the reason; published duties have not changed.'),
    ('exchange', 'published', 'The swap between {a} and {b} is now in the published rota.'),
    ('exchange', 'withdraw', 'The swap between {a} and {b} was withdrawn.'),
    ('exchange', 'reject', 'The swap between {a} and {b} was closed without changes.'),
    ('exchange', 'reopened', 'A step on the swap between {a} and {b} was undone; the swap is open again where it was before.'),
    ('exchange', 'another', 'A swap between {a} and {b} changed.'),
    ('give', 'offered', '{a} offered a duty to {b}. {b} can accept without offering a duty in return.'),
    ('give', 'accept', '{b} accepted the duty from {a}. Confirmation from {a} is still needed.'),
    ('give', 'confirm', '{a} and {b} agreed the duty transfer. The published duty changes only after review and publication.'),
    ('give', 'prepare', 'The duty transfer from {a} to {b} is waiting for approval.'),
    ('give', 'prepare_again', 'The duty transfer from {a} to {b} is waiting for approval again: another change was made meanwhile. The transfer itself is the same.'),
    ('give', 'prepare_refused', 'The agreed duty transfer from {a} to {b} could not be prepared automatically. A coordinator can read the reason and arrange the amendment.'),
    ('give', 'publish_refused', 'The duty transfer from {a} to {b} was approved but could not be published automatically. A coordinator can read the reason; the published duty has not changed.'),
    ('give', 'published', 'The duty transfer from {a} to {b} is now in the published rota.'),
    ('give', 'withdraw', 'The give-away from {a} to {b} was withdrawn.'),
    ('give', 'reject', 'The give-away from {a} to {b} was closed without changes.'),
    ('give', 'reopened', 'A step on the give-away from {a} to {b} was undone; the give-away is open again where it was before.'),
    ('give', 'another', 'A swap between {a} and {b} changed.'))


def test_no_sentence_about_a_swap_is_changed_without_its_earlier_form():
    now = {(kind, step, names.swap_step(kind, step)[1]) for kind, steps in names.SWAP_STEP.items() for step in (*steps, 'another')}
    assert not now - set(WRITTEN), 'Add the changed sentence to WRITTEN, and its earlier form to names.EARLIER_STEP'


@pytest.mark.parametrize('to_reader', [names.swap_text, names._earlier_swap_text])
@pytest.mark.parametrize('kind,step,text', WRITTEN)
def test_both_people_of_a_swap(kind, step, text, to_reader):
    pair, old, new, gone = ('a', 'b'), {'a': FIRST, 'b': SECOND}, {'a': former_staff_label('a'), 'b': SECOND}, {'a'}
    for reader in (None, 'a', 'b'):
        def said(people):
            return to_reader(text, *('you' if pid == reader else people[pid] for pid in pair))
        assert names._swap(said(old), kind, step, pair, new, gone, reader) == {'message': said(new)}
        # A colleague who stays and has another name today keeps the one in the sentence, here a name that ends in one place.
        told = {**old, 'b': 'Synthetic Quill'}
        assert names._swap(said(told), kind, step, pair, {**new, 'b': 'Synthetic Renamed'}, gone, reader) == {'message': said({**new, 'b': told['b']})}
    assert names._swap('A sentence of an earlier release', kind, step, pair, new, gone, None) == {}


@pytest.mark.parametrize('leaver', [0, 1], ids=['who offered has left', 'who answered has left'])
def test_a_stored_message_of_each_release(h, leaver):
    """The coordinator and the colleague who stays read a step that was worded otherwise when it was stored."""
    people, was = h.seed['people'][:2], [FIRST, STAYS]
    for ident, name in zip(people, was):
        person(h, ident, display_name=name)
    publication, first, _, _ = _build_source_pair(h)
    swap = h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': first, 'reason': 'Synthetic',
        'recipient_person_id': people[1], 'expires_at': (m.now() + timedelta(hours=6)).isoformat()})['swap']['id']
    readers = {'coordinator': None, ('staff_two', 'staff')[leaver]: 1 - leaver}
    forms = [(write, text) for kind, step, text in WRITTEN if step == 'counteroffer' for write in (names.swap_text, names._earlier_swap_text)]

    def said(write, text, role, called):
        return write(text, *('you' if index == readers[role] else name for index, name in enumerate(called)))
    with transaction(h.app.state.engine, write=True) as db:
        for index, (write, text) in enumerate(forms):
            outbox = m.Outbox(department_id=h.seed['department_id'], kind='swap', event_key=f'synthetic:{index}:counteroffer',
                              payload={'swap_id': swap}, state='available_in_app')
            db.add(outbox)
            db.flush()
            for role in readers:
                db.add(m.Notification(outbox_id=outbox.id, identity_id=h.seed['identities'][role], title='Swap: duty offered in return',
                                      message=said(write, text, role, was)))

    def messages(role):
        return sorted(message for title, message in inbox(h, role).values() if title == 'Swap: duty offered in return')
    for role in readers:
        assert messages(role) == sorted(said(*form, role, was) for form in forms)
    label = leave(h, people[leaver])
    now = [label if index == leaver else name for index, name in enumerate(was)]
    for role in readers:
        assert messages(role) == sorted(said(*form, role, now) for form in forms), role


ABOUT_ONE = (
    ('title', 'Absence approved for {a}'), ('title', 'Leave or absence recorded for {a}'), ('title', 'Leave or absence removed for {a}'),
    ('title', 'Weekly unavailability to approve for {a}'), ('title', "{a}'s weekly unavailability was approved"),
    ('title', "{a}'s weekly unavailability was declined"), ('title', 'New leave request from {a}'), ('title', "{a}'s leave request was approved"),
    ('title', 'New availability for overtime request from {a}'), ('title', "{a} can't make this duty"), ('title', '{a} decided their own work'),
    ('message', '{a} sent it back to draft. Open Schedule to change it, check it and submit it again.'),
    ('message', '{a} sent it back to draft: “Synthetic”. Open Schedule to change it, check it and submit it again.'),
    ('message', '2 published duties affected for {a}. Clinic · Tue 20 Oct 2026 08:00–12:00. Open Schedule to arrange cover.'))


@pytest.mark.parametrize('field,text', ABOUT_ONE)
def test_a_sentence_about_one_person_stays_readable(field, text):
    """As WRITTEN: stored messages keep these words, so a line never leaves this list."""
    note = SimpleNamespace(**{'title': '', 'message': '', field: text.format(a=SECOND)})
    kind = 'credential_impact' if 'affected' in text else ''
    for payload in ({'sessions': [{'type': 'Clinic'}]}, {'sessions': []}, {}):  # a message without its duties is still read
        assert names._one_name(note, kind, payload, 'Label') == {field: text.format(a='Label')}


def test_a_new_sentence_about_a_person_is_listed_above():
    """Every place where the worker puts a name into its words, the two of a swap included."""
    places = [ast.unparse(node) for node in ast.walk(ast.parse(inspect.getsource(worker.describe)))
              if isinstance(node, ast.Call) and getattr(node.func, 'id', '') == '_name'
              or isinstance(node, ast.Attribute) and node.attr == 'display_name' or isinstance(node, ast.Constant) and node.value == 'by_name']
    assert len(places) == 14, 'Add the new sentence to ABOUT_ONE and names.NAMED, then count it here'


def test_a_sentence_that_can_be_read_in_two_ways():
    """Where one name ends is then unknown: the colleague who stays has today's name, never a part of the other's."""
    text = names.swap_step('exchange', 'withdraw')[1]
    new = {'a': former_staff_label('a'), 'b': 'Synthetic Renamed'}
    shown = names._swap(names.swap_text(text, SECOND, 'Synthetic Quill'), 'exchange', 'withdraw', ('a', 'b'), new, {'a'}, None)
    assert shown == {'message': names.swap_text(text, new['a'], new['b'])}


def test_what_a_person_typed_and_colleagues_who_stay_are_left_alone(h):
    gone, stays = h.seed['people'][:2]
    person(h, gone, display_name=FIRST)
    person(h, stays, display_name=SECOND)
    deliver(h, [('absence_approved', 'synthetic:stays', {'person_id': stays}, ('coordinator',))])
    notice = h.command('coordinator', 'catalogue.create', {'catalogue': 'department_content', 'reason': 'Tell the team', 'value': {
        'name': f'Absence approved for {FIRST}', 'description': 'Synthetic', 'starts_on': '2020-01-01', 'kind': 'announcement',
        'audience': {'everyone': True}, 'importance': 'normal', 'notify': True}})['record']
    process_one_after_undo(h.app.state.engine)
    before = inbox(h, 'staff_two' if 'staff_two' in h.seed['identities'] else 'approver')
    leave(h, gone)
    titles = [title for title, _ in inbox(h, 'coordinator').values()]
    assert f'Absence approved for {SECOND}' in titles
    assert inbox(h, 'staff_two' if 'staff_two' in h.seed['identities'] else 'approver') == before
    assert any(notice['name'] in title for title, _ in before.values())


@BACKENDS
def test_a_full_inbox_takes_no_query_for_each_message(h):
    people = h.seed['people'][:2]
    person(h, people[0], display_name=FIRST)
    counts = {}

    def read(name):
        statements = []
        listen = lambda *values: statements.append(values[2])
        client = h.client('coordinator')
        event.listen(h.app.state.engine, 'before_cursor_execute', listen)
        try:
            found = client.get('/api/notifications?limit=100').json()['notifications']
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', listen)
        counts[name] = (len(found), len(statements))

    rows = [('absence_approved', f'synthetic:{index}', {'person_id': people[index % 2]}, ('coordinator',)) for index in range(100)]
    deliver(h, rows[:1])
    read('one')
    deliver(h, rows[1:])
    read('full')
    leave(h, people[0])
    read('somebody left')
    assert [size for size, _ in counts.values()] == [1, 100, 100], counts
    assert len({number for _, number in counts.values()}) == 1, counts
    # A swap names two people: where one of them has left, one more query reads all the others.
    pair = SimpleNamespace(id='note', title='', message=names.swap_text(names.swap_step('exchange', 'withdraw')[1], FIRST, 'Colleague'))
    statements = []

    def listen(*values):
        statements.append(values[2])
    event.listen(h.app.state.engine, 'before_cursor_execute', listen)
    try:
        with transaction(h.app.state.engine) as db:
            rows = [(SimpleNamespace(**{**vars(pair), 'id': str(index)}), 'swap', {}, None, None, None, None, *people, 'exchange',
                     'swap:synthetic:withdraw', None, None) for index in range(100)]
            shown = names.current_labels(db, rows, None)
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', listen)
    assert len(shown) == 100 and not any(FIRST in words['message'] for words in shown.values())
    assert len([one for one in statements if one.lstrip().upper().startswith('SELECT')]) == 2, statements


def test_neither_answer_is_kept_from_before(h):
    """The inbox and a run carry no tag, so nobody is told that nothing changed; the unread count holds no words."""
    people = h.seed['people'][:2]
    person(h, people[0], display_name=FIRST)
    deliver(h, [('absence_approved', 'synthetic:kept', {'person_id': people[0]}, ('coordinator',))])
    client = h.client('coordinator')
    run = h.command('coordinator', 'job.create', {'workspace_id': (w := h.workspace())['id'], 'kind': 'generation'}, revision=w['revision'])['job']['id']
    for path in ('/api/notifications', '/api/jobs/' + run):
        reply = client.get(path)
        assert 'etag' not in reply.headers and 'last-modified' not in reply.headers, path
        assert 'no-store' in reply.headers['cache-control'], (path, reply.headers['cache-control'])
    assert FIRST in client.get('/api/notifications').text
    label = leave(h, people[0])
    text = client.get('/api/notifications', headers={'if-none-match': '*'}).text
    assert FIRST not in text and label in text


def test_the_title_of_a_published_swap(h, fixed_clock):  # noqa: F811
    """It names both people of the swap. Once one of them has left it keeps the rota's name and what happened."""
    published_swap(h)
    with transaction(h.app.state.engine) as db:
        issued = db.get(m.Person, h.seed['people'][0]).display_name

    def titles():
        return [title for title, _ in inbox(h, 'coordinator').values() if title.endswith((' published', ' changed'))]
    before = titles()
    assert any(SUFFIX in title and issued in title for title in before), before
    leave(h, h.seed['people'][0])
    assert titles() == [neutral_notification_title(title) for title in before]
    assert neutral_notification_title(f'Your duties in Synthetic{SUFFIX}A ↔ B changed') == 'Your duties in Synthetic changed'
