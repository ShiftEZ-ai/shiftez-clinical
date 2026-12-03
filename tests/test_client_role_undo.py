"""Exercise the client Undo registry through the compiled command path."""
import json
import subprocess


def test_undo_role_revoke_restores_the_binding_at_its_revoked_revision(client_modules):
    script = """
globalThis.location = {hash: ''};
globalThis.history = {pushState() {}, replaceState() {}};
globalThis.document = {
  cookie: '',
  createElement: () => ({classList: {contains: () => false, add() {}, remove() {}}, setAttribute() {}})
};
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
const requests = [];
globalThis.fetch = async (_path, options) => {
  requests.push(JSON.parse(options.body));
  return Response.json({record: {id: 'binding-1', revision: 3, revoked: true}});
};
const api = await import(process.argv[1]);
await api.command('role.revoke', {reason: 'End access'}, 'binding-1', 2);
await api.takeUndo().run();
console.log(JSON.stringify(requests[1]));
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script, (client_modules / 'api.js').as_uri()],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {
        'kind': 'role.restore', 'payload': {'reason': 'Undo'},
        'target_id': 'binding-1', 'expected_revision': 3,
    }
