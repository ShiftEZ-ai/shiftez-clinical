"""Independent calendar/capacity arithmetic plus migrated API/lifecycle evidence."""
import copy
from datetime import date
import json
import subprocess
import uuid
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from packages.contracts import schemas as s
from packages.domain.finding_identity import finding_key
from packages.domain.generation import citation_finding_key
from packages.domain.resources import closed_intervals
from packages.domain.time import aware
from packages.domain.validation import evaluate
from apps.api.db import transaction
from apps.api import models as m


def pool(h, **changes):
    return h.configure('resource_pools', {'name': 'Synthetic interchangeable equipment', 'starts_on': '2020-01-01',
                                         'capacity': 1, **changes})['record']


def calendar(h, week=None, overrides=None, **changes):
    return h.configure('operating_calendars', {'name': 'Synthetic opening only', 'starts_on': '2020-01-01',
        'definition': {'timezone': 'Etc/GMT-2', 'week': week if week is not None else [
            {'weekday': 6, 'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}],
            'overrides': overrides or []}, **changes})['record']


def update(h, kind, row, **changes):
    keys = s.CATALOGUE_SCHEMAS[kind].model_fields
    value = {k: copy.deepcopy(v) for k, v in row.items() if k in keys}
    value.update(changes)
    return h.configure(kind, value, row['id'], row['revision'])['record']


def attach(h, cal, location=0):
    row = next(r for r in h.get('admin','/api/catalogues')['locations'] if r['id']==h.seed['locations'][location])
    return update(h, 'locations', row, calendar_id=cal['id'])


def typ(h, resource, **definition):
    return h.configure('assignment_types', {'name':'Resource-consuming synthetic duty', 'starts_on':'2020-01-01',
        'definition': {'resources':[{'resource_pool_id':resource['id'],'units':1}], **definition}})['record']


def codes(result):
    return {f['code'] for f in result['validation']['findings']}


@pytest.mark.parametrize('windows',[
    [{'start_time':'22:00','end_time':'02:00'}], [{'start_time':'24:00','end_time':'24:00'}],
    [{'start_time':'08:00','end_time':'08:00'}],
    [{'start_time':'08:00','end_time':'12:00'},{'start_time':'11:59','end_time':'14:00'}]])
def test_invalid_opening_windows_do_not_save(windows):
    with pytest.raises(ValidationError):s.OpeningDay(weekday=0,windows=windows)


@pytest.mark.parametrize('changes',[
    {'timezone':'Not/AZone'}, {'timezone':'/absolute/path'},
    {'week':[{'weekday':0},{'weekday':0}]}, {'week':[{'weekday':7}]},
    {'overrides':[{'on':'2026-10-04','label':'one'},{'on':'2026-10-04','label':'two'}]},
    {'javascript':'return true'}, {'schema_version':2}])
def test_unsupported_calendar_definitions_fail_closed(changes):
    with pytest.raises(ValidationError):s.OperatingCalendarDefinition.model_validate({'timezone':'Etc/GMT-2',**changes})


@pytest.mark.parametrize('capacity',[0,-1,1001,True,1.5,'2'])
def test_capacity_is_bounded_integral_not_a_boolean(capacity):
    with pytest.raises(ValidationError):s.ResourcePoolInput(name='Pool',starts_on='2020-01-01',capacity=capacity)


def test_date_replacement_exact_gaps_and_adjacent_windows(h):
    cal=calendar(h,overrides=[{'on':'2026-10-04','label':'Split opening','windows':[
        {'start_time':'08:00','end_time':'09:00'},{'start_time':'10:00','end_time':'11:00'},
        {'start_time':'11:00','end_time':'12:00'}]}])
    attach(h,cal)
    result=h.shift(h.workspace())
    gaps=[f for f in result['validation']['findings'] if f['code']=='CALENDAR_CLOSED']
    assert [(f['start'],f['end']) for f in gaps]==[('2026-10-04T07:00:00+00:00','2026-10-04T08:00:00+00:00')]
    assert not result['validation']['valid']


def test_closed_holiday_then_replacement_opening_changes_validation(h):
    cal=calendar(h,overrides=[{'on':'2026-10-04','label':'Test closed holiday'}]);attach(h,cal)
    result=h.shift(h.workspace());assert 'CALENDAR_CLOSED' in codes(result)
    definition=copy.deepcopy(cal['definition']);definition['overrides'][0]['windows']=[{'start_time':'08:00','end_time':'12:00'}]
    update(h,'operating_calendars',cal,definition=definition)
    assert 'CALENDAR_CLOSED' in codes(h.lifecycle(result['workspace'],'validate'))
    refreshed = h.refresh_draft_baseline(result['workspace'])
    assert h.lifecycle(refreshed,'validate')['validation']['valid']


def inherited_calendar(h, closure):
    room_hours = [{'start_time': '08:00', 'end_time': '16:00'}]
    room_calendar = calendar(h, week=[{'weekday': day, 'windows': room_hours} for day in (6, 0)])
    parent_hours = [{'start_time': '08:00', 'end_time': '12:00'}]
    definition = {'timezone': 'Etc/GMT-2', 'week': [{'weekday': 0, 'windows': parent_hours}]}
    parent_name = 'Synthetic parent site'
    expected = f'“{parent_name}” is closed on Sundays.'
    if closure != 'omitted_weekday':
        definition['week'].append({'weekday': 6, 'windows': [] if closure == 'weekly' else parent_hours})
    if closure == 'override':
        definition['overrides'] = [{'on': '2026-10-04', 'label': 'Shift handover maintenance', 'windows': []}]
        expected = f'“{parent_name}” is closed for “Shift handover maintenance”.'
    if closure == 'date_set':
        dates = h.configure('date_sets', {'name': 'Synthetic holidays', 'entries': [
            {'name': 'Synthetic holiday', 'first_day': '2026-10-04', 'last_day': '2026-10-04'}]})['record']
        definition['date_set_rules'] = [{'date_set_id': dates['id'], 'windows': []}]
        expected = f'“{parent_name}” is closed for “Synthetic holidays”.'
    parent_calendar = calendar(h, name='Synthetic parent opening', definition=definition)
    parent = update(h, 'locations', attach(h, parent_calendar), name=parent_name)
    room = attach(h, room_calendar, location=1)
    update(h, 'locations', room, parent_id=parent['id'])
    return parent, expected


@pytest.mark.parametrize('closure', ['weekly', 'omitted_weekday', 'override', 'date_set'])
def test_inherited_calendar_closure_names_its_source(h, client_modules, closure):
    parent, expected = inherited_calendar(h, closure)
    closed = h.shift(h.workspace(), location=1)
    workspace = closed['workspace']
    findings = [f for f in closed['validation']['findings'] if f['code'] == 'CALENDAR_CLOSED']
    assert len(findings) == 1
    finding = findings[0]
    assert finding['detail']['location_id'] == parent['id'] and finding['severity'] == 'error'
    assert not closed['validation']['valid']
    refusal = h.lifecycle(workspace, 'submit', status=422)['error']
    assert refusal['code'] == 'VALIDATION_FAILED'
    blocked, = refusal['details']['fix_list']['causes']
    assert blocked['safety'] and not blocked['acknowledgeable']

    next_day = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', location=1)
    assert [f['shift_id'] for f in next_day['validation']['findings'] if f['code'] == 'CALENDAR_CLOSED'] == [
        finding['shift_id']]
    path = f"/api/workspaces/{workspace['id']}/fix-list"
    cause, = h.get('coordinator', path + '?view=lean')['causes']
    assert cause['level'] == 'must'
    full_cause, = h.get('coordinator', path)['causes']
    evidence, = full_cause['evidence']

    outside = h.shift(next_day['workspace'], '2026-10-05T12:00:00+02:00', '2026-10-05T16:00:00+02:00', location=1)
    ordinary, = [f for f in outside['validation']['findings']
                 if f['code'] == 'CALENDAR_CLOSED' and f['shift_id'] != finding['shift_id']]
    data = h.snapshot(outside['workspace'])
    original = copy.deepcopy(data)
    assert not evaluate(data)['valid']
    assert data == original
    mixed, = h.get('coordinator', path + '?view=lean')['causes']

    client = """
    const [findingsModule, markerModule, raw] = process.argv.slice(1);
    const {plainFindings} = await import(findingsModule);
    const {findingIssue, issueLabel} = await import(markerModule);
    const findings = JSON.parse(raw);
    console.log(JSON.stringify(findings.map(finding => {
      const plain = plainFindings(structuredClone(finding));
      return [plain.message, issueLabel([findingIssue(finding)]), issueLabel([findingIssue(plain)])];
    })));
    """
    result = subprocess.run(['node', '--input-type=module', '-e', client,
        (client_modules / 'findings.js').as_uri(), (client_modules / 'issue_marker.js').as_uri(),
        json.dumps([finding, ordinary])], capture_output=True, text=True, check=True, timeout=15)
    assert [finding['message'], cause['sentence'], evidence['reason'], blocked['sentence']] == [expected] * 4
    assert ordinary['message'] == 'The required interval is outside configured opening windows'
    prior_finding = {**finding, 'message': ordinary['message']}
    assert prior_finding.pop('display') == {'closed_days': ['2026-10-04']}
    assert finding_key(prior_finding) == finding_key(finding)
    assert citation_finding_key(prior_finding) == citation_finding_key(finding)
    generic = 'The session is outside the opening hours'
    assert expected in mixed['sentence'] and generic in mixed['sentence']
    assert json.loads(result.stdout) == [[words, f'Must fix: {words}', f'Must fix: {words}']
                                         for words in (expected, generic)]


def test_unattached_closed_calendar_has_no_inert_global_authority(h):
    calendar(h,week=[])
    assert h.shift(h.workspace())['validation']['valid']


def test_location_conflict_identifies_published_work(h):
    location = next(r for r in h.get('admin', '/api/catalogues')['locations'] if r['id'] == h.seed['locations'][0])
    update(h, 'locations', location, capacity=1)
    published = h.shift(h.workspace('Published FM clinic'))['workspace']
    h.publish(published)
    draft = h.shift(h.workspace('Alternative FM clinic'), people=[])
    issues = [f for f in draft['validation']['findings'] if f['code'] == 'RESOURCE_CAPACITY']
    assert issues and issues[0]['detail']['published_sessions'] == 1
    assert issues[0]['detail']['scheduled_sessions'] == 2


@pytest.mark.parametrize('capacity', [1, 2, 3])
@pytest.mark.parametrize('adjacent', [False, True])
def test_location_capacity_boundary_keeps_other_setup_checks(h, capacity, adjacent):
    workspace = h.shift(h.workspace())['workspace']
    workspace = (h.shift(workspace, '2026-10-04T10:00:00+02:00', '2026-10-04T14:00:00+02:00', people=[])
                 if adjacent else h.shift(workspace, people=[]))['workspace']
    if adjacent:
        workspace = h.shift(workspace, '2026-10-04T12:00:00+02:00', '2026-10-04T16:00:00+02:00', people=[])['workspace']
    data = h.snapshot(workspace)
    location_id = h.seed['locations'][0]
    data['place_capacity']['limits'][location_id] = capacity
    data['locations'][location_id]['active'] = False
    findings = {finding['code'] for finding in evaluate(data)['findings']}
    assert ('RESOURCE_CAPACITY' in findings) is (capacity < 2)
    assert 'LOCATION_INACTIVE' in findings


def test_clinic_calendar_blocks_duties_and_is_preserved_in_publication(h):
    cal = calendar(h, week=[])
    service = next(r for r in h.get('admin', '/api/catalogues')['services'] if r['id'] == h.seed['services'][0])
    update(h, 'services', service, mode='virtual', calendar_id=cal['id'])
    result = h.shift(h.workspace())
    assert 'CALENDAR_CLOSED' in codes(result)
    h.lifecycle(result['workspace'], 'submit', status=422)
    update(h, 'operating_calendars', cal, definition={'timezone': 'Etc/GMT-2',
        'week': [{'weekday': 6, 'windows': [{'start_time': '08:00', 'end_time': '12:00'}]}]})
    h.lifecycle(result['workspace'], 'submit', status=422)
    published = h.publish(h.refresh_draft_baseline(result['workspace']))
    with transaction(h.app.state.engine) as db:
        snapshot = db.get(m.Publication, published['publication_id']).snapshot
        assert snapshot['services'][service['id']]['mode'] == 'virtual'
        assert cal['id'] in snapshot['operating_calendars']


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_publication_records_only_the_checked_catalogue_rows(request, backend):
    from apps.api.snapshots import publication_snapshot

    h = request.getfixturevalue(backend)
    opening = calendar(h)
    unused = calendar(h, week=[], name='Synthetic separate calendar')
    location = attach(h, opening)
    service = next(row for row in h.get('admin', '/api/catalogues')['services'] if row['id'] == h.seed['services'][0])
    service = update(h, 'services', service, calendar_id=opening['id'])
    draft = h.shift(h.workspace('Synthetic publication catalogue'))['workspace']
    checked = h.snapshot(draft)
    validation = evaluate(checked)
    assert validation['valid']

    update(h, 'locations', location, capacity=(location['capacity'] or 1) + 1)
    update(h, 'services', service, calendar_id=unused['id'])
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        issued = publication_snapshot(db, workspace, validation, data=checked)

    assert issued['locations'][location['id']] == checked['locations'][location['id']]
    assert issued['services'][service['id']] == checked['services'][service['id']]
    assert issued['operating_calendars'][opening['id']] == checked['operating_calendars'][opening['id']]
    assert unused['id'] not in issued['operating_calendars']
    assert set(issued['services']) == {service['id']}


@pytest.mark.parametrize('change',[{'active':False},{'starts_on':'2026-10-05'},{'ends_on':'2026-10-04'}])
def test_calendar_effective_lifecycle_is_consumed(h,change):
    cal=calendar(h,**change);attach(h,cal)
    assert 'CALENDAR_CLOSED' in codes(h.shift(h.workspace()))


def test_calendar_effective_override_outside_range_rejected(h):
    h.configure('operating_calendars',{'name':'Out of range','starts_on':'2026-10-05',
        'definition':{'timezone':'Etc/GMT-2','overrides':[{'on':'2026-10-04','label':'Not effective'}]}},status=422)


def test_calendar_parent_intersection_and_overnight_midnight_exclusive(h):
    cal=calendar(h,week=[{'weekday':6,'windows':[{'start_time':'22:00','end_time':'24:00'}]},
                         {'weekday':0,'windows':[{'start_time':'00:00','end_time':'02:00'}]}])
    parent=attach(h,cal)
    row=next(r for r in h.get('admin','/api/catalogues')['locations'] if r['id']==h.seed['locations'][1])
    update(h,'locations',row,parent_id=parent['id'])
    result=h.shift(h.workspace(),start='2026-10-04T22:00:00+02:00',end='2026-10-05T02:00:00+02:00',location=1)
    assert result['validation']['valid']
    definition=copy.deepcopy(cal['definition']);definition['week'][1]['windows']=[]
    update(h,'operating_calendars',cal,definition=definition)
    assert h.lifecycle(result['workspace'],'validate')['validation']['valid']
    changed=h.lifecycle(h.refresh_draft_baseline(result['workspace']),'validate')
    assert 'CALENDAR_CLOSED' in codes(changed)
    gaps=[f for f in changed['validation']['findings'] if f['code']=='CALENDAR_CLOSED']
    assert gaps[0]['start']=='2026-10-04T22:00:00+00:00'
    assert gaps[0]['display'] == {'closed_days': ['2026-10-05']}
    assert gaps[0]['message'] == f'“{parent["name"]}” is closed on Mondays.'


@pytest.mark.parametrize('on,begin,end',[('2026-03-08','02:30','04:00'),('2026-11-01','01:30','04:00')])
def test_dst_ambiguous_calendar_never_guesses_an_opening(on,begin,end):
    cal={'starts_on':'2020-01-01','active':True,'definition':{'timezone':'America/New_York',
        'week':[],'overrides':[{'on':on,'label':'Unresolved boundary','windows':[{'start_time':begin,'end_time':end}]}]}}
    with pytest.raises(ValueError):closed_intervals(cal,aware(on+'T05:00:00Z'),aware(on+'T10:00:00Z'))


def test_demand_is_once_per_common_duty_not_per_service_or_person(h):
    resource=pool(h,capacity=2)
    definition={'allow_shared_services':True,'shared_duty_reason':'Synthetic genuinely common duty',
                'resources':[{'resource_pool_id':resource['id'],'units':2}]}
    t=typ(h,resource,**definition);w=h.workspace()
    result=h.command('coordinator','shift.create',{'workspace_id':w['id'],'assignment_type_id':t['id'],
        'location_id':h.seed['locations'][0],'service_ids':h.seed['services'],
        'start':'2026-10-04T08:00:00+02:00','end':'2026-10-04T12:00:00+02:00',
        'participants':[{'person_id':pid,'start':'2026-10-04T08:00:00+02:00','end':'2026-10-04T12:00:00+02:00'} for pid in h.seed['people'][:2]]},revision=w['revision'])
    assert result['validation']['valid']
    pub=h.publish(result['workspace'])
    report=h.get('coordinator','/api/reports/'+pub['publication_id'])
    row=report['resources']['rows'][0]
    assert row['unit_hours']==8 and row['sessions']==1 and row['peak_required_units']==2
    assert 'resources' not in h.get('staff','/api/reports/'+pub['publication_id'])
    personal=h.get('staff','/api/publications/'+pub['publication_id'])['snapshot']
    assert 'resource_pools' not in personal and 'operating_calendars' not in personal


def test_resource_capacity_counts_other_current_publications_not_alternative_drafts(h, monkeypatch):
    from packages.domain import resources
    resource=pool(h);t=typ(h,resource)
    first=h.shift(h.workspace('First'),typ=t['id'])
    unrelated = ('2026-10-04T13:00:00+02:00', '2026-10-04T14:00:00+02:00')
    first = h.shift(first['workspace'], start=unrelated[0], end=unrelated[1])
    second=h.shift(h.workspace('Alternative'),people=[h.seed['people'][1]],typ=t['id'],location=1)
    assert second['validation']['valid']
    h.publish(first['workspace'])
    unrelated_times = {aware(value) for value in unrelated}

    def resource_time(value):
        instant = aware(value)
        assert instant not in unrelated_times, 'A surrounding duty without resource demand needs no resource-time conversion'
        return instant

    monkeypatch.setattr(resources, 'aware', resource_time)
    second=h.lifecycle(second['workspace'],'validate')
    assert 'POOLED_RESOURCE_CAPACITY' in codes(second)
    h.lifecycle(second['workspace'],'submit',status=422)


def test_resource_recheck_after_approval_and_frozen_history(h):
    resource=pool(h,capacity=2);t=typ(h,resource)
    result=h.shift(h.workspace(),typ=t['id'])
    pub=h.publish(result['workspace']);snapshot=h.get('coordinator','/api/publications/'+pub['publication_id'])['snapshot']
    update(h,'resource_pools',resource,name='Renamed but not rewritten',capacity=3)
    unchanged=h.get('coordinator','/api/publications/'+pub['publication_id'])['snapshot']
    assert unchanged==snapshot and unchanged['resource_pools'][resource['id']]['capacity']==2
    amended=h.workspace('Amended',base=pub['publication_id'])
    amended=h.lifecycle(amended,'submit')['workspace'];amended=h.lifecycle(amended,'approve','approver')['workspace']
    fresh=next(r for r in h.get('admin','/api/catalogues')['resource_pools'] if r['id']==resource['id'])
    update(h,'resource_pools',fresh,active=False)
    h.lifecycle(amended,'publish',status=409)
    current=h.get('coordinator','/api/publications/'+pub['publication_id']+'/coverage')
    assert 'RESOURCE_INACTIVE' in {f['code'] for f in current['evaluation']['findings']}


def test_publication_checks_current_pool_calendar_for_the_reserved_interval(h):
    opened = calendar(h)
    closed = calendar(h, week=[], name="Synthetic closed opening")
    resource = pool(h, capacity=2, calendar_id=opened["id"])
    duty = typ(h, resource, resources=[{"resource_pool_id": resource["id"], "units": 1,
                                       "from_minute": 60, "to_minute": 120}])
    draft = h.shift(h.workspace(), typ=duty["id"])["workspace"]
    submitted = h.lifecycle(draft, "submit")["workspace"]
    approved = h.lifecycle(submitted, "approve", "approver")["workspace"]

    update(h, "resource_pools", resource, capacity=3, calendar_id=closed["id"])
    captured = h.snapshot(approved)
    assert captured["resource_pools"][resource["id"]]["capacity"] == 2
    assert captured["resource_pools"][resource["id"]]["calendar_id"] == opened["id"]
    assert evaluate(captured)["valid"]

    refusal = h.lifecycle(approved, "publish", status=422)["error"]
    assert refusal["code"] == "VALIDATION_FAILED"
    assert "stale_approval" not in refusal["details"]
    [finding] = [row for row in refusal["details"]["findings"] if row["code"] == "CALENDAR_CLOSED"]
    assert finding["detail"] == {"resource_pool_id": resource["id"], "calendar_id": closed["id"]}
    assert (finding["start"], finding["end"]) == ("2026-10-04T07:00:00+00:00", "2026-10-04T08:00:00+00:00")
    assert h.detail(approved)["workspace"]["status"] == "approved"


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_publication_checks_the_new_parent_against_current_openings(request, backend):
    h = request.getfixturevalue(backend)
    opening = calendar(h)
    room = attach(h, opening)
    draft = h.shift(h.workspace("Room under a new parent"))["workspace"]

    holiday = h.configure("date_sets", {"name": "Synthetic closed date", "entries": [
        {"name": "Synthetic closure", "first_day": "2026-10-04", "last_day": "2026-10-04"},
    ]})["record"]
    closed = calendar(h, name="Synthetic parent opening", definition={
        **opening["definition"], "date_set_rules": [{"date_set_id": holiday["id"], "windows": []}],
    })
    parent = h.configure("locations", {"name": "Synthetic new parent", "starts_on": "2026-01-01",
        "location_type_id": room["location_type_id"], "capacity": 12, "calendar_id": closed["id"]})["record"]
    update(h, "locations", room, parent_id=parent["id"])

    submitted = h.lifecycle(draft, "submit")["workspace"]
    approved = h.lifecycle(submitted, "approve", "approver")["workspace"]
    reviewed = h.snapshot(approved)
    assert parent["id"] not in reviewed["locations"]
    assert parent["id"] not in reviewed["place_capacity"]["limits"]
    assert evaluate(reviewed)["valid"]
    refusal = h.lifecycle(approved, "publish", status=422)["error"]
    assert refusal["code"] == "VALIDATION_FAILED"
    assert "stale_approval" not in refusal["details"]
    [finding] = [row for row in refusal["details"]["findings"] if row["code"] == "CALENDAR_CLOSED"]
    assert finding["detail"] == {"location_id": parent["id"], "calendar_id": closed["id"]}
    assert not any(row["code"] == "CALENDAR_UNKNOWN" for row in refusal["details"]["findings"])


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("restriction", ["current-closure", "captured-closure", "current-inactive", "current-rule"])
def test_publication_preserves_explicit_restrictions_across_location_parent_changes(h, restriction):
    opening = calendar(h)
    room = attach(h, opening)

    def parent(name):
        return h.configure("locations", {"name": name, "starts_on": "2026-01-01",
            "location_type_id": room["location_type_id"], "capacity": 12, "calendar_id": opening["id"]})["record"]

    old, new = parent("Synthetic captured parent"), parent("Synthetic current parent")
    if restriction == "current-rule":
        from .test_tags import members

        tag = h.configure("tags", {"name": "Parent rule group", "labels": ["locations"]})["record"]
        members(h, tag, add=[("locations", new["id"])])
        h.policy({"kind": "restriction"}, {"conditions": {"conditions": [
            {"field": "location_ids", "op": "any", "values": [tag["id"]]},
        ]}})
    room = update(h, "locations", room, parent_id=old["id"])
    draft = h.shift(h.workspace("Restrictions on both location chains"))["workspace"]
    approved = h.lifecycle(h.lifecycle(draft, "submit")["workspace"], "approve", "approver")["workspace"]
    update(h, "locations", room, parent_id=new["id"])
    start, end = "2026-10-04T09:00:00+02:00", "2026-10-04T10:00:00+02:00"
    if restriction == "current-rule":
        code = "RESTRICTION"
    elif restriction == "current-inactive":
        update(h, "locations", new, active=False)
        code = "LOCATION_INACTIVE"
    else:
        closed = old if restriction == "captured-closure" else new
        h.command("coordinator", "closure.create", {"location_id": closed["id"], "start": start, "end": end,
            "reason": "Synthetic ancestor closure"})
        code = "LOCATION_CLOSED"

    checked = h.snapshot(approved)
    assert checked["locations"][room["id"]]["parent_id"] == old["id"]
    assert checked["_current_locations"][room["id"]]["parent_id"] == new["id"]
    refused = h.lifecycle(approved, "publish", status=422)["error"]
    assert refused["code"] == "VALIDATION_FAILED"
    assert refused["details"]["stale_approval"]["code"] == "STALE_APPROVAL"
    for result in (evaluate(checked), refused["details"]):
        hits = [row for row in result["findings"] if row["code"] == code and row["severity"] == "error"]
        assert hits
        if code == "LOCATION_CLOSED":
            assert [(aware(row["start"]), aware(row["end"])) for row in hits] == [(aware(start), aware(end))]
        assert not any(row["code"] == "CALENDAR_CLOSED" for row in result["findings"])
    assert not h.get("coordinator", "/api/publications")["publications"]
    reopened = h.lifecycle(approved, "reopen")["workspace"]
    assert h.lifecycle(reopened, "submit", status=422)["error"]["code"] == "VALIDATION_FAILED"


def test_publication_checks_a_service_relinked_to_a_new_open_calendar(h):
    old = calendar(h)
    service = next(row for row in h.get("admin", "/api/catalogues")["services"]
                   if row["id"] == h.seed["services"][0])
    service = update(h, "services", service, calendar_id=old["id"])
    draft = h.shift(h.workspace("Service opening changed"))["workspace"]
    opening = h.configure("date_sets", {"name": "Synthetic open date", "entries": [
        {"name": "Synthetic opening", "first_day": "2026-10-04", "last_day": "2026-10-04"},
    ]})["record"]
    new = calendar(h, name="Synthetic service opening", definition={
        **old["definition"], "week": [], "date_set_rules": [{
            "date_set_id": opening["id"], "windows": [{"start_time": "08:00", "end_time": "12:00"}],
        }],
    })
    update(h, "services", service, calendar_id=new["id"])

    reviewed = h.snapshot(draft)
    assert reviewed["services"][service["id"]]["calendar_id"] == old["id"]
    assert new["id"] not in reviewed["operating_calendars"]
    assert evaluate(reviewed)["valid"]
    issued = h.publish(draft)
    assert issued["publication_id"]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("form", ["flat", "condition"])
@pytest.mark.parametrize("direction", ["into", "out_of"])
def test_reparenting_preserves_both_location_rule_bases_through_publication(h, form, direction):
    from .test_tags import members

    opening = calendar(h)
    room = attach(h, opening)
    parents = [h.configure("locations", {"name": name, "starts_on": "2026-01-01",
        "location_type_id": room["location_type_id"], "capacity": 12, "calendar_id": opening["id"]})["record"]
        for name in ("Synthetic restricted parent", "Synthetic open parent")]
    restricted, open_parent = parents
    inward = direction == "into"
    old, new = (open_parent, restricted) if inward else (restricted, open_parent)
    room = update(h, "locations", room, parent_id=old["id"])
    person = h.seed["people"][0]
    tag = h.configure("tags", {"name": "Restriction group", "labels": ["people"]})["record"]
    if inward:
        tag = members(h, tag, add=[("people", person)])["record"]
    where = ({"location_id": restricted["id"]} if form == "flat" else
             {"conditions": {"conditions": [{"field": "location_ids", "op": "any", "values": [restricted["id"]]}]}})
    rule = h.policy({"kind": "restriction"}, {**where, "tags": [tag["name"]]})
    draft = h.shift(h.workspace("Location rule approval"))["workspace"]
    assert evaluate(h.snapshot(draft))["valid"]
    submitted = h.lifecycle(draft, "submit")["workspace"]
    approved = h.lifecycle(submitted, "approve", "approver")["workspace"]
    awaiting = h.lifecycle(h.shift(h.workspace("Location before review"))["workspace"], "submit")["workspace"]

    update(h, "locations", room, parent_id=new["id"])
    if not inward:
        # Keep the captured location obligation, but make it reach this person only after approval.
        tag = members(h, tag, add=[("people", person)])["record"]
    checked = h.snapshot(approved)
    assert checked["_captured_locations"][room["id"]]["parent_id"] == old["id"]
    assert checked["_current_locations"][room["id"]]["parent_id"] == new["id"]

    def restricted_person(findings):
        return any(row["code"] == "RESTRICTION" and row["person_id"] == person
                   and row["severity"] == "error" for row in findings)

    assert restricted_person(evaluate(checked)["findings"]), rule["id"]
    decision = h.lifecycle(awaiting, "approve", "approver", status=409)
    assert decision["error"]["code"] == "STALE_INPUTS"
    assert h.detail(awaiting)["workspace"]["status"] == "submitted"
    refused = h.lifecycle(approved, "publish", status=422)["error"]
    assert refused["code"] == "VALIDATION_FAILED" and restricted_person(refused["details"]["findings"])
    assert not h.get("coordinator", "/api/publications")["publications"]
    reopened = h.lifecycle(approved, "reopen")["workspace"]
    refused = h.lifecycle(reopened, "submit", status=422)["error"]
    assert refused["code"] == "VALIDATION_FAILED" and restricted_person(refused["details"]["findings"])

    members(h, tag, remove=[("people", person)])
    result = h.publish(reopened)
    assert result["publication_id"]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("form", ["flat", "condition"])
def test_proposed_location_restriction_checked_and_activated_on_the_same_ancestry(h, form):
    from apps.worker.main import process_one
    from packages.domain.validation import finding_observations
    from .test_contextual_feasibility import use_checked_activation

    use_checked_activation(h)
    catalogue = h.get("admin", "/api/catalogues")
    locations = {row["id"]: row for row in catalogue["locations"]}
    inward, outward = (locations[ident] for ident in h.seed["locations"][:2])
    parent_type = inward["location_type_id"]
    restricted, clear = [h.configure("locations", {"name": name, "starts_on": "2026-01-01",
        "location_type_id": parent_type, "capacity": 12})["record"]
        for name in ("Synthetic restricted ancestor", "Synthetic open ancestor")]
    inward = update(h, "locations", inward, parent_id=clear["id"])
    outward = update(h, "locations", outward, parent_id=restricted["id"])
    first = h.shift(h.workspace("Check both location moves"))
    second = h.shift(first["workspace"], start="2026-10-05T08:00:00+02:00",
                     end="2026-10-05T12:00:00+02:00", location=1)
    draft = second["workspace"]
    person, alternate = h.seed["people"][:2]
    where = ({"location_id": restricted["id"]} if form == "flat" else
             {"conditions": {"conditions": [{"field": "location_ids", "op": "any", "values": [restricted["id"]]}]}})
    proposal = h.command("coordinator", "policy.create", {
        "name": "Synthetic location restriction proposal", "owner": "Rule reviewer", "source": "Synthetic feasibility fixture",
        "starts_on": "2026-01-01", "definition": {"rule": {"kind": "restriction"},
            "scope": {**where, "person_id": person}},
    })["record"]
    path = f"/api/policies/{proposal['id']}/review"

    def check():
        job = h.command("approver", "job.create", {"workspace_id": draft["id"], "kind": "feasibility",
            "rule_changes": [{"policy_id": proposal["id"], "expected_revision": proposal["revision"]}]},
            revision=draft["revision"])["job"]
        assert process_one(h.app.state.engine)
        completed = h.get("approver", f"/api/jobs/{job['id']}?full=true")["job"]
        assert completed["status"] == "succeeded" and not completed["check_stale"], completed
        return completed

    def restricted_sessions(validation):
        return {row["shift_id"] for row in finding_observations(validation)
                if row["code"] == "RESTRICTION" and row["rule_id"] == proposal["id"]
                and row["person_id"] == person and row["severity"] == "error"}

    def excluded_sessions(check_result):
        path = f"/api/jobs/{check_result['id']}/evidence"
        excluded = set()
        for ident in (first["shift_id"], second["shift_id"]):
            baseline = h.get("approver", f"{path}?phase=baseline&shift_id={ident}")["candidates"]
            proposed = h.get("approver", f"{path}?phase=proposed&shift_id={ident}")["candidates"]
            [before] = [row for row in baseline if row["person_id"] == person and row["shift_id"] == ident]
            [after] = [row for row in proposed if row["person_id"] == person and row["shift_id"] == ident]
            assert before["eligible_and_available"]
            if not after["eligible_and_available"]:
                excluded.add(ident)
        return excluded

    def activate(job, status=200):
        return h.command("approver", "policy.activate", {"reason": "Reviewed both location changes",
            "check_job_ids": [job["id"]], "acknowledge_unresolved": True},
            proposal["id"], proposal["revision"], status=status)

    before = check()
    assert before["result"]["comparison_complete"]
    assert restricted_sessions(before["result"]["checks"]["proposed"]) == {second["shift_id"]}
    assert excluded_sessions(before) == {second["shift_id"]}
    with transaction(h.app.state.engine, write=True) as db:
        sibling = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic sibling selectors")
        db.add(sibling)
        db.flush()
        db.add(m.Tag(department_id=sibling.id, name="Synthetic sibling tag", labels=["locations"]))
    assert not h.get("approver", f"/api/jobs/{before['id']}?full=true")["job"]["check_stale"]
    assert h.get("approver", f"/api/jobs/{before['id']}/evidence?phase=proposed")["candidates"]
    update(h, "locations", inward, parent_id=restricted["id"])
    update(h, "locations", outward, parent_id=clear["id"])
    stale = h.get("approver", f"/api/jobs/{before['id']}?full=true")["job"]
    assert stale["check_stale"]
    assert restricted_sessions(stale["result"]["checks"]["proposed"]) == {second["shift_id"]}
    assert activate(before, status=409)["error"]["code"] == "RULE_CHECK_REQUIRED"
    assert any(row["workspace_id"] == draft["id"] for row in h.get("approver", path)["effect"])

    fresh = check()
    result = fresh["result"]
    assert result["comparison_complete"] and result["full_feasibility_established"], result
    assert not restricted_sessions(result["checks"]["baseline"])
    assert restricted_sessions(result["checks"]["proposed"]) == {first["shift_id"]}
    assert restricted_sessions({"findings": result["new_or_worse_findings"]}) == {first["shift_id"]}
    assert excluded_sessions(fresh) == {first["shift_id"]}
    decision = activate(fresh)
    assert decision["record"]["status"] == "active"
    [evidence] = decision["context_check_evidence"]
    assert evidence["workspace_id"] == draft["id"] and evidence["check_job_id"] == fresh["id"]
    assert evidence["comparison_complete"] and not evidence["no_new_problems"]
    assert restricted_sessions(evaluate(h.snapshot(draft))) == {first["shift_id"]}
    refusal = h.lifecycle(draft, "submit", status=422)["error"]
    assert refusal["code"] == "VALIDATION_FAILED" and restricted_sessions(refusal["details"]) == {first["shift_id"]}

    shift = next(row for row in h.detail(draft)["shifts"] if row["id"] == first["shift_id"])
    payload = {field: shift[field] for field in s.ShiftInput.model_fields if field in shift}
    payload.update(workspace_id=draft["id"], shift_id=shift["id"],
                   participants=[{"person_id": alternate, "start": shift["start"], "end": shift["end"]}])
    corrected = h.command("coordinator", "shift.update", payload, revision=draft["revision"])["workspace"]
    assert h.lifecycle(corrected, "submit", status=409)["error"]["code"] == "CHECK_NOT_CURRENT"
    assert process_one(h.app.state.engine)
    assert h.publish(corrected)["publication_id"]


@pytest.mark.parametrize("custom", [False, True], ids=["captured-duties", "omitted-duties"])
def test_unused_skill_added_after_approval_keeps_publication_current(h, custom):
    draft = h.command("coordinator", "workspace.create", {
        "name": "Approval with unused skill", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        **({"baseline": {"mode": "custom", "sources": ["display"]}} if custom else {}),
    })["workspace"]
    draft = h.shift(draft)["workspace"]
    submitted = h.lifecycle(draft, "submit")["workspace"]
    approved = h.lifecycle(submitted, "approve", "approver")["workspace"]
    unused = h.configure("capabilities", {"name": "Synthetic unused skill", "starts_on": "2026-01-01"})["record"]
    data = h.snapshot(approved)
    assert (unused["id"] in data["capabilities"]) is custom
    assert unused["id"] in data["_duty_capabilities"]
    sources = data["input_manifest"]["sources"]
    assert all(f"{kind}:{unused['id']}" not in sources for kind in ("capabilities", "_duty_capabilities"))
    issued = h.lifecycle(approved, "publish")
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, approved["id"])
        publication = db.get(m.Publication, issued["publication_id"])
        assert publication.fingerprint == workspace.submitted_fingerprint
        assert publication.validation["fingerprint"] == publication.fingerprint


def test_unused_held_skill_expiry_keeps_publication_current(h):
    person = h.seed["people"][0]
    skill = h.configure("capabilities", {"name": "Synthetic unused held skill", "starts_on": "2026-01-01"})["record"]
    grant = h.command("credentialer", "grant.create", {"person_id": person, "capability_id": skill["id"],
        "starts_on": "2026-01-01", "evidence": "Synthetic unused qualification"})["record"]
    draft = h.shift(h.workspace("Approval with an unused held skill"), people=[person])["workspace"]
    approved = h.lifecycle(h.lifecycle(draft, "submit")["workspace"], "approve", "approver")["workspace"]
    before = h.snapshot(approved)

    update(h, "capabilities", skill, ends_on="2026-10-04")
    after = h.snapshot(approved)
    assert after["_duty_capabilities"][skill["id"]]["ends_on"] == "2026-10-04"
    assert any(row["id"] == grant["id"] for row in after["grants"])
    assert all(f"{kind}:{skill['id']}" not in after["input_manifest"]["sources"]
               for kind in ("capabilities", "_duty_capabilities"))
    assert after["fingerprint"] == before["fingerprint"]
    assert h.lifecycle(approved, "publish")["publication_id"]


def test_changed_required_skill_with_valid_cover_needs_and_accepts_fresh_approval(h):
    person = h.seed["people"][1]
    skill = h.configure("capabilities", {"name": "Synthetic used skill", "starts_on": "2026-01-01"})["record"]
    h.command("credentialer", "grant.create", {"person_id": person, "capability_id": skill["id"],
        "starts_on": "2026-01-01", "evidence": "Synthetic required qualification"})
    duty = h.configure("assignment_types", {"name": "Synthetic skill duty", "starts_on": "2026-01-01",
        "definition": {"requirements": [{"minimum": 1, "capabilities": [
            {"capability_id": skill["id"], "minimum": 1},
        ]}]}})["record"]
    draft = h.shift(h.workspace("Fresh review of qualified cover"), typ=duty["id"], people=[person])["workspace"]
    approved = h.lifecycle(h.lifecycle(draft, "submit")["workspace"], "approve", "approver")["workspace"]
    before = h.snapshot(approved)["fingerprint"]

    update(h, "capabilities", skill, starts_on="2026-02-01")
    after = h.snapshot(approved)
    assert evaluate(after)["valid"]
    assert after["fingerprint"] != before
    refused = h.lifecycle(approved, "publish", status=409)["error"]
    assert refused["code"] == "STALE_INPUTS"
    assert "obtain renewed approval before publishing" in refused["message"]
    reopened = h.lifecycle(approved, "reopen")["workspace"]
    fresh = h.lifecycle(h.lifecycle(reopened, "submit")["workspace"], "approve", "approver")["workspace"]
    published = h.lifecycle(fresh, "publish")
    with transaction(h.app.state.engine) as db:
        saved = db.get(m.Publication, published["publication_id"])
        assert saved.fingerprint == db.get(m.Workspace, fresh["id"]).submitted_fingerprint
        assert saved.fingerprint != before


def test_unrelated_calendar_before_resubmission_does_not_stale_publication(h):
    opening = calendar(h)
    attach(h, opening)
    draft = h.shift(h.workspace())["workspace"]
    submitted = h.lifecycle(draft, "submit")["workspace"]
    approved = h.lifecycle(submitted, "approve", "approver")["workspace"]
    reopened = h.lifecycle(approved, "reopen")["workspace"]
    unused = calendar(h, week=[], name="Synthetic unused opening")

    submitted = h.lifecycle(reopened, "submit")["workspace"]
    approved = h.lifecycle(submitted, "approve", "approver")["workspace"]
    issued = h.lifecycle(approved, "publish")
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, approved["id"])
        publication = db.get(m.Publication, issued["publication_id"])
        assert publication.fingerprint == workspace.submitted_fingerprint
        assert publication.validation["fingerprint"] == publication.fingerprint
        assert opening["id"] in publication.snapshot["operating_calendars"]
        assert unused["id"] not in publication.snapshot["operating_calendars"]


def test_segmented_units_overlap_and_exact_end_boundaries(h):
    resource=pool(h,capacity=2)
    t=typ(h,resource,resources=[{'resource_pool_id':resource['id'],'units':2,'from_minute':0,'to_minute':120},
                               {'resource_pool_id':resource['id'],'units':1,'from_minute':120}])
    result=h.shift(h.workspace(),typ=t['id'])
    result=h.shift(result['workspace'],start='2026-10-04T10:00:00+02:00',end='2026-10-04T12:00:00+02:00',
        people=[h.seed['people'][1]],typ=typ(h,resource)['id'],location=1)
    assert result['validation']['valid']
    update(h,'resource_pools',resource,capacity=1)
    result=h.lifecycle(result['workspace'],'validate')
    gaps=[f for f in result['validation']['findings'] if f['code']=='POOLED_RESOURCE_CAPACITY']
    assert {f['start'] for f in gaps}=={'2026-10-04T06:00:00+00:00','2026-10-04T08:00:00+00:00'}


def test_resource_location_and_calendar_and_missing_definition(h):
    cal=calendar(h,week=[]);resource=pool(h,location_id=h.seed['locations'][1],calendar_id=cal['id'])
    result=h.shift(h.workspace(),typ=typ(h,resource)['id'])
    assert {'RESOURCE_LOCATION','CALENDAR_CLOSED'}<=codes(result)
    data=h.snapshot(result['workspace']);data['resource_pools']={}
    assert 'RESOURCE_UNKNOWN' in {f['code'] for f in evaluate(data)['findings']}
    data=h.snapshot(result['workspace']);data['operating_calendars']={}
    assert 'CALENDAR_UNKNOWN' in {f['code'] for f in evaluate(data)['findings']}


def test_resource_intervals_must_not_extend_outside_shift(h):
    resource=pool(h);t=typ(h,resource,resources=[{'resource_pool_id':resource['id'],'units':1,'from_minute':300,'to_minute':360}])
    assert 'RESOURCE_INTERVAL_OUTSIDE_SHIFT' in codes(h.shift(h.workspace(),typ=t['id']))


@pytest.mark.parametrize('bad',[
    [{'units':1,'from_minute':120,'to_minute':60}],
    [{'units':1,'from_minute':720}],
    [{'units':1,'to_minute':721}],
    [{'units':True}],
    [{'units':1},{'units':1,'from_minute':120}]])
def test_invalid_resource_requirements_rejected(bad):
    pid=str(uuid.uuid4())
    with pytest.raises(ValidationError):s.TypeDefinition(resources=[{'resource_pool_id':pid,**d} for d in bad])


@pytest.mark.parametrize('role',['staff','coordinator','approver','credentialer','auditor','operator'])
def test_resource_configuration_requires_admin(h,role):
    h.configure('resource_pools',{'name':'Not authorised','starts_on':'2020-01-01','capacity':1},role=role,status=403)


def test_resource_cross_department_references_are_not_authority(h):
    with transaction(h.app.state.engine,write=True) as db:
        department=m.Department(organisation_id=h.seed['organisation_id'],name='Separate scope');db.add(department);db.flush()
        foreign=m.ResourcePool(department_id=department.id,name='Hidden',starts_on=date(2020,1,1),capacity=1)
        db.add(foreign);db.flush();pid=foreign.id
    h.configure('assignment_types',{'name':'Wrong scope','starts_on':'2020-01-01',
        'definition':{'resources':[{'resource_pool_id':pid,'units':1}]}},status=404)
    assert pid not in str(h.get('admin','/api/catalogues'))


def test_additive_location_fk_and_resource_database_checks_are_real(h):
    with pytest.raises(IntegrityError):
        with transaction(h.app.state.engine,write=True) as db:
            db.execute(text('UPDATE locations SET calendar_id=:id WHERE id=:location'),{'id':str(uuid.uuid4()),'location':h.seed['locations'][0]})
    resource=pool(h)
    with pytest.raises(IntegrityError):
        with transaction(h.app.state.engine,write=True) as db:
            db.execute(text('UPDATE resource_pools SET capacity=0 WHERE id=:id'),{'id':resource['id']})


def test_cancelled_session_releases_pool_demand_but_keeps_evidence(h):
    resource=pool(h);t=typ(h,resource)
    result=h.shift(h.workspace(),typ=t['id'])
    result=h.shift(result['workspace'],people=[h.seed['people'][1]],typ=t['id'],location=1)
    assert 'POOLED_RESOURCE_CAPACITY' in codes(result)
    row=h.detail(result['workspace'])['shifts'][0]
    result=h.command('coordinator','shift.action',{'workspace_id':result['workspace']['id'],'shift_ids':[row['id']],
        'action':'cancel','reason':'Release capacity explicitly'},revision=result['workspace']['revision'])
    assert result['validation']['valid'] and len(h.detail(result['workspace'])['shifts'])==2
