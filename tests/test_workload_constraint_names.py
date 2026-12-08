"""Workload limits name each person's rule once; the prepared model and caller snapshot stay unchanged."""
from collections import Counter
from copy import deepcopy

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, cp_sat_workload
from packages.domain.solver_control import SolverControl


def workload_snapshot(h):
    workspace = h.workspace(start='2026-10-02', end='2026-10-12')
    for day in range(3, 11):
        workspace = h.shift(workspace, start=f'2026-10-{day:02d}T08:00:00+02:00',
                            end=f'2026-10-{day:02d}T18:00:00+02:00', people=[])['workspace']
    for rule in ({'kind': 'max_duties', 'maximum': 1, 'window': 'day'},
                 {'kind': 'max_duties', 'maximum': 4, 'window': 'week'},
                 {'kind': 'max_hours', 'hours': 30, 'window': 'week'},
                 {'kind': 'max_consecutive_days', 'maximum': 2}):
        h.policy(rule)
    return h.snapshot(workspace)


def prepare(data, monkeypatch, *, memoized):
    """Build the model, recording every workload naming call; without the memo each constraint names itself."""
    calls = Counter()
    original = cp_sat_workload.policy_name

    def counted(policy, **kwargs):
        calls[policy['id'], tuple(kwargs['person_ids'])] += 1
        return original(policy, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cp_sat_workload, 'policy_name', counted)
        if not memoized:
            patch.setattr(cp_sat_workload, 'cache', lambda function: function)
        options = GenerationOptions.model_validate(data.get('generation_options') or {})
        prepared = cp_sat._prepare(data, 30, 1, SolverControl(), options, False, False)
    assert 'model' in prepared, prepared.get('status')
    return prepared, calls


def test_memoized_workload_names_match_per_constraint_names_byte_for_byte(h, monkeypatch):
    data = workload_snapshot(h)
    before = deepcopy(data)
    memoized, once = prepare(data, monkeypatch, memoized=True)
    uncached, each = prepare(data, monkeypatch, memoized=False)

    assert once.keys() == each.keys() and len({policy for policy, _ in once}) == 4
    assert set(once.values()) == {1}
    assert max(each.values()) > 1  # several windows of one person's rule share the same name
    assert str(memoized['model'].proto) == str(uncached['model'].proto)
    assert memoized['data']['_solver_provenance'] == uncached['data']['_solver_provenance']
    assert list(memoized['data']['_solver_provenance']) == list(uncached['data']['_solver_provenance'])
    names = [c.name for c in memoized['model'].proto.constraints if c.name.startswith('policy:')]
    assert len(names) > len(once)
    # Preparation works on its own copy: no name cache or provenance leaks into the caller's snapshot.
    assert data == before
    assert not {key for key in data if key in {'_policy_name_static', '_solver_provenance'}}
