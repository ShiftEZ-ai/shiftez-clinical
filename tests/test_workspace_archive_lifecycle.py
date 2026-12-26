"""reviewed rota archive, restore and permanent draft-delete contract."""
from datetime import date
from uuid import uuid4
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.planning import allowed_actions
from tests.test_staff_wishes import wish


REASON = "Retain this rota in audited history"


def _make_status(h, status):
    workspace = h.workspace("Lifecycle fixture")
    workspace = h.shift(workspace)["workspace"]
    if status == "draft":
        return workspace
    workspace = h.lifecycle(workspace, "submit")["workspace"]
    if status == "submitted":
        return workspace
    workspace = h.lifecycle(workspace, "approve", role="approver")["workspace"]
    if status == "approved":
        return workspace
    return h.lifecycle(workspace, "publish")["workspace"]


@pytest.mark.parametrize("status", ["draft", "submitted", "approved", "published"])
def test_archive_and_restore_each_lifecycle_status(h, status):
    workspace = _make_status(h, status)
    archived = h.command("coordinator", "workspace.archive", {"reason": REASON},
                         workspace["id"], workspace["revision"])["workspace"]
    assert archived["archived_at"] and archived["archive_state"]["status"] == status
    assert archived["archived_by_name"] == h.get("coordinator", "/api/me")["display_name"]
    assert "workspace.restore" in archived["allowed_actions"]
    archived_rows = h.get("coordinator", "/api/workspaces?archived_only=true&limit=100")["workspaces"]
    assert workspace["id"] in {row["id"] for row in archived_rows}
    restored = h.command("coordinator", "workspace.restore", {"reason": "Restore audited rota"},
                         workspace["id"], archived["revision"])["workspace"]
    assert restored["status"] == status and restored["archived_at"] is None


@pytest.mark.parametrize("role", ["staff", "approver", "auditor"])
def test_archive_permissions_are_coordinator_or_admin(h, role):
    workspace = _make_status(h, "draft")
    denied = h.command(role, "workspace.archive", {"reason": REASON}, workspace["id"], workspace["revision"], status=403)
    assert denied["error"]["code"] == "FORBIDDEN"


def test_archive_refuses_queued_or_running_jobs(h):
    workspace = _make_status(h, "draft")
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Job(department_id=h.seed["department_id"], workspace_id=workspace["id"],
                     requested_by=h.seed["identities"]["coordinator"], kind="validation", status="queued",
                     input_fingerprint="a" * 64, input_snapshot={}))
    refused = h.command("coordinator", "workspace.archive", {"reason": REASON},
                        workspace["id"], workspace["revision"], status=409)
    assert refused["error"]["code"] == "ROTA_JOB_RUNNING"
    assert refused["error"]["message"] == "A check or auto-schedule is running on this rota. Try again when it finishes."


def test_delete_draft_archives_baseline_backed_draft_and_keeps_audit(h):
    workspace = _make_status(h, "draft")
    detail = h.detail(workspace)["workspace"]
    assert detail["allowed_actions"] == ["workspace.archive", "workspace.delete_draft"]
    assert detail.get("baseline")
    listed = next(row for row in h.get("coordinator", "/api/workspaces")["workspaces"] if row["id"] == workspace["id"])
    assert listed["allowed_actions"] == ["workspace.archive", "workspace.delete_draft"]
    assert listed["has_baseline"] is True
    with transaction(h.app.state.engine) as db:
        baseline_id = db.scalar(select(m.WorkspaceBaseline.id).where(
            m.WorkspaceBaseline.workspace_id == workspace["id"]))
    result = h.command("coordinator", "workspace.delete_draft", {"reason": "Remove untouched draft"},
                       workspace["id"], workspace["revision"])
    assert result["workspace"]["archived_at"] is not None
    assert result["workspace"]["has_baseline"] is True
    assert result["workspace"]["allowed_actions"] == ["workspace.restore"]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, workspace["id"]).archived_at is not None
        assert db.get(m.WorkspaceBaseline, baseline_id) is not None
        audit = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == workspace["id"])))
        assert any(row.action == "workspace.delete_draft" and row.reason == "Remove untouched draft" for row in audit)


def test_delete_refuses_draft_that_was_submitted(h):
    workspace = _make_status(h, "submitted")
    archived = h.command("coordinator", "workspace.archive", {"reason": REASON},
                         workspace["id"], workspace["revision"])["workspace"]
    restored = h.command("coordinator", "workspace.restore", {"reason": "Restore for cleanup"},
                         workspace["id"], archived["revision"])["workspace"]
    draft = h.lifecycle(restored, "reopen")["workspace"]
    refused = h.command("coordinator", "workspace.delete_draft", {"reason": "Try permanent delete"},
                        draft["id"], draft["revision"], status=409)
    assert refused["error"]["code"] == "DRAFT_DELETE_FORBIDDEN"


def test_archive_replay_is_idempotent(h):
    workspace = _make_status(h, "draft")
    key = str(uuid4())
    first = h.command("coordinator", "workspace.archive", {"reason": REASON}, workspace["id"], workspace["revision"], key=key)
    replay = h.command("coordinator", "workspace.archive", {"reason": REASON}, workspace["id"], workspace["revision"], key=key)
    assert replay["receipt_id"] == first["receipt_id"] and replay["workspace"]["archived_at"] == first["workspace"]["archived_at"]


def test_private_draft_owned_by_someone_else_has_no_lifecycle_actions(h):
    from tests.test_planning_groups_drafts import private
    workspace = private(h)
    actor = SimpleNamespace(identity_id=str(uuid4()), roles=frozenset({'coordinator'}),
                            permits=lambda *roles: bool(set(roles) & {'coordinator'}))
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        assert allowed_actions(db, actor, row) == []


def test_compact_workspace_read_carries_archive_lifecycle_fields(h):
    workspace = _make_status(h, "draft")
    archived = h.command("coordinator", "workspace.archive", {"reason": REASON},
                         workspace["id"], workspace["revision"])["workspace"]
    path = f"/api/workspaces/{workspace['id']}"
    compact = h.get("coordinator", f"{path}?view=compact")["workspace"]
    assert compact["archived_at"] == archived["archived_at"]
    assert compact["archive_state"]["status"] == "draft"
    assert compact["archived_by_name"] == h.get("coordinator", "/api/me")["display_name"]
    listed = next(row for row in h.get("coordinator", "/api/workspaces?archived_only=true")["workspaces"]
                  if row["id"] == workspace["id"])
    for payload in (archived, compact, h.get("coordinator", path)["workspace"], listed):
        assert payload["allowed_actions"] == ["workspace.restore"]
    refused = h.command("coordinator", "workspace.delete_draft", {"reason": "Try deleting archived baseline draft"},
                        workspace["id"], archived["revision"], status=409)
    assert refused["error"]["code"] == "WORKFLOW_STATE"


def test_archived_legacy_draft_without_baseline_still_allows_permanent_delete(h):
    from tests.test_lifecycle_read_stamp import legacy_draft

    workspace = legacy_draft(h)
    active_listed = next(row for row in h.get("coordinator", "/api/workspaces")["workspaces"]
                         if row["id"] == workspace["id"])
    assert active_listed["allowed_actions"] == ["workspace.archive", "workspace.delete_draft"]
    assert active_listed["has_baseline"] is False
    archived = h.command("coordinator", "workspace.archive", {"reason": REASON},
                         workspace["id"], workspace["revision"])["workspace"]
    assert archived["has_baseline"] is False
    path = f"/api/workspaces/{workspace['id']}"
    compact = h.get("coordinator", f"{path}?view=compact")["workspace"]
    listed = next(row for row in h.get("coordinator", "/api/workspaces?archived_only=true")["workspaces"]
                  if row["id"] == workspace["id"])
    assert listed["has_baseline"] is False
    for payload in (archived, compact, h.get("coordinator", path)["workspace"], listed):
        assert payload["allowed_actions"] == ["workspace.restore", "workspace.delete_draft"]
    deleted = h.command("coordinator", "workspace.delete_draft", {"reason": "Remove unused legacy draft"},
                        workspace["id"], archived["revision"])
    assert deleted["deleted"] is True
    h.get("coordinator", path, status=404)


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_archived_draft_can_clear_earlier_link_and_keep_history(request, database):
    h = request.getfixturevalue(database)
    # Legacy drafts without baselines can be permanently deleted.
    with transaction(h.app.state.engine, write=True) as db:
        coordinator = h.seed['identities']['coordinator']
        source = m.Workspace(department_id=h.seed['department_id'], created_by=coordinator, last_edited_by=coordinator,
                             name='Earlier draft', starts_on=date(2026, 10, 1), ends_on=date(2026, 10, 4))
        db.add(source)
        db.flush()
        earlier = {'id': source.id, 'revision': source.revision}
    dependent = h.command('coordinator', 'workspace.create', {
        'name': 'Later draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'context_draft_id': earlier['id'],
    })['workspace']
    dependent = h.shift(dependent)['workspace']
    archived = h.lifecycle(dependent, 'archive')['workspace']
    assert h.lifecycle(earlier, 'delete_draft', status=409)['error']['code'] == 'WORKSPACE_REFERENCED'
    rows = h.get('coordinator', '/api/workspaces?archived_only=true')['workspaces']
    assert 'workspace.context' in next(row for row in rows if row['id'] == archived['id'])['allowed_actions']
    history_query = select(m.ChangeSet.id).where(m.ChangeSet.workspace_id == archived['id'])
    with transaction(h.app.state.engine) as db:
        history = set(db.scalars(history_query))
    assert history

    payload = {'context_draft_id': None, 'reason': 'Release the earlier draft while retaining this rota'}
    args = (archived['id'], archived['revision'])
    h.command('staff', 'workspace.context', payload, *args, status=403)
    h.command('coordinator', 'workspace.context', {**payload, 'context_draft_id': earlier['id']}, *args, status=409)
    cleared = h.command('coordinator', 'workspace.context', payload, *args)['workspace']

    assert cleared['context_draft_id'] is None
    assert cleared['archived_at'] == archived['archived_at']
    assert cleared['archive_state'] == archived['archive_state']
    assert 'workspace.context' not in cleared['allowed_actions']
    assert h.lifecycle(earlier, 'delete_draft')['deleted']
    h.get('coordinator', f"/api/workspaces/{earlier['id']}", status=404)
    with transaction(h.app.state.engine) as db:
        actions = set(db.execute(select(m.AuditEvent.action, m.AuditEvent.reason).where(m.AuditEvent.target_id == archived['id'])))
        assert ('workspace.archive', archived['archive_reason']) in actions
        assert ('workspace.context', payload['reason']) in actions
        assert set(db.scalars(history_query)) == history
        assert db.scalar(select(m.WorkspaceBaseline.id).where(m.WorkspaceBaseline.workspace_id == archived['id']))

    restored = h.lifecycle(cleared, 'restore')['workspace']
    assert len(h.detail(restored)['shifts']) == 1
    undone = h.lifecycle(restored, 'undo')['workspace']
    assert h.detail(undone)['shifts'] == []
    assert undone['context_draft_id'] is None


def test_archived_published_rota_is_hidden_from_staff_until_restore(h):
    workspace = _make_status(h, "published")
    publication_id = next(row["id"] for row in h.get("coordinator", "/api/publications")["publications"]
                           if row["workspace_id"] == workspace["id"])
    h.command("coordinator", "workspace.archive", {"reason": REASON}, workspace["id"], workspace["revision"])
    assert publication_id not in {row["id"] for row in h.get("staff", "/api/publications")["publications"]}
    h.command("coordinator", "workspace.restore", {"reason": "Restore staff visibility"}, workspace["id"], workspace["revision"] + 1)
    assert publication_id in {row["id"] for row in h.get("staff", "/api/publications")["publications"]}


def test_publication_reads_include_archive_state_from_owning_rota(h):
    workspace = _make_status(h, "published")
    publication_id = next(row["id"] for row in h.get("coordinator", "/api/publications")["publications"]
                           if row["workspace_id"] == workspace["id"])
    assert next(row for row in h.get("coordinator", "/api/publications")["publications"]
                if row["id"] == publication_id)["archived"] is False
    archived = h.command("coordinator", "workspace.archive", {"reason": REASON}, workspace["id"], workspace["revision"])
    assert next(row for row in h.get("coordinator", "/api/publications")["publications"]
                if row["id"] == publication_id)["archived"] is True
    detail = h.get("coordinator", f"/api/publications/{publication_id}")
    assert detail["publication"]["archived"] is True
    assert archived["workspace"]["archived_at"]


def test_archived_publication_golden_history(golden_case):
    # The archive lifecycle suite is selected on pull requests that defer the full golden pack.
    receipt = golden_case('A-ARCHIVED-HISTORY-01')
    assert receipt['bindings'] == {'rest': 1, 'share': 1}


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_archive_and_restore_recompute_future_fairness_and_wish_inputs(request, database):
    h = request.getfixturevalue(database)
    person = h.seed['people'][0]
    goal = h.policy({'kind': 'balance_goal', 'metric': 'duties', 'period': 'month'},
                    scope={'person_id': person}, severity='advisory')
    wish(h, '2026-10-04', points=4)
    past = h.publish(h.shift(h.workspace())['workspace'])
    workspace, publication_id = past['workspace'], past['publication_id']
    path = '/api/publications/' + publication_id
    issued = h.get('coordinator', path)
    person_path = f'/api/people/{person}'
    active_reads = [('fairness', 'workspace'), ('score', 'published'), ('workload', 'workspace')]
    assert all(h.get('staff', f'{person_path}/{view}')[key] is not None for view, key in active_reads)
    audit_path = f"/api/audit?target_id={workspace['id']}&people=false"
    publication_events = {event['id']: event for event in h.get('auditor', audit_path)['events']
                          if event['action'] == 'workspace.publish'}
    assert publication_events

    draft = h.workspace('Following rota', '2026-10-11', '2026-10-18')
    wish(h, '2026-10-12', points=2)

    def inputs():
        data = h.snapshot(draft)
        people = data['fairness_history'][goal['id']]['people']
        return people.get(person, {'value': 0, 'available': 0}), data['wishes'][0]['multiplier']

    history, boost = inputs()
    assert history['value'] == 1 and history['available'] > 0
    assert boost == 1.4
    archived = h.command('coordinator', 'workspace.archive', {'reason': REASON},
                         workspace['id'], workspace['revision'])['workspace']
    assert inputs() == ({'value': 0, 'available': 0}, 1.0)
    assert all(h.get('staff', f'{person_path}/{view}')[key] is None for view, key in active_reads)
    readback = h.get('coordinator', path)
    assert readback['publication'] == issued['publication']
    assert readback['snapshot'] == issued['snapshot']
    assert readback['original_validation'] == issued['original_validation']
    events = {event['id']: event for event in h.get('auditor', audit_path)['events']}
    assert {event_id: events[event_id] for event_id in publication_events} == publication_events

    h.lifecycle(archived, 'restore')
    assert inputs() == (history, boost)
    assert all(h.get('staff', f'{person_path}/{view}')[key] is not None for view, key in active_reads)


def test_archived_publication_leaves_legacy_fairness_ledger_history(h):
    from apps.api.services.fairness import history
    from packages.domain.fairness import balance_goals
    person = h.seed['people'][0]
    goal = h.policy({'kind': 'balance_goal', 'metric': 'duties', 'period': 'month'},
                    scope={'person_id': person}, severity='advisory')
    past = h.publish(h.shift(h.workspace())['workspace'])
    draft = h.workspace('Following rota', '2026-10-11', '2026-10-18')

    def legacy():
        data = {**h.snapshot(draft), 'fairness_semantics': 1}
        # People without the 'active' fact read no published snapshots, so their windows come from the ledger.
        data['people'] = {pid: {k: v for k, v in row.items() if k != 'active'} for pid, row in data['people'].items()}
        with transaction(h.app.state.engine) as db:
            result = history(db, data, balance_goals(data))
        # Legacy history keys each goal by its ledger identity, which starts with the goal id.
        people = next((row['people'] for key, row in result.items() if key.split(':')[0] == goal['id']), {})
        return people.get(person, {'value': 0, 'available': 0})

    issued = legacy()
    assert issued['value'] == 1 and issued['available'] > 0
    archived = h.command('coordinator', 'workspace.archive', {'reason': REASON},
                         past['workspace']['id'], past['workspace']['revision'])['workspace']
    assert legacy() == {'value': 0, 'available': 0}
    h.lifecycle(archived, 'restore')
    assert legacy() == issued
