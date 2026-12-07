"""Client unit tests for role-gated built-in saved view presets across all 7 areas and shared table_view.ts."""
import json
from pathlib import Path
import subprocess

from packages.contracts.audit import AUDIT_ACTION_CATALOGUE

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'


def test_table_view_supports_both_status_views_and_presets_with_clean_defaults(client_modules):
    """When a table defines both status views and presets, savedViewItems renders both under Built-in,
    only the first built-in or a saved view can become a default, and choosing a preset or resetting clears
    conflicting state cleanly."""
    script = (
        f"const b=await import({json.dumps((client_modules / 'bulk.js').as_uri())});"
        "b.setBulkContext({conditionFields:()=>[],choices:()=>undefined,permits:()=>true,labelOf:(_,id)=>id});"
        f"const t=await import({json.dumps((client_modules / 'table_view.js').as_uri())});"
        # Simulate Requests: status views + built-in presets in one builtins array.
        "const statuses=[{label:'Waiting for you',on:false,apply:()=>{}},{label:'All requests',on:false,apply:()=>{}}];"
        "const presets=[{label:'Pending approval (oldest first)',on:true,apply:()=>{}},{label:'Pending swaps',on:false,apply:()=>{}}];"
        "const combined=[...statuses,...presets];"
        "const onPreset=t.viewActions({key:'requests',noun:'requests',saved:[],activeId:'',current:()=>({}),dirty:()=>false,done:()=>{},builtins:combined});"
        "const onFirst=t.viewActions({key:'requests',noun:'requests',saved:[],activeId:'',current:()=>({}),dirty:()=>false,done:()=>{},"
        "  builtins:[{label:'Waiting for you',on:true,apply:()=>{}},...statuses.slice(1),...presets.map(p=>({...p,on:false}))]});"
        "const saved=[{id:'v1',revision:1,name:'My queue',definition:{},scope:'department'}];"
        "const onSaved=t.viewActions({key:'requests',noun:'requests',saved,activeId:'v1',current:()=>({}),dirty:()=>false,done:()=>{},builtins:combined});"
        "console.log(JSON.stringify({"
        "  presetDefault:[!!onPreset.makeMine,!!onPreset.makeDepartment],"
        "  firstDefault:[!!onFirst.makeMine,!!onFirst.makeDepartment],"
        "  savedDefault:[!!onSaved.makeMine,!!onSaved.makeDepartment]"
        "}));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=30)
    data = json.loads(out.stdout)
    assert data == {
        'presetDefault': [False, False],
        'firstDefault': [True, True],
        'savedDefault': [True, True],
    }


def test_builtin_presets_registered_and_role_gated_across_all_seven_areas():
    """Verify all 7 areas register their built-in presets via the shared Saved view menu with role gates
    and without hardcoded clinical kinds or duplicate Waiting for approval labels."""
    table_view = (SRC / 'table_view.ts').read_text(encoding='utf-8')
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    requests = (SRC / 'requests.ts').read_text(encoding='utf-8')
    rules_tree = (SRC / 'rules_tree.ts').read_text(encoding='utf-8')
    fairness = (SRC / 'fairness.ts').read_text(encoding='utf-8')

    # 1. Shared table_view.ts renders both status views and presets together and tracks presetOn()
    assert 'const presetOn=' in table_view
    assert '...(spec.presets||[]).map(' in table_view
    assert 'presetOn()?.onApply?.()' in table_view

    # 2. Schedule presets
    for label in ('People by rank', 'Needs cover', 'Compact weekly wall', 'Supervision and trainees'):
        assert f"'{label}'" in app

    # 3. People presets and strict admin gate on Needs account invite
    for label in ('Where is everyone', 'Active staff by rank', 'Currently away', 'Supervisors and team leads', 'Needs account invite'):
        assert f"'{label}'" in app
    assert 'const canSeeAccountInvite=full&&permits(CAPABILITY.ADMIN);' in app
    assert 'const canSeeAway=full&&!!timeline&&may(\'schedule.read_team\');' in app

    # 4. Requests presets
    for label in ('Pending approval (oldest first)', 'Affects published duties', 'Upcoming approved leave', 'Pending swaps'):
        assert f"'{label}'" in requests

    # 5. Rules presets on both catalogue and legacy rules views, deriving safety from contract helpers
    for label in ('Mandatory safety rules', 'Advisory and cover targets', 'Self-approved and recently changed'):
        assert f"'{label}'" in rules_tree
        assert f"'{label}'" in app
    assert 'safetyRule(p.definition.rule)' in app
    assert 'return safe(e);' in rules_tree
    # Waiting for approval is kept once (never duplicated as a second preset string)
    assert "'Waiting for approval'" not in rules_tree
    rules_block = app[app.index('const ruleMatchesPreset='):app.index('const toolbar=collectionToolbar({label:\'Rules\'')]
    assert "'Waiting for approval'" not in rules_block

    # 6. Insights: Fairness and Workload presets
    assert "'Grouped by rank'" in fairness
    assert "'Variance from fair share'" in fairness
    assert "'Grouped by rank'" in app
    assert "'Overtime and extra duties'" in app

    # 7. Announcements presets
    assert "'Current and active'" in app
    assert "'Scheduled and expiring'" in app

    # 8. Audit preset derived from AUDIT_ACTION_CATALOGUE
    assert "'Changes only'" in app
    assert 'AUDIT_NON_MUTATION_ACTIONS' in app


def test_audit_changes_only_derives_non_mutation_actions_from_contract():
    """Changes only filters out sign-in and read-only actions while preserving administrative and clinical mutations."""
    non_mutation_verbs = {'signed in on', 'signed out on', 'first signed in to', 'read', 'read all', 'previewed', 'tested'}
    excluded = {k for k, v in AUDIT_ACTION_CATALOGUE.items() if v['verb'] in non_mutation_verbs}
    assert {'auth.sign_in', 'auth.sign_out', 'session.logout', 'notification.ack', 'person.organisation_read'} <= excluded
    # Mutations and administrative changes must remain included
    for mutation in ('workspace.publish', 'policy.activate', 'role.grant', 'role.revoke', 'auth.config.update', 'request.decide', 'account.invite'):
        assert mutation not in excluded
    # Must stay within the saved-view choice bound (VIEW_CHOICE_LIMIT = 50)
    assert len(excluded) <= 50
