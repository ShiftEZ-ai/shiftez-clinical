"""Tests for configurable recurring supervision continuity across continuing rotations (Area 2).

Verifies:
- 3-month continuing rotation with 28-day (4-week) windows:
  - 3 pairings with the same eligible supervisor across 3 four-week windows passes.
  - 3 pairings bunched in week 1 fails (missing windows 2 and 3).
  - 3 pairings across 3 windows with different supervisors fails when same_supervisor=True,
    and passes when same_supervisor=False.
- Chained contiguous rotation records of the same rotation type are treated as one continuing rotation.
- Non-adjacent rotation rows (with a gap) are treated as separate spans.
- Both mandatory and advisory enforcement work across validator, score, and CP-SAT solver.
- Catalogue v2 authoring and effective dating work without hardcoded clinic/rank names.

Synthetic data only.
"""
import copy
from uuid import NAMESPACE_URL, uuid5

import pytest

from packages.contracts.schemas import CatalogueRule, PolicyDefinition, SupervisionContinuity
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.score import schedule_score
from packages.domain.supervision_continuity import continuing_rotation_spans, continuity_windows
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply


def _uid(*parts):
    return str(uuid5(NAMESPACE_URL, 'supervision-continuity:' + ':'.join(map(str, parts))))


def _continuity_data(h, *, rotations, shift_days, severity='mandatory', same_supervisor=True,
                     chain_rotations=True, minimum_pairings=1, period_days=28,
                     workspace_start='2027-01-01', workspace_end='2027-04-01',
                     focus_from='2027-01-01', pre_pairs=None, supervisor_conditions=None):
    """Build a synthetic multi-month snapshot with 1 trainee and 2 eligible supervisors."""
    sup_cat = h.seed['category']
    trn_cat = h.seed['trainee_category']
    sup_cap = h.seed['supervisor_capability']
    typ = h.configure('assignment_types', {
        'name': 'Continuity clinic ' + _uid(workspace_start, workspace_end, severity, same_supervisor)[:8],
        'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': 3, 'maximum': 3}],
            'supervision': {
                'trainee_category_ids': [trn_cat],
                'capability_id': sup_cap,
                'trainees_per_supervisor': 2,
                'require_pairing': True,
            },
        },
    })['record']
    w = h.workspace(start=workspace_start, end=workspace_end)
    w = h.shift(w, typ=typ['id'], start=f'{workspace_start}T08:00:00+02:00',
                end=f'{workspace_start}T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    template = copy.deepcopy(data['shifts'][0])
    source = h.seed['people'][0]
    source_person = data['people'][source]
    base = {key: [r for r in data[key] if r['person_id'] == source]
            for key in ('memberships', 'eligibilities', 'grants')}
    data.pop('_person_rows', None)
    data.update(people={}, memberships=[], eligibilities=[], grants=[], availability=[], rotations=[], policies=[])

    sup1, sup2, trainee = _uid('sup', 1), _uid('sup', 2), _uid('trn', 1)
    for pid, name, is_trn in ((sup1, 'Supervisor A', False), (sup2, 'Supervisor B', False), (trainee, 'Trainee 1', True)):
        data['people'][pid] = {**source_person, 'id': pid, 'display_name': name}
        for key, rows in base.items():
            if key == 'grants' and is_trn:
                continue
            for j, row in enumerate(rows):
                entry = {**row, 'id': _uid(key, pid, j), 'person_id': pid}
                if key == 'memberships':
                    entry['category_id'] = trn_cat if is_trn else sup_cat
                data[key].append(entry)

    data['rotations'] = [
        {
            'id': _uid('rot', idx),
            'person_id': trainee,
            'rotation_type_id': rot.get('rotation_type_id'),
            'service_id': rot.get('service_id'),
            'starts_on': rot['starts_on'],
            'ends_on': rot['ends_on'],
            'department_available': rot.get('department_available', True),
        }
        for idx, rot in enumerate(rotations)
    ]

    pre_pairs = pre_pairs or {}
    data['shifts'] = []
    focus_ids = []
    for day in shift_days:
        start, end = f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00'
        sid = _uid('shift', day)
        in_focus = day >= focus_from
        participants = [
            {'id': _uid('assign', day, sup1), 'person_id': sup1, 'start': start, 'end': end,
             'participation': 'supervisor', 'overtime': False, 'fixed': True},
            {'id': _uid('assign', day, sup2), 'person_id': sup2, 'start': start, 'end': end,
             'participation': 'supervisor', 'overtime': False, 'fixed': True},
        ]
        if day in pre_pairs:
            participants.append({
                'id': _uid('assign', day, trainee),
                'person_id': trainee,
                'start': start,
                'end': end,
                'participation': 'trainee',
                'supervisor_person_id': pre_pairs[day],
                'overtime': False,
                'fixed': not in_focus,
            })
        data['shifts'].append({**copy.deepcopy(template), 'id': sid, 'start': start, 'end': end,
                               'participants': participants})
        if in_focus:
            focus_ids.append(sid)
    data['focus_ids'] = focus_ids
    data['workspace']['starts_on'] = focus_from
    data['workspace']['ends_on'] = workspace_end
    for ident, loc in data['locations'].items():
        loc['capacity'] = 6
        data['place_capacity']['limits'][ident] = 6

    rule = {
        'kind': 'supervision_continuity',
        'minimum_pairings': minimum_pairings,
        'period_days': period_days,
        'same_supervisor': same_supervisor,
        'chain_rotations': chain_rotations,
        **({'supervisor_conditions': supervisor_conditions} if supervisor_conditions else {}),
    }
    policy_id = _uid('continuity-policy')
    data['policies'] = [{
        'id': policy_id,
        'name': 'Recurring supervision continuity',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': severity,
            'strength': 'high',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
            'rule': rule,
        },
    }]
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}
    return data, sup1, sup2, trainee, policy_id


def test_schema_and_catalogue_v2_support_supervision_continuity():
    rule = SupervisionContinuity(kind='supervision_continuity', minimum_pairings=1, period_days=28)
    assert rule.same_supervisor is True and rule.chain_rotations is True
    definition = PolicyDefinition.model_validate({
        'severity': 'mandatory',
        'scope': {},
        'rule': rule.model_dump(mode='json'),
    })
    assert definition.rule.kind == 'supervision_continuity'
    cat = CatalogueRule(
        kind='catalogue',
        id='supervision_continuity',
        catalogue_version=2,
        settings={'supervision_continuity': {'period_days': 28, 'same_supervisor': True, 'chain_rotations': True}},
        lines=[{'id': _uid('line'), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}],
    )
    assert cat.lines[0].numbers['min'].value == 1


def test_chaining_contiguous_rotations_and_window_partitioning():
    rot_type = _uid('rot-type', 'core')
    other_type = _uid('rot-type', 'elective')
    pid = _uid('trainee')
    data = {
        'rotations': [
            {'person_id': pid, 'rotation_type_id': rot_type, 'starts_on': '2027-01-01', 'ends_on': '2027-02-01', 'department_available': True},
            {'person_id': pid, 'rotation_type_id': rot_type, 'starts_on': '2027-02-01', 'ends_on': '2027-03-01', 'department_available': True},
            {'person_id': pid, 'rotation_type_id': rot_type, 'starts_on': '2027-03-01', 'ends_on': '2027-04-01', 'department_available': True},
            # Separate non-adjacent rotation after a 1-month gap
            {'person_id': pid, 'rotation_type_id': rot_type, 'starts_on': '2027-05-01', 'ends_on': '2027-06-01', 'department_available': True},
            # Different rotation type adjacent to first track must not chain into it
            {'person_id': pid, 'rotation_type_id': other_type, 'starts_on': '2027-04-01', 'ends_on': '2027-05-01', 'department_available': True},
        ],
    }
    spans = continuing_rotation_spans(data, pid, chain_rotations=True)
    assert [(s.isoformat(), e.isoformat()) for s, e in spans] == [
        ('2027-01-01', '2027-04-01'),
        ('2027-04-01', '2027-05-01'),
        ('2027-05-01', '2027-06-01'),
    ]
    windows = continuity_windows(spans[0][0], spans[0][1], 28)
    assert [(s.isoformat(), e.isoformat()) for s, e in windows] == [
        ('2027-01-01', '2027-01-29'),
        ('2027-01-29', '2027-02-26'),
        ('2027-02-26', '2027-04-01'),
    ]


def test_three_month_chained_rotation_passes_across_three_windows_and_fails_when_bunched_in_week_one(h):
    rot_type = _uid('rot-type', 'continuing')
    chained_rotations = [
        {'rotation_type_id': rot_type, 'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
        {'rotation_type_id': rot_type, 'starts_on': '2027-02-01', 'ends_on': '2027-03-01'},
        {'rotation_type_id': rot_type, 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
    ]
    sup1 = _uid('sup', 1)
    sup2 = _uid('sup', 2)

    # 1. Spread across 3 four-week windows with the same supervisor -> PASSES
    spread_days = ['2027-01-10', '2027-02-10', '2027-03-10']
    data_pass, _, _, trainee, _ = _continuity_data(
        h, rotations=chained_rotations, shift_days=spread_days,
        pre_pairs={day: sup1 for day in spread_days},
    )
    res_pass = evaluate(data_pass)
    assert res_pass['valid'], res_pass['findings']
    assert not any(f['code'] == 'SUPERVISION_CONTINUITY' for f in res_pass['findings'])

    # 2. All 3 pairings bunched in week 1 -> FAILS (missing windows 2 and 3)
    bunched_days = ['2027-01-02', '2027-01-04', '2027-01-06']
    data_bunched, _, _, _, policy_id = _continuity_data(
        h, rotations=chained_rotations, shift_days=bunched_days,
        pre_pairs={day: sup1 for day in bunched_days},
    )
    res_bunched = evaluate(data_bunched)
    assert not res_bunched['valid']
    [finding] = [f for f in res_bunched['findings'] if f['code'] == 'SUPERVISION_CONTINUITY']
    assert finding['severity'] == 'error'
    assert finding['person_id'] == trainee
    assert finding['rule_id'] == policy_id
    assert finding['detail']['missing_windows'] == 2
    assert len(finding['detail']['windows']) == 3

    # 3. 3 pairings across 3 windows with DIFFERENT supervisors -> FAILS when same_supervisor=True
    data_diff, _, _, _, _ = _continuity_data(
        h, rotations=chained_rotations, shift_days=spread_days,
        pre_pairs={'2027-01-10': sup1, '2027-02-10': sup2, '2027-03-10': sup1},
        same_supervisor=True,
    )
    res_diff = evaluate(data_diff)
    assert not res_diff['valid']
    assert any(f['code'] == 'SUPERVISION_CONTINUITY' and f['severity'] == 'error' for f in res_diff['findings'])

    # 4. Same schedule PASSES when same_supervisor=False
    data_any, _, _, _, _ = _continuity_data(
        h, rotations=chained_rotations, shift_days=spread_days,
        pre_pairs={'2027-01-10': sup1, '2027-02-10': sup2, '2027-03-10': sup1},
        same_supervisor=False,
    )
    assert evaluate(data_any)['valid']


def test_continuity_checks_a_trainee_who_joins_during_the_rota(h):
    """A dated membership that starts inside the rota still creates a continuity subject."""
    rot_type = _uid('rot-type', 'joiner')
    data, _, _, trainee, _ = _continuity_data(
        h,
        rotations=[{'rotation_type_id': rot_type, 'starts_on': '2027-01-04', 'ends_on': '2027-02-01'}],
        shift_days=['2027-01-10'],
        pre_pairs={},
    )
    membership = next(row for row in data['memberships'] if row['person_id'] == trainee)
    membership['starts_on'] = '2027-01-04'
    membership['ends_on'] = '2027-02-01'

    result = evaluate(data)

    assert any(
        finding['code'] == 'SUPERVISION_CONTINUITY'
        and finding['person_id'] == trainee
        for finding in result['findings']
    ), result['findings']


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
def test_cp_sat_enforces_supervision_continuity_across_month_three_with_prior_history(h, severity):
    """Months 1 & 2 already paired the trainee with Supervisor A; Month 3 (31 days, editable)
    must pair the trainee with Supervisor A again — even against a lower-priority preference for Supervisor B.
    """
    rot_type = _uid('rot-type', 'continuing-solver')
    chained_rotations = [
        {'rotation_type_id': rot_type, 'starts_on': '2027-01-01', 'ends_on': '2027-02-01'},
        {'rotation_type_id': rot_type, 'starts_on': '2027-02-01', 'ends_on': '2027-03-01'},
        {'rotation_type_id': rot_type, 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'},
    ]
    sup1, sup2 = _uid('sup', 1), _uid('sup', 2)
    data, _, _, trainee, _ = _continuity_data(
        h,
        rotations=chained_rotations,
        shift_days=['2027-01-10', '2027-02-10', '2027-03-10'],
        severity=severity,
        workspace_start='2027-03-01',
        workspace_end='2027-04-01',
        focus_from='2027-03-01',
        pre_pairs={'2027-01-10': sup1, '2027-02-10': sup1},
    )
    # Add a lower-strength preference pushing Month 3 toward Supervisor B; continuity must win!
    data['policies'].append({
        'id': _uid('prefer-sup2'),
        'name': 'Prefer Supervisor B',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'advisory',
            'strength': 'low',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [h.seed['trainee_category']]}]}},
            'rule': {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [sup2]},
        },
    })

    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid'], check['findings']
    assert not any(f['code'] == 'SUPERVISION_CONTINUITY' for f in check['findings'])
    march_shift = next(s for s in draft['shifts'] if s['start'].startswith('2027-03-10'))
    trainee_row = next(p for p in march_shift['participants'] if p['person_id'] == trainee)
    assert trainee_row['supervisor_person_id'] == sup1
    if severity == 'advisory':
        scored = schedule_score(draft, check, data['generation_options'])
        assert result['compiled_component_values']['rules'] == pytest.approx(
            scored['components']['rules']['value'], abs=1e-4,
        )
