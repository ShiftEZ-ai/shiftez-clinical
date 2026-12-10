"""Issue 3276: All checks (issues.ts) says a check that is still queued for the worker is pending, on its counts line and in
its Undo message, from the one scope the Fix list reads (api.ts serverChecking). Real compiled client modules in Node."""
import json
import subprocess

from .test_client_autoschedule_live import GLOBALS

PENDING = {'scope': 'command_changes', 'fingerprint': 'f1', 'stale_since': '2026-10-04T08:00:00+00:00'}
CHECKED = {'fingerprint': 'f2'}


def run(client_modules, body):
    script = (GLOBALS + f"const m=await import({json.dumps((client_modules / 'issues.js').as_uri())});const out={{}};"
              + body + "console.log(JSON.stringify(out));")
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_counts_say_a_queued_check_is_pending_and_never_hide_a_stale_or_read_only_rota(client_modules):
    out = run(client_modules,
              "const line=(o)=>m.countsLine(1,6,{fresh:true,checking:false,canEdit:true,...o});"
              "out.lines=[line({}),line({checking:true}),line({fresh:false}),line({fresh:false,checking:true}),"
              "line({canEdit:false}),line({checking:true,canEdit:false})];")
    assert out['lines'] == [
        '1 open · 6 resolved',
        '1 open · 6 resolved · Checking…',
        '1 open · 6 resolved · needs checking',
        '1 open · 6 resolved · needs checking',  # inputs changed since: the check to ask for, as before
        '1 open · 6 resolved · read only',
        '1 open · 6 resolved · Checking… · read only',
    ]


def test_undo_says_checked_again_only_once_its_complete_check_has_run(client_modules):
    out = run(client_modules,
              f"const pending={json.dumps(PENDING)},checked={json.dumps(CHECKED)};"
              # The compact reply carries its check at the top level; a full one inside the rota.
              "out.words=[m.undoneWords([{kind:'workspace.undo',result:{validation:pending}}]),"
              "m.undoneWords([{kind:'workspace.undo',result:{workspace:{validation:pending}}}]),"
              "m.undoneWords([{kind:'workspace.undo',result:{validation:checked}}]),"
              "m.undoneWords([{kind:'workspace.undo',result:{workspace:{validation:checked}}}]),"
              "m.undoneWords([{kind:'workspace.undo',result:{validation:checked}},{kind:'workspace.undo',result:{validation:pending}}])];")
    assert out['words'] == [
        'Undone. The previous arrangement is back. Checking the rota…',
        'Undone. The previous arrangement is back. Checking the rota…',
        'Undone. The previous arrangement is back and checked again.',
        'Undone. The previous arrangement is back and checked again.',
        'Undone. The previous arrangement is back. Checking the rota…',
    ]
