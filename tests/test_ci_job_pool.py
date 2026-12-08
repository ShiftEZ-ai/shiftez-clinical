"""Every workflow run fits the project's job pool (r54 4.1); the bound counts matrices, waves, needs and calls."""
from datetime import date
import json
from pathlib import Path
import shutil
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import job_pool


def workflow(root, name, text):
    path = root / ".github/workflows" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def settings_root(tmp_path, **changes):
    data = json.loads((job_pool.ROOT / ".github/ci-settings.json").read_text(encoding="utf-8")) | changes
    (tmp_path / ".github").mkdir(exist_ok=True)
    (tmp_path / ".github/ci-settings.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path


def test_every_workflow_fits_the_job_pool():
    widths = {path.name: job_pool.worst_case(path) for path in job_pool.workflows()}
    assert widths and {name: width for name, width in widths.items() if width > job_pool.pool()} == {}


def test_every_budget_increase_is_unexpired_and_ends_within_30_days():
    # Real clock: an expired increase fails here until result reuse lands or a reviewed PR renews it.
    assert job_pool.limit() >= job_pool.pool()


def test_a_budget_increase_raises_the_limit_only_until_it_expires(tmp_path):
    increase = {"what": "PR runs concurrent jobs", "measured_burst": 106,
                "reason": "Full shard plans until result reuse lands.", "expires": "2027-01-07"}
    root = settings_root(tmp_path, pool=57, budget_increases=[increase])
    assert job_pool.limit(root, today=date(2026, 12, 8)) == 106
    assert job_pool.limit(root, today=date(2027, 1, 7)) == 106
    with pytest.raises(ValueError, match="expired on 2027-01-07"):
        job_pool.limit(root, today=date(2027, 1, 8))
    with pytest.raises(ValueError, match="more than 30 days ahead"):
        job_pool.limit(root, today=date(2026, 12, 7))
    assert job_pool.limit(settings_root(tmp_path, pool=57, budget_increases=[]), today=date(2027, 1, 8)) == 57


def test_a_limit_is_a_number_or_one_value_for_a_named_event_and_another_for_the_rest():
    choice = "${{ github.event_name == 'pull_request' && 3 || 26 }}"
    assert job_pool.parallel_limit(None, "push") is None
    assert job_pool.parallel_limit("12", "push") == 12
    assert job_pool.parallel_limit(choice, "pull_request") == 3
    assert job_pool.parallel_limit(choice, "schedule") == 26
    assert job_pool.parallel_limit(choice, None) == 26
    for unbounded in ("${{ fromJSON(needs.checks.outputs.width) }}", "${{ inputs.width }}", "0"):
        with pytest.raises(ValueError, match="no fixed upper bound"):
            job_pool.parallel_limit(unbounded, "push")


def test_run_time_matrices_count_at_their_limit_and_need_one(tmp_path):
    path = workflow(tmp_path, "plan.yml", """
on: push
jobs:
  plan: {runs-on: ubuntu-24.04, steps: [{run: 'true'}]}
  shards:
    needs: plan
    runs-on: ubuntu-24.04
    strategy:
      max-parallel: 9
      matrix:
        shard: ${{ fromJSON(needs.plan.outputs.shards) }}
        replica: [1, 2]
    steps: [{run: 'true'}]
""")
    assert job_pool.worst_case(path) == 9
    path.write_text(path.read_text(encoding="utf-8").replace("      max-parallel: 9\n", ""), encoding="utf-8")
    with pytest.raises(ValueError, match="run-time matrix needs a fixed max-parallel"):
        job_pool.worst_case(path)


def test_static_matrices_count_every_row_up_to_their_limit(tmp_path):
    path = workflow(tmp_path, "grid.yml", """
on: push
jobs:
  grid:
    runs-on: ubuntu-24.04
    strategy:
      matrix: {os: [a, b, c], python: ['3.12', '3.13'], include: [{os: d, python: '3.13'}], exclude: [{os: a}]}
    steps: [{run: 'true'}]
  capped:
    runs-on: ubuntu-24.04
    strategy: {max-parallel: 2, matrix: {part: [1, 2, 3]}}
    steps: [{run: 'true'}]
""")
    assert job_pool.worst_case(path) == 7 + 2


def test_jobs_ordered_by_needs_do_not_add_and_independent_branches_do(tmp_path):
    path = workflow(tmp_path, "graph.yml", """
on: push
jobs:
  first: {runs-on: ubuntu-24.04, steps: [{run: 'true'}]}
  wide:
    needs: first
    runs-on: ubuntu-24.04
    strategy: {matrix: {part: [1, 2, 3, 4]}}
    steps: [{run: 'true'}]
  beside: {needs: first, runs-on: ubuntu-24.04, steps: [{run: 'true'}]}
  after: {needs: beside, runs-on: ubuntu-24.04, steps: [{run: 'true'}]}
  last: {needs: [wide, after], runs-on: ubuntu-24.04, steps: [{run: 'true'}]}
""")
    # wide (4) runs beside either beside or after, never with first or last.
    assert job_pool.worst_case(path) == 5


def test_called_workflows_multiply_and_take_the_callers_event(tmp_path):
    workflow(tmp_path, "called.yml", """
on: workflow_call
jobs:
  a: {runs-on: ubuntu-24.04, steps: [{run: 'true'}]}
  b:
    runs-on: ubuntu-24.04
    strategy: {max-parallel: "${{ github.event_name == 'pull_request' && 1 || 2 }}", matrix: {part: [1, 2, 3]}}
    steps: [{run: 'true'}]
""")
    caller = workflow(tmp_path, "caller.yml", """
on: pull_request
jobs:
  fan:
    strategy: {max-parallel: 4, matrix: {part: [1, 2, 3, 4, 5]}}
    uses: ./.github/workflows/called.yml
""")
    assert job_pool.worst_case(caller) == 4 * (1 + 1)
    assert job_pool.worst_case(tmp_path / ".github/workflows/called.yml") == 1 + 2
    caller.write_text(caller.read_text(encoding="utf-8").replace("./.github/workflows/called.yml",
                                                                 "example/actions/.github/workflows/x.yml@v1"))
    with pytest.raises(ValueError, match="cannot bound the jobs"):
        job_pool.worst_case(caller)


def test_the_check_fails_the_former_full_suite_waves(tmp_path):
    for name in ("ci.yml", "ci-tests.yml"):
        shutil.copy(job_pool.WORKFLOWS / name, workflow(tmp_path, name, ""))
    ci = tmp_path / ".github/workflows/ci.yml"
    text = ci.read_text(encoding="utf-8")
    assert job_pool.workflow_width(ci, "pull_request") == 12 + 3 + 2
    assert job_pool.worst_case(ci) == 12 + 26 + 2
    former_unit = "max-parallel: ${{ github.event_name == 'pull_request' && 12 || 36 }}\n"
    ci.write_text(text.replace("max-parallel: 12\n", former_unit)
                  .replace("&& 3 || 26 }}", "&& 3 || 56 }}"), encoding="utf-8")
    assert job_pool.worst_case(ci) == 36 + 56 + 2 > job_pool.pool()
