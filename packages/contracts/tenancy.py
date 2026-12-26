"""Tenancy: who owns which data, and how one deployment keeps organisations apart.

Hierarchy
- The organisation is the tenant. Every piece of customer data belongs to exactly one organisation.
- A department is a scope inside an organisation: people, rules, rotas and roles are granted per department.
- A workspace is a rota scenario inside a department (a draft, a fork or the published baseline). It is not a
  tenant and never widens one.

One tenant context per entry point
Every entry point resolves one validated context (organisation, department, principal) before it touches customer
data, and the whole unit of work runs under it:
- Requests: the signed-in session names its department; the department names its organisation.
- Streams: the context is fixed when the stream opens, and each event is checked against it before it is sent.
- Calendar feed tokens: the token resolves to one feed row, which names its department.
- Agent tokens: the token resolves to one grant, which names its organisation and department from stored data.
- Sign-in callbacks: the flow row written when sign-in starts names the organisation; the callback never takes it
  from the provider's response.
- Background jobs and outbox messages: the claimed row names its department; the worker sets the context per
  claimed row, never per process.
- Operator tools and scripts: they name the organisation explicitly and refuse to run without one.
The context is set per transaction, as the PostgreSQL setting that row-level security reads and the value the ORM
filter reads. A missing or mismatched context fails closed.

Principals and roles
- A principal is a sign-in identity (issuer and subject, or a local account). Identities are platform data.
- A principal reaches an organisation only through a membership in it, and a department only through role
  bindings there; role names come from ROLE_NAMES. A session binds one principal to one department at a time.
- Session activity belongs to its session and inherits that session's department and organisation. An activity
  record alone has no authority to grant access.
- Platform operators act outside every organisation; their access to one is explicit, time-bound and audited.

Data split
- Platform data: identities and accounts, sign-in configuration and flows, rate limits, branding, and worker and
  system state. It never holds customer content. Agent client metadata and pending consents are platform data.
- Organisation data: everything else. A row is owned directly (it carries organisation_id) or through a named
  parent (a shift through its workspace, an assignment through its shift). Stored JSON, job and outbox payloads,
  files and cache entries belong to the row or scope they were made for, and their keys carry that scope.
  Agent grants belong to their organisation. Agent tokens and call records carry that same organisation through
  a composite foreign key to the grant.
- Linked scheduling sequence inputs, step bindings and apply receipts belong to the sequence job's department.
  Each referenced draft and generation job is checked in that department.
- Published cover checks and their alert payloads belong to the duty's department, including the outbox key.
- Draft configuration store entries (use-default, keep and own-edit entries on a workspace) belong to that
  workspace and inherit its department and organisation. Their values come only from that department's rows
  and the organisation rows its capture holds.
- Every new table, stored format, cache namespace and job payload declares its owner in this module.

Placement target
- Default: one pooled PostgreSQL database. Every organisation-owned table carries organisation_id NOT NULL. Foreign
  keys between organisation-owned tables are composite (organisation_id, parent id), so no row can point into
  another organisation. Keys that customers choose (codes, slugs, names) are unique per organisation.
- Backstop: row-level security is enabled and forced on every organisation-owned table, with a policy comparing
  organisation_id to the transaction's setting. The application connects as a role that owns no table and has no
  BYPASSRLS; migrations run as a separate owner role.
- A customer who needs stronger isolation gets a dedicated deployment of the same build with its own database and
  one organisation; the code path is the same.

Locks, counters and caches
- The planned write lock is per department and per workspace rather than one global lock. Its key carries the
  organisation, and locks are always taken in the order organisation, department, workspace.
- Revision counters, caches and read projections are keyed by organisation and department, so one organisation's
  writes never invalidate or serve another organisation's reads.

Current ownership
TABLES describes the existing placement, including indirect ownership. Each parent is an alternative route
to the same tenant. The organisation row itself is the root. The other inventories use the owning table as
their scope. Run `python -m scripts.check_tenancy` to compare these declarations with storage definitions.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Owner:
    kind: str
    reason: str = ""
    scope: str = ""
    parents: tuple[tuple[str, str], ...] = ()  # local column, parent table


def platform(reason: str) -> Owner:
    return Owner("platform", reason=reason)


def via(column: str, parent: str) -> Owner:
    return Owner("organisation", parents=((column, parent),))


@dataclass(frozen=True)
class Table:
    owner: Owner
    # JSON and binary formats inherit this row's owner. List columns explicitly so additions need review.
    stored: str = ""
    logical_key: bool = False


DIRECT = Owner("organisation", scope="organisation_id")
DEPARTMENT = via("department_id", "departments")
WORKSPACE = via("workspace_id", "workspaces")

TABLES = {
    "absence_report_settings": Table(DEPARTMENT),
    "account_links": Table(DEPARTMENT),
    "accounts": Table(platform("Sign-in accounts")),
    "agent_calls": Table(via("grant_id", "agent_grants")),
    "agent_clients": Table(platform("Registered client metadata"), "redirect_uris"),
    "agent_consents": Table(platform("Pending client consent"), "scopes"),
    "agent_grants": Table(DIRECT, "scopes"),
    "agent_tokens": Table(via("grant_id", "agent_grants")),
    "ai_calls": Table(DEPARTMENT),
    "ai_provider_profiles": Table(DEPARTMENT, "reasoning"),
    "announcement_receipts": Table(Owner("organisation", parents=(
        ("content_id", "department_content"), ("event_occurrence_id", "event_occurrences")))),
    "application_branding": Table(platform("Installation branding"), "data previous"),
    "approvals": Table(WORKSPACE),
    "assignment_types": Table(DEPARTMENT, "definition"),
    "assignments": Table(via("shift_id", "shifts"), "segments"),
    "audit_events": Table(DEPARTMENT, "detail"),
    "auth_configuration": Table(platform("Installation sign-in settings"), "data previous"),
    "auth_login_events": Table(platform("Sign-in audit")),
    "availability": Table(DEPARTMENT),
    "availability_patterns": Table(DEPARTMENT, "weekdays"),
    "benchmark_results": Table(DEPARTMENT, "workspace_ids report"),
    "billing_plans": Table(platform("Plans every organisation can choose from"), "limits"),
    "branding_icon_artifacts": Table(platform("Installation icons"), "content"),
    "branding_images": Table(platform("Installation artwork"), "content"),
    "bulk_staged": Table(DEPARTMENT, "payload"),
    "calendar_feeds": Table(DEPARTMENT, "hidden_event_type_ids"),
    "capabilities": Table(DEPARTMENT),
    "capability_grants": Table(DEPARTMENT),
    "catalogue_conversions": Table(DEPARTMENT, "manifest plan proof"),
    "categories": Table(DEPARTMENT),
    "change_sets": Table(WORKSPACE, "before_snapshot"),
    "cohorts": Table(DEPARTMENT),
    "command_receipts": Table(DEPARTMENT, "required_roles result"),
    "contact_types": Table(DEPARTMENT, "dial visibility validation_format"),
    "date_sets": Table(DEPARTMENT, "entries"),
    "definition_history": Table(DEPARTMENT, "snapshot"),
    "department_content": Table(DEPARTMENT, "audience"),
    "department_draft_settings": Table(DEPARTMENT),
    "departments": Table(DIRECT,
        "generation_defaults wish_settings display_settings bulk_settings weekend_days "
        "swap_kinds_allowed cover_alert_lead_hours email_settings"),
    "display_settings_versions": Table(DEPARTMENT, "definition"),
    "eligibilities": Table(DEPARTMENT),
    "email_deliveries": Table(DEPARTMENT),
    "event_occurrences": Table(DEPARTMENT, "data"),
    "event_stream_leases": Table(platform("Short-lived per-identity SSE stream leases")),
    "event_types": Table(DEPARTMENT, "default_audience default_tag_ids"),
    "events": Table(DEPARTMENT, "organiser_ids presenter_ids audience repeat occurrence_data"),
    "fairness_ledger": Table(DEPARTMENT),
    "feature_rollouts": Table(platform("Rollout stage of optional features; names organisations by id only"), "organisation_ids"),
    "feedback_reports": Table(DEPARTMENT,
        "recent_routes view_state role_names viewport recent_errors request_ids mark screenshot"),
    "identities": Table(platform("Sign-in identities")),
    "import_batches": Table(DEPARTMENT, "rows"),
    "import_sources": Table(DEPARTMENT, "made_by extraction result content"),
    "integration_credentials": Table(DEPARTMENT, "token_ciphertext"),
    "job_candidate_evidence": Table(via("job_id", "jobs"), "payload"),
    "job_feasibility_results": Table(via("job_id", "jobs"), "payload"),
    "jobs": Table(DEPARTMENT,
        "input_snapshot resume_state resume_checkpoint search_control result read_metadata "
        "result_summary progress supersedes"),
    "leave_balance_policies": Table(DEPARTMENT, "definition previous_definition"),
    "leave_types": Table(DEPARTMENT),
    "location_closures": Table(DEPARTMENT),
    "location_types": Table(DEPARTMENT),
    "locations": Table(DEPARTMENT),
    "login_attempts": Table(platform("Sign-in throttling")),
    "mailbox_connections": Table(DEPARTMENT),
    "mailbox_oauth_flows": Table(DEPARTMENT),
    "memberships": Table(DEPARTMENT),
    "mentorships": Table(DEPARTMENT, "assignment_type_ids service_ids"),
    "monitor_incidents": Table(DEPARTMENT, "raw_payload"),
    "monitor_integrations": Table(DEPARTMENT),
    "notification_policy_versions": Table(DEPARTMENT, "definition"),
    "notification_preference_versions": Table(DEPARTMENT, "definition"),
    "notifications": Table(via("outbox_id", "outbox")),
    "oidc_flows": Table(platform("Pending sign-in state")),
    "operating_calendars": Table(DEPARTMENT, "definition"),
    "organisation_feature_flags": Table(DIRECT),
    "organisation_settings": Table(DIRECT, "values"),
    "organisation_subscriptions": Table(DIRECT, "terms"),
    "organisations": Table(Owner("organisation", scope="id")),
    "outbox": Table(DEPARTMENT, "payload"),
    "people": Table(DIRECT, "rota_aliases tags"),
    "person_test_classifications": Table(via("person_id", "people")),
    "person_contacts": Table(DEPARTMENT, "visibility_override"),
    "planner_views": Table(DEPARTMENT, "definition"),
    "planning_group_versions": Table(DEPARTMENT, "definition"),
    "planning_settings_versions": Table(DEPARTMENT, "definition"),
    "policies": Table(DEPARTMENT, "definition"),
    "policy_exceptions": Table(DEPARTMENT),
    "policy_seed_lines": Table(DEPARTMENT, "line"),
    "programme_calendar_entries": Table(DEPARTMENT),
    "programme_memberships": Table(DEPARTMENT),
    "programmes": Table(DEPARTMENT),
    "publication_change_lists": Table(DEPARTMENT, "changes"),
    "publication_people": Table(via("publication_id", "publications")),
    "publication_rules": Table(DEPARTMENT, "rules"),
    "publications": Table(DEPARTMENT, "snapshot validation"),
    "push_attempts": Table(via("delivery_id", "push_deliveries")),
    "push_deliveries": Table(DEPARTMENT),
    "push_enrollments": Table(DEPARTMENT),
    "push_installations": Table(DEPARTMENT),
    "push_provider_states": Table(platform("Transport authorisation and backoff")),
    "push_subscription_versions": Table(via("installation_id", "push_installations")),
    "push_transport_leases": Table(via("outbox_id", "outbox")),
    "pwa_system_versions": Table(platform("Installation push configuration"), "definition"),
    "rate_limits": Table(platform("Service throttling")),
    "read_projection_warm_cursors": Table(platform("Worker scan position")),
    "record_insertions": Table(platform("Global insertion ordinals")),
    "recurring_series": Table(DEPARTMENT, "definition"),
    "reference_imports": Table(DEPARTMENT, "manifest"),
    "release_notes": Table(platform("Product release notes, the same for every organisation"), "items"),
    "requests": Table(DEPARTMENT, "overtime details"),
    "resource_pools": Table(DEPARTMENT),
    "review_decisions": Table(WORKSPACE),
    "review_delegations": Table(DEPARTMENT),
    "review_routes": Table(DEPARTMENT, "definition"),
    "role_bindings": Table(DEPARTMENT),
    "rotation_attachments": Table(via("rotation_id", "rotations")),
    "rotation_templates": Table(DEPARTMENT, "blocks"),
    "rotation_types": Table(DEPARTMENT),
    "rotations": Table(DEPARTMENT),
    "rule_acknowledgements": Table(DEPARTMENT),
    "rule_source_bindings": Table(DEPARTMENT, "data"),
    "scheduling_facts": Table(DEPARTMENT, "data"),
    "score_check_extraction_jobs": Table(DEPARTMENT, "result"),
    "score_check_gap_decisions": Table(DEPARTMENT, "replacement"),
    "score_check_import_batches": Table(DEPARTMENT, "gaps provider_snapshot"),
    "score_settings_versions": Table(DEPARTMENT, "definition"),
    "self_approval_permissions": Table(DEPARTMENT, "actions"),
    "services": Table(DEPARTMENT),
    # The activity store can be attached separately. Its primary key is a logical reference.
    "session_activity": Table(via("session_id", "sessions"), logical_key=True),
    "sessions": Table(DEPARTMENT),
    "shift_services": Table(via("shift_id", "shifts")),
    "shifts": Table(WORKSPACE, "type_snapshot attributes series_snapshot template_skipped closure_source_absences"),
    "source_mappings": Table(DEPARTMENT),
    "staff_import_batches": Table(DEPARTMENT, "rows applied"),
    "staff_wishes": Table(DEPARTMENT, "repeat outcome_reasons"),
    "swap_events": Table(via("swap_id", "swap_requests"), "detail"),
    "swap_offer_audience": Table(via("swap_id", "swap_requests")),
    "swap_requests": Table(DEPARTMENT),
    "table_view_defaults": Table(DEPARTMENT, "tabs"),
    "table_views": Table(DEPARTMENT, "definition"),
    "tag_members": Table(DEPARTMENT),
    "tags": Table(DEPARTMENT, "labels"),
    "test_classifications": Table(platform("Explicit test sign-in classification")),
    "trainee_notes": Table(DEPARTMENT),
    "type_lead_ownership": Table(DEPARTMENT),
    "wish_ledger": Table(DEPARTMENT),
    "wish_overrides": Table(DEPARTMENT),
    "worker_heartbeats": Table(platform("Worker liveness")),
    "workspace_access_versions": Table(WORKSPACE),
    "workspace_baseline_dependencies": Table(DEPARTMENT, "field_scope"),
    "workspace_baseline_manifests": Table(DEPARTMENT, "source_counts"),
    "workspace_baselines": Table(DEPARTMENT,
        "requested_sources included_sources omitted_sources dependency_closure "
        "source_revisions provenance followed safety_receipts canonical_payload"),
    "workspace_config_keeps": Table(DEPARTMENT),
    "workspace_fork_bases": Table(DEPARTMENT, "base_content fork_content session_map"),
    "workspace_merge_proposals": Table(DEPARTMENT, "payload"),
    "workspace_read_projections": Table(WORKSPACE, "value"),
    "workspaces": Table(DEPARTMENT,
        "validation review_snapshot target_overrides rule_adjustments input_entries accepted_issues "
        "archive_state return_note"),
}


def scoped(table: str) -> Owner:
    """Non-table data follows its named organisation-owned row or scope."""
    return Owner("organisation", scope=table)


JOB_PAYLOADS = dict.fromkeys((
    "catalogue_proof", "feasibility", "fill_options", "generation", "generation_sequence",
    "merge_apply", "merge_preview", "planner_preview", "swap_audience", "validation",
), scoped("jobs"))


# The key before ':' identifies the writer module or storage mechanism.
FORMATS_BY_WRITER = {
    "api/baseline_manifest:MANIFEST_FORMAT": scoped("workspace_baseline_manifests"),
    "api/serialization:CANDIDATE_EVIDENCE_VERSION": scoped("job_candidate_evidence"),
    "api/publication_rules:FORMAT": scoped("publication_rules"),
    "api/snapshots:COVER_EVIDENCE_FORMAT": scoped("publications"),
    "api/workspace_baselines:BASELINE_WRITE_SCHEMA_VERSION": scoped("workspace_baselines"),
    "api/workspace_baselines:FULL_CAPTURE_SCHEMA_VERSION": scoped("workspace_baselines"),
    "api/workspace_baselines:GENERATION_MANIFEST_VERSION": scoped("workspaces"),
    "contracts/schemas:ROTATION_REFERENCE_FORMAT": scoped("reference_imports"),
    "contracts/schemas:BRANDING_IMAGE_FORMATS": platform("Installation artwork"),
    "contracts/schemas:DIAGNOSTICS_EXPORT_FORMATS": scoped("workspaces"),
    "api/services/branding:IMAGE_FORMATS": platform("Installation artwork"),
    "domain/input_manifest:FORMAT": scoped("workspaces"),
    "domain/solver_resume:PREPARATION_FORMAT": scoped("jobs"),
    "api/identity_store:_locked:open": platform("Account file lock"),
    "api/identity_store:_write:fdopen": platform("Sign-in accounts file"),
    "process_memory:memory_probe:open": platform("Process memory diagnostics"),
    "worker/main:_touch_alive_file:open": platform("Worker heartbeat file"),
    "domain/schedule_export:_xlsx_workbook:open": scoped("workspaces"),
    "api/services/score_check_isolation:_main:fdopen": scoped("score_check_extraction_jobs"),
    "api/services/score_check_isolation:_main:open": platform("Isolated parser output sink"),
    "web/src/account_memory:KEY": platform("Remembered sign-in"),
    "web/src/api:FIRST_READS": scoped("sessions"),
    "web/src/api:PENDING_STORE": scoped("command_receipts"),
    "web/src/api:ROTATED": platform("Browser session renewal signal"),
    "web/src/app:PHONE_CONTINUE": scoped("workspaces"),
    "web/src/app:SIGNED_OUT_AT": platform("Browser sign-out signal"),
    "web/src/app:LEGACY_SIGNED_OUT_AT": platform("Browser sign-out signal under the previous bundle name"),
    "web/src/autoschedule_setup:key": scoped("workspaces"),
    "web/src/offline_duties:OFFLINE_DUTIES_KEY": scoped("sessions"),
    "web/src/picker:RECENT": scoped("sessions"),
    "web/src/pwa:DISMISSED": platform("Device prompts"),
    "web/src/pwa:HINT": platform("Browser installation hint"),
    "web/src/pwa:KEY": platform("Push key identifier"),
    "web/src/pwa:BOUND": scoped("push_installations"),
    "web/src/pwa:CHANGE": scoped("push_installations"),
    "web/src/pwa:TAB_ALERTS": platform("Device notification preference"),
    "web/src/rotation_board:KEY": scoped("departments"),
    "web/src/rules_tree:key": scoped("departments"),
    "web/src/sheet:LAST_TYPE": scoped("sessions"),
    "web/src/side_panel:storeKey": platform("Panel widths"),
    "web/src/signin_recovery:KEY": platform("Sign-in recovery"),
    "web/src/stale_bundle:KEY": platform("Bundle reload marker"),
    "web/src/table_menu:store": scoped("sessions"),
    "web/src/table_view:k": scoped("table_views"),
    "web/src/table_view:rota.table.": scoped("table_views"),
    "web/src/table_view:key": scoped("table_views"),
    "web/src/theme:KEY": platform("Display preferences"),
}


def _names(namespace: str, names: str, owner: Owner) -> dict[str, Owner]:
    return {f"{namespace}:{name}": owner for name in names.split()}


# Shared and transaction-local namespaces. A function-local memo dies with the call.
CACHES = {
    "session:identity_test_flags": platform("Sign-in classifications"),
    "session:person_test_flags": scoped("people"),
    "session:plan_growth": scoped("people"),
    **_names("projection", """
        direct_checks fairness_eligible fairness_goals feasibility_fingerprint fingerprint generation_defaults home
        publication_coverage requests review_currency rule_catalogue rule_map score_review stored_check
        summary_check_v2 warm workspace_score
    """, scoped("workspace_read_projections")),
    **_names("session", """
        _activation_projection_cache _activation_shared_inputs
        _assignment_reply_inputs _baseline_hints
        _baseline_rows _conversion_receipts _hint_blocking_event_dates _input_changes _live_safety_sources
        _observation_neutral_content
        _planning_group_authority_contexts _preparation_parents _prepared_external_schedule
        _request_authority _request_parents _request_workspace_criteria _snapshot_department_ids
        _snapshot_input_revisions _verified_baselines _verified_baseline_state announcement_recipient_contexts anonymised_records
        bulk_department_people bulk_relationship_references bulk_staged_authorized condition_contexts
        condition_viewer_facts former_staff default_rotas event_recipient_contexts read_projection_inputs read_snapshots
        write_domain_snapshots
    """, scoped("departments")),
    **_names("web/src/app", "publishedCache scheduleCache baselineDriftCache academicCache fixCache",
             scoped("departments")),
    "web/src/dom:ruleCache": scoped("departments"),
    **_names("web/src/person_label", "codeCache nowCache narrowCache", scoped("departments")),
    "web/src/kept_answers:answersCache": scoped("workspaces"),
    "web/src/planner_people:rotationCache": scoped("departments"),
    "web/src/planner_week:ruleCache": scoped("workspaces"),
    "web/src/planner_why:cache": scoped("workspaces"),
    "web/src/table_view:viewCache": scoped("table_views"),
    "web/public/assets/sw:SHELL": platform("Public application shell"),
    "api/oidc:_JWKS_CACHE": platform("Sign-in verification keys"),
    "api/main:list_cache": scoped("departments"),
    **_names("api/live", "_events _waiters _versions _changes", scoped("departments")),
    "api/services/bulk_selection:_ROWS_CACHE": scoped("departments"),
    "api/services/common:_PUBLICATION_LABELS": scoped("publications"),
    "api/services/duty_reminders:_positions": scoped("departments"),
    **_names("api/services/fairness", "_department_data_cache _eligibility_cache _goals_building "
             "_department_data_building _eligibility_building", scoped("departments")),
    "api/services/home:_HOME_CACHE": scoped("departments"),
    "api/services/issues:PLANS": scoped("workspaces"),
    **_names("api/services/rule_catalogue", "_catalogue_cache _catalogue_building _baseline_catalogue_cache",
             scoped("departments")),
    "api/services/rule_masks:_MASKS": scoped("workspaces"),
    **_names("api/services/schedule_view", "_summaries _schedule_etags _operational_cache", scoped("departments")),
    "api/services/schedule_view:_revision_stamp_query": platform("Query structure"),
    "api/services/workspace_reads:_SHARED_INPUTS_CACHE": scoped("departments"),
    **_names("api/services/staffing", "_STAFFING_INDEX_CACHE _WHY_SOURCE_CACHE _WHY_RESULT_CACHE", scoped("workspaces")),
    **_names("worker/main", "_beat _app_beat _cover_checked _pruned _feedback_pruned _bulk_staged_pruned _generation_pruned "
             "_refused_offers_resumed _refused_offers_waiting "
             "_supersessions_filled _supersessions_retry_after _supersessions_failures _dropped_alerts_looked",
             platform("Worker timers")),
    "worker/main:_CLAIM_FAIRNESS": platform("Worker lane claim fairness state"),
    **_names("worker/main", "_RECOVERY_RETRIES _LEASES_TO_END _REFUSED_OFFER_RETRIES", platform("Worker retry times by job id")),
    "worker/main:_BENCHMARK_JOBS": scoped("jobs"),
    "worker/organisation_faults:_RESTING": platform("Worker retry times by organisation"),
    "worker/organisation_faults:_DATABASE_FAULTS": platform("Operational fault state"),
    "worker/main:_cover_look_ended": platform("Worker turn among organisations"),
    "api/services/read_projection_warming:_last_warmed": platform("Worker turn among organisations"),
    **_names("api/db", "_live_relationship_options live_mentorship_clause", platform("Query structure")),
    **_names("api/db", "_faults _engine_faults", platform("Operational fault counters")),
    "api/db:_deadline_connection": platform("Database deadline state"),
    **_names("api/schema", "supported_revision earlier_schema", platform("Schema head")),
    **_names("api/services/catalogue", "_referencing_tables _json_reference_columns", platform("Schema references")),
    **_names("api/serialization", "_RECORD_PLAN _SHIFT_LINK_PLAN", platform("SQLAlchemy column projection metadata")),
    "api/workspace_baselines:_review_adapter": platform("Validation adapter"),
    "api/workspace_baselines:_VERIFIED_BASELINES": scoped("workspaces"),
    **_names("contracts/schemas", "_primitive_adapter table_condition_definitions table_condition_registry "
             "condition_field_definition", platform("Validation schema")),
    "domain/conditions:_is_date_field": platform("Field metadata"),
    **_names("domain/conditions", "_bucket_descriptor _bucket_tree _choice_scope _own_bucket", scoped("departments")),
    "domain/date_sets:_resolved_entry": scoped("date_sets"),
    "domain/fairness:_date_range": platform("Calendar arithmetic"),
    "domain/participation:_cached_presence_intervals": scoped("assignments"),
    **_names("domain/rule_lines", "_valid _sources _expanded", scoped("policies")),
    "domain/rule_lines:_defaults": platform("Rule schema defaults"),
    "domain/rule_conflicts:_answer": scoped("policies"),
    "domain/rule_damage:_judged": scoped("policies"),
    **_names("domain/time", "_parsed local_midnight _local_stamp local_clock zone_info parse_date", platform("Calendar arithmetic")),
    **_names("domain/validation", "_authority_intervals _workload_windows", platform("Calendar arithmetic")),
}
