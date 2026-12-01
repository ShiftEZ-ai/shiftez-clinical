"""Supervision witnesses for the same rank on two duty types."""
import copy

from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import expected_findings, feasible, place, register_check, shift, solve


@register_check
def check_standalone_supervision(data, ids, spec):
    expected = spec['expect']
    for seed in expected['seed_robustness']['seeds']:
        candidate = feasible(data, solve(data, seed))
        for duty, roles in expected['staffing'].items():
            actual = {row['person_id']: (row['participation'], row.get('supervisor_person_id'))
                      for row in shift(candidate, ids[duty])['participants']}
            assert actual == {ids[person]: (role, ids[supervisor] if supervisor else None)
                              for person, (role, supervisor) in roles.items()}, (seed, duty, actual)

    solo = copy.deepcopy(data)
    # Use the same recorded role on both duties so the validator has to read the rank lists.
    for duty in expected['staffing']:
        place(solo, ids[duty], [ids['senior']])
    checked = evaluate(solo)
    assert not checked['valid'], checked
    gaps = {row['shift_id'] for row in finding_observations(checked) if row['code'] == 'SUPERVISION_GAP'}
    assert gaps == {ids[duty] for duty in expected['validator']['supervision_gap_duties']}, checked

    supervisor_only = copy.deepcopy(solo)
    place(supervisor_only, ids['shared'], [{'person_id': ids['supervisor'], 'participation': 'supervisor'}])
    cover_gaps = expected_findings(supervisor_only, ids, expected['validator']['cover_gap'], 'cover')
    assert cover_gaps, 'scenario not sensitive to scoped cover'
    return {'assertions': {'staffing', 'validator', 'seed_robustness'},
            'bindings': {'shared_type': len(gaps), 'cover': len(cover_gaps)}}
