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


def test_schedule_default_landing_keeps_bare_schedule_width_parity_across_roles_and_states(client_modules):
    """Single-source Schedule default landing: bare `#schedule` lands on the published schedule consistently across
    desktop (1440 / canAutoOpenDraft=true) and phone (390 / canAutoOpenDraft=false) for every role and data state,
    while explicit `?edit=`/`?approve=` links target that rota and explicit planning routes keep actionable selection."""
    script = (
        f"const m=await import({json.dumps((client_modules / 'schedule.js').as_uri())});"
        f"const g=await import({json.dumps((client_modules / 'generated.js').as_uri())});"
        f"const roles={json.dumps(ROLE_NAMES)};"
        "const plannerRoles=new Set([...g.CAPABILITIES['ui.coordinator'],...g.CAPABILITIES['ui.approver'],...g.CAPABILITIES['ui.programme_lead'],...g.CAPABILITIES['ui.auditor']]);"
        "const today='2026-10-03';"
        "const pub={id:'pub-1',status:'published',starts_on:'2026-09-27',ends_on:'2026-10-04'};"
        "const futurePub={id:'pub-2',status:'published',starts_on:'2026-10-04',ends_on:'2026-10-14'};"
        "const emptyDraft={id:'draft-empty',status:'draft',starts_on:'2026-10-03',ends_on:'2026-10-10',health:{checked:false}};"
        "const populatedDraft={id:'draft-full',status:'draft',starts_on:'2026-10-03',ends_on:'2026-10-10',health:{checked:true,staffed:4}};"
        "const futureDraft={id:'draft-future',status:'draft',starts_on:'2026-11-01',ends_on:'2026-11-08',health:{checked:false}};"
        "const submittedRota={id:'sub-1',status:'submitted',starts_on:'2026-10-03',ends_on:'2026-10-10'};"
        "const base={bareSchedule:true,datedRoute:false,explicitEdit:'',hasSource:false,hasPerson:false,view:'week',planDay:'',today,weekStart:6};"
        "const scenarios={"
        "  published_and_empty_draft:[pub,emptyDraft],"
        "  published_and_populated_draft:[pub,populatedDraft],"
        "  future_published_and_empty_draft:[futurePub,futureDraft],"
        "  only_empty_draft:[emptyDraft],"
        "  only_populated_draft:[populatedDraft],"
        "  published_and_submitted:[pub,submittedRota],"
        "};"
        "const bareParity={};"
        "for(const [name,rotas] of Object.entries(scenarios)){"
        "  bareParity[name]={};"
        "  for(const role of roles){"
        "    const plannerRole=plannerRoles.has(role);"
        "    const desktop=m.scheduleDefaultLanding({...base,plannerRole,canAutoOpenDraft:plannerRole,rotas,roles:[role],reviewIds:new Set(['sub-1'])});"
        "    const phone=m.scheduleDefaultLanding({...base,plannerRole,canAutoOpenDraft:false,rotas:[],roles:[role]});"
        "    bareParity[name][role]={desktop,phone};"
        "  }"
        "}"
        "const explicitUndated=m.scheduleDefaultLanding({...base,bareSchedule:false,explicitEdit:'draft-empty',plannerRole:true,canAutoOpenDraft:true,rotas:[pub,emptyDraft],roles:['coordinator']});"
        "const explicitDated=m.scheduleDefaultLanding({...base,bareSchedule:false,datedRoute:true,planDay:'2026-10-05',explicitEdit:'draft-empty',plannerRole:true,canAutoOpenDraft:true,rotas:[pub,emptyDraft],roles:['coordinator']});"
        "const explicitNone=m.scheduleDefaultLanding({...base,bareSchedule:false,explicitEdit:'none',plannerRole:true,canAutoOpenDraft:true,rotas:[pub,emptyDraft],roles:['coordinator']});"
        "const explicitSource=m.scheduleDefaultLanding({...base,bareSchedule:false,hasSource:true,plannerRole:true,canAutoOpenDraft:true,rotas:[pub,emptyDraft],roles:['coordinator']});"
        "const plannerOnlyDraft=m.scheduleDefaultLanding({...base,bareSchedule:false,plannerRole:true,canAutoOpenDraft:true,rotas:[emptyDraft],roles:['coordinator']});"
        "const plannerPublishedTodayFutureDraft=m.scheduleDefaultLanding({...base,bareSchedule:false,plannerRole:true,canAutoOpenDraft:true,rotas:[pub,futureDraft],roles:['coordinator']});"
        "const plannerNeedsReview=m.scheduleDefaultLanding({...base,bareSchedule:false,plannerRole:true,canAutoOpenDraft:true,rotas:[submittedRota],roles:['approver']});"
        "const plannerWithReview=m.scheduleDefaultLanding({...base,bareSchedule:false,plannerRole:true,canAutoOpenDraft:true,rotas:[submittedRota],roles:['approver'],reviewIds:new Set(['sub-1'])});"
        "const datedDraft=m.scheduleDefaultLanding({...base,bareSchedule:false,datedRoute:true,planDay:'2026-10-05',plannerRole:true,canAutoOpenDraft:true,rotas:[emptyDraft],roles:['coordinator']});"
        "const phonePlanningRoute=m.scheduleDefaultLanding({...base,bareSchedule:false,plannerRole:true,canAutoOpenDraft:false,rotas:[emptyDraft],roles:['coordinator']});"
        "console.log(JSON.stringify({plannerRoles:[...plannerRoles],bareParity,explicitUndated,explicitDated,explicitNone,explicitSource,plannerOnlyDraft,plannerPublishedTodayFutureDraft,plannerNeedsReview,plannerWithReview,datedDraft,phonePlanningRoute}));"
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script],
                            capture_output=True, text=True, check=True, timeout=30)
    got = json.loads(result.stdout)
    planner_roles = set(got['plannerRoles'])

    for scenario, by_role in got['bareParity'].items():
        for role in ROLE_NAMES:
            expected = {
                'mode': 'published',
                'workspaceId': '',
                'draftNone': role in planner_roles,
                'jumpToDraft': False,
                'draftWhy': '',
                'needsReviewCheck': False,
            }
            assert by_role[role]['desktop'] == expected, (scenario, role, by_role[role]['desktop'])
            assert by_role[role]['phone'] == expected, (scenario, role, by_role[role]['phone'])
            assert by_role[role]['desktop'] == by_role[role]['phone'], (scenario, role)

    assert got['explicitUndated'] == {
        'mode': 'explicit-draft', 'workspaceId': 'draft-empty', 'draftNone': False,
        'jumpToDraft': True, 'draftWhy': '', 'needsReviewCheck': False,
    }
    assert got['explicitDated'] == {
        'mode': 'explicit-draft', 'workspaceId': 'draft-empty', 'draftNone': False,
        'jumpToDraft': False, 'draftWhy': '', 'needsReviewCheck': False,
    }
    assert got['explicitNone']['mode'] == 'published' and got['explicitNone']['draftNone'] is True
    assert got['explicitSource']['mode'] == 'published' and got['explicitSource']['draftNone'] is True
    assert got['plannerOnlyDraft'] == {
        'mode': 'auto-draft', 'workspaceId': 'draft-empty', 'draftNone': False,
        'jumpToDraft': True, 'draftWhy': 'covers today', 'needsReviewCheck': False,
    }
    assert got['plannerPublishedTodayFutureDraft'] == {
        'mode': 'published', 'workspaceId': '', 'draftNone': True,
        'jumpToDraft': False, 'draftWhy': '', 'needsReviewCheck': False,
    }
    assert got['plannerNeedsReview']['mode'] == 'published' and got['plannerNeedsReview']['needsReviewCheck'] is True
    assert got['plannerWithReview'] == {
        'mode': 'auto-draft', 'workspaceId': 'sub-1', 'draftNone': False,
        'jumpToDraft': True, 'draftWhy': 'covers today', 'needsReviewCheck': False,
    }
    assert got['datedDraft'] == {
        'mode': 'auto-draft', 'workspaceId': 'draft-empty', 'draftNone': False,
        'jumpToDraft': True, 'draftWhy': 'covers the linked day', 'needsReviewCheck': False,
    }
    assert got['phonePlanningRoute'] == {
        'mode': 'published', 'workspaceId': '', 'draftNone': False,
        'jumpToDraft': False, 'draftWhy': '', 'needsReviewCheck': False,
    }
