"""The planner's shared leave read (schedule.ts scheduleLeave, the real compiled bundle in Node, fetch stubbed) is kept
per department leave display setting: a planner session whose account now carries a changed setting reads leave again,
so a newly permitted type shows and a newly restricted type is never served from a reply read under the wider setting,
even before (or without) the live change that forgets kept replies."""
import json
import subprocess

from .test_client_autoschedule_live import GLOBALS


def test_a_changed_leave_display_setting_reads_leave_again(client_modules):
    schedule = (client_modules/'schedule.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        # The server discloses the type as the department's current setting allows (leave_disclosure.py).
        "let mode='none';const sent=[];globalThis.fetch=async p=>{sent.push(p);const shown=mode!=='none';"
        "return new Response(JSON.stringify({availability:[{id:'a1',person_id:'p2',leave_type_id:shown?'t1':null,"
        "leave_type_name:shown?'Synthetic leave':''}],availability_partial:false}),{status:200});};"
        f"const s=await import({json.dumps(schedule)});"
        "const me=display=>({identity_id:'i1',person_id:'p1',roles:['coordinator'],department:{id:'d1',leave_reason_display:display},"
        "organisation:{timezone:'UTC',input_revision:4,availability_revision:7}});"
        "const source={current_input_revision:4,current_availability_revision:7};"
        "const read=async display=>(await s.scheduleLeave(me(display),'2026-12-07','2026-12-14',source).p).availability[0].leave_type_name;"
        "const out={};out.hidden=await read('none');out.sameSetting=(await read('none'),sent.length);"
        # Broadened: the account says 'type' (its /api/me read) before any live change forgets the kept reply.
        "mode='type';out.broadened=await read('type');"
        # Restricted again: a reply read under the wider setting is never served.
        "mode='none';out.restricted=await read('none');out.sent=sent.length;"
        "console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {'hidden': '', 'sameSetting': 1, 'broadened': 'Synthetic leave', 'restricted': '', 'sent': 3}


def test_the_people_timeline_reads_again_when_the_leave_display_setting_changes(client_modules):
    """People › Timeline keeps its window reads (person_timeline.ts) per leave display setting too: an account whose
    setting changed (app.ts setLeaveDisplay from /api/me) asks again; an unchanged one shares the kept answer, and a
    setting narrowed again is served only the answer read under that setting, never the wider one's."""
    findings, timeline = ((client_modules/name).as_uri() for name in ('findings.js', 'person_timeline.js'))
    line = {'people': [{'id': 'p1', 'areas': [{'label': 'FM'}]}], 'layers': [], 'timezone': 'UTC', 'offset': 0,
            'has_more': False}
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        f"const sent=[],line={json.dumps(line)};globalThis.fetch=async p=>{{sent.push(p);"
        # Each answer names the setting it was read under (its area label), so the test sees which one is served.
        "const a={...line,people:[{id:'p1',areas:[{label:f.leaveShown()}]}]};return new Response(JSON.stringify(a),{status:200});};"
        f"const f=await import({json.dumps(findings)}),pt=await import({json.dumps(timeline)});"
        "const rebuild=()=>new Promise(done=>{const tl=pt.peopleTimeline({areasChanged:()=>done(tl.worksIn('p1')[0])});tl.worksIn('p1');});"
        "const out={};f.setLeaveDisplay('none','p1');await rebuild();out.same=[await rebuild(),sent.length];"
        "f.setLeaveDisplay('type','p1');out.broadened=[await rebuild(),sent.length];"
        "f.setLeaveDisplay('none','p1');out.restricted=[await rebuild(),sent.length];"
        "console.log(JSON.stringify(out));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {'same': ['none', 1], 'broadened': ['type', 2],
                                                                 'restricted': ['none', 2]}
