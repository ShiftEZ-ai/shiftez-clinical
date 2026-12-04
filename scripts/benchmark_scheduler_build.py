"""Measure full-objective CP-SAT construction on one sealed synthetic input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def git(checkout, *args):
    return subprocess.check_output(['git', '-C', str(checkout), *args], text=True).strip()


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path)
    parser.add_argument('commit')
    parser.add_argument('tree')
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('snapshot_sha256')
    args = parser.parse_args()
    checkout = args.checkout.resolve(strict=True)
    if (git(checkout, 'rev-parse', 'HEAD') != args.commit or
            git(checkout, 'rev-parse', 'HEAD^{tree}') != args.tree or
            git(checkout, 'status', '--porcelain=v1')):
        parser.error('Source identity or clean checkout does not match')
    if os.environ.get('PYTHONHASHSEED') != '0' or sys.flags.ignore_environment:
        parser.error('Run with PYTHONHASHSEED=0 and Python environment enabled')

    raw = args.snapshot.read_bytes()
    digest = sha256(raw)
    if digest != args.snapshot_sha256:
        parser.error('Frozen snapshot bytes changed')
    data = json.loads(raw)
    if (len(data['people']), len(data['shifts'])) != (150, 532):
        parser.error('Expected the frozen weighted department fixture')
    canonical = sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode())
    if canonical != digest:
        parser.error('Expected the canonical snapshot written by the fixture')
    sys.path.insert(0, str(checkout))
    import ortools
    from ortools.sat.python import cp_model
    from packages.domain import cp_sat
    from packages.domain.solver_resume import pack
    if Path(cp_sat.__file__).resolve() != checkout / 'packages/domain/cp_sat.py':
        parser.error('Imported compiler does not match the checkout')
    locked_versions = [line.split()[0].removeprefix('ortools==')
                       for line in (checkout / 'requirements/runtime.lock').read_text(encoding='utf-8').splitlines()
                       if line.startswith('ortools==')]
    if locked_versions != [ortools.__version__]:
        parser.error('Installed OR-Tools does not match the runtime lock')

    samples, captures = [], []
    prepare = cp_sat._prepare

    def timed_prepare(*pos, **kw):
        wall, cpu = time.perf_counter_ns(), time.process_time_ns()
        try:
            return prepare(*pos, **kw)
        finally:
            samples.append({'wall_ns': time.perf_counter_ns() - wall,
                            'cpu_ns': time.process_time_ns() - cpu})

    def capture(model, tiers):
        captures.append((model, tiers))

    cp_sat._prepare = timed_prepare
    try:
        result = cp_sat.generate(data, 300, workers=2, _on_objectives=capture)
    finally:
        cp_sat._prepare = prepare
    if result['status'] != 'model_ready' or len(samples) != 1 or len(captures) != 1:
        parser.error(f'Expected one valid build, got {result["status"]}, {len(samples)} build calls')
    [sample], [(model, tiers)] = samples, captures
    peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    with TemporaryDirectory() as directory:
        model_file = Path(directory) / 'model.pb'
        if not model.export_to_file(str(model_file)):
            parser.error('Could not export the prepared model')
        proto = model_file.read_bytes()
    objectives = [(name, tolerance, pack(cp_model.LinearExpr.sum(penalties)))
                  for name, penalties, tolerance in tiers]
    cgroups = {}
    for name in ('cpu.max', 'memory.max'):
        path = Path('/sys/fs/cgroup') / name
        cgroups[name] = path.read_text().strip() if path.is_file() else None
    print(json.dumps({'commit': args.commit, 'tree': args.tree, 'file_sha256': digest,
        'snapshot_sha256': canonical, 'status': result['status'], 'model_sha256': sha256(proto),
        'objective_sha256': sha256(json.dumps(objectives, separators=(',', ':')).encode()),
        'model_proto_bytes': len(proto), 'variables': len(model.proto.variables),
        'constraints': len(model.proto.constraints), 'model_stats': model.model_stats(),
        'workers': 2, 'allowance_seconds': 300, 'options': result['effective_options'],
        'python': sys.version.split()[0], 'ortools': ortools.__version__, 'hash_seed': 0,
        'cgroups': cgroups, 'visible_cpus': len(os.sched_getaffinity(0)),
        'visible_memory_bytes': os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES'),
        'process_peak_rss_through_build_kib': peak_rss,
        'preparation': sample}, sort_keys=True))


if __name__ == '__main__':
    main()
