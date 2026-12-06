"""D-001: default rotas follow action capabilities, never a role-name ordering."""
import json
import subprocess

from packages.contracts.schemas import ROLE_NAMES


def test_rota_actions_and_default_order_follow_capabilities(client_modules):
    script = (
        f"const m=await import({json.dumps((client_modules / 'schedule.js').as_uri())});"
        f"const g=await import({json.dumps((client_modules / 'generated.js').as_uri())});"
        f"const roles={json.dumps(ROLE_NAMES)};"
        "const states=['draft','submitted','approved','published'];"
        "const rotas=[...states.map(status=>({id:status,status})),{id:'allowed',status:'submitted'}];"
        "const result=(reviewIds)=>Object.fromEntries(roles.map(r=>[r,m.defaultRota(rotas,[r],new Set(reviewIds))?.id??null]));"
        "console.log(JSON.stringify({capabilities:g.CAPABILITIES,"
        "actions:Object.fromEntries(roles.map(r=>[r,Object.fromEntries(states.map(s=>[s,m.actsOn(s,[r])]))])),"
        "withoutReview:result([]),withReview:result(['allowed'])}));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script],
                            capture_output=True, text=True, check=True, timeout=30)
    got = json.loads(result.stdout)
    keys = {'approved': 'workspace.publish', 'draft': 'planning.draft'}
    for role in ROLE_NAMES:
        for state in ('draft', 'submitted', 'approved', 'published'):
            expected = state in keys and role in got['capabilities'][keys[state]]
            assert got['actions'][role][state] is expected, (role, state)
        actions = got['actions'][role]
        assert got['withoutReview'][role] == ('approved' if actions['approved'] else 'draft' if actions['draft'] else None)
        assert got['withReview'][role] == ('approved' if actions['approved'] else 'allowed')
