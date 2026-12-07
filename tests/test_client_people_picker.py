"""The compiled picker never applies an answer for a session day the form has left."""
from .test_client_autoschedule_live import CLICKS, FAKE_DOM, node


def test_people_picker_discards_a_late_answer_for_the_previous_day(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + (
        "const reads=[];globalThis.fetch=(url,{signal})=>new Promise(resolve=>{"
        "reads.push({day:new URLSearchParams(url.split('?')[1]).get('day'),signal,resolve});});"
        "const scope=m.peoplePickerScope('workspace');"
        "const first=scope.load('2026-10-05'),second=scope.load('2026-10-06');"
        "const saveReady=day=>{try{scope.requireReady(day);return true;}catch{return false;}};"
        "const pending=[scope.ready('2026-10-06'),saveReady('2026-10-06')];"
        "const respond=read=>read.resolve(new Response(JSON.stringify({people:[],sharing:false,has_more:false})));"
        "respond(reads[1]);await second;"
        "respond(reads[0]);await first;"
        "console.log(JSON.stringify({days:reads.map(read=>read.day),aborted:reads[0].signal.aborted,"
        "pending,current:[scope.ready('2026-10-06'),saveReady('2026-10-06')],"
        "stale:[scope.ready('2026-10-05'),saveReady('2026-10-05')]}));"))
    assert result == {'days': ['2026-10-05', '2026-10-06'], 'aborted': True,
                      'pending': [False, False], 'current': [True, True], 'stale': [False, False]}


def test_retrying_a_failed_people_list_lets_the_form_check_its_draft_again(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + (
        "let fail=true;const reads=[];globalThis.fetch=url=>{reads.push(url);return fail?Promise.reject(new TypeError('offline'))"
        ":Promise.resolve(new Response(JSON.stringify({people:[],sharing:false,has_more:false})));};"
        "let settled=0;const scope=m.peoplePickerScope('workspace',undefined,undefined,()=>settled++);"
        "await scope.load('2026-10-06');const failed=[settled,scope.ready('2026-10-06')];"
        "const retry=scope.status.kids.find(k=>k.tag==='button');fail=false;retry.click();"
        "for(let i=0;i<20&&!scope.ready('2026-10-06');i++)await new Promise(r=>setTimeout(r,0));"
        "console.log(JSON.stringify({failed,retried:[settled,scope.ready('2026-10-06')],reads:reads.length}));"))
    assert result == {'failed': [1, False], 'retried': [2, True], 'reads': 2}


def test_a_saved_person_found_by_search_stays_choosable_after_picking_someone_else(client_modules):
    result = node(client_modules, 'people_picker.js', FAKE_DOM + (
        "const people=[{id:'saved',name:'Synthetic Saved',ambiguous:false},{id:'twin',name:'Synthetic Twin',ambiguous:true},"
        "{id:'saved-twin',name:'Synthetic Twin',ambiguous:true}];"
        "const pick=saved=>m.searchChoices(people,saved).map(c=>[c.value,c.disabled]);"
        "console.log(JSON.stringify({saved:pick('saved'),savedTwin:pick('saved-twin'),none:pick(undefined)}));"))
    assert result == {'saved': [['saved', False], ['twin', True], ['saved-twin', True]],
                      'savedTwin': [['saved', False], ['twin', True], ['saved-twin', False]],
                      'none': [['saved', False], ['twin', True], ['saved-twin', True]]}
