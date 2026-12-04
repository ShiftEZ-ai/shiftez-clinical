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
- Platform operators act outside every organisation; their access to one is explicit, time-bound and audited.

Data split
- Platform data: identities and accounts, sign-in configuration and flows, rate limits, branding, and worker and
  system state. It never holds customer content.
- Organisation data: everything else. A row is owned directly (it carries organisation_id) or through a named
  parent (a shift through its workspace, an assignment through its shift). Stored JSON, job and outbox payloads,
  files and cache entries belong to the row or scope they were made for, and their keys carry that scope.
- Table data, including stored JSON, file bytes, job payloads and outbox payloads, inherits its enclosing table's
  declared owner. Declare other storage separately. The CI ownership check reads the inventories below.

Placement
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
"""

PLATFORM = "platform"
ORGANISATION = "organisation"

# A table names the organisation directly or follows its named parent. A receipt has exactly one of two parents.
TABLE_OWNERS = {
    **dict.fromkeys((
        "absence_report_settings", "account_links", "ai_calls", "ai_provider_profiles", "assignment_types",
        "audit_events", "availability", "availability_patterns", "benchmark_results", "bulk_staged", "calendar_feeds",
        "capabilities", "capability_grants", "catalogue_conversions", "categories", "cohorts", "command_receipts",
        "contact_types", "date_sets", "definition_history", "department_content", "department_draft_settings",
        "display_settings_versions", "eligibilities", "email_deliveries", "event_occurrences", "event_types", "events",
        "fairness_ledger", "feedback_reports", "import_batches", "import_sources", "integration_credentials", "jobs",
        "leave_balance_policies", "leave_types", "location_closures", "location_types", "locations",
        "mailbox_connections", "mailbox_oauth_flows", "memberships", "mentorships", "monitor_incidents",
        "monitor_integrations", "notification_policy_versions", "notification_preference_versions",
        "operating_calendars", "outbox", "person_contacts", "planner_views", "planning_group_versions",
        "planning_settings_versions", "policies", "policy_exceptions", "policy_seed_lines", "programme_calendar_entries",
        "programme_memberships", "programmes", "publication_change_lists", "publications", "push_deliveries",
        "push_enrollments", "push_installations", "recurring_series", "reference_imports", "requests", "resource_pools",
        "review_delegations", "review_routes", "role_bindings", "rotation_templates", "rotation_types", "rotations",
        "rule_acknowledgements", "rule_source_bindings", "scheduling_facts", "score_check_extraction_jobs",
        "score_check_gap_decisions", "score_check_import_batches", "score_settings_versions", "self_approval_permissions",
        "services", "sessions", "source_mappings", "staff_import_batches", "staff_wishes", "swap_requests",
        "table_view_defaults", "table_views", "tag_members", "tags", "trainee_notes", "type_lead_ownership",
        "wish_ledger", "wish_overrides", "workspace_baselines", "workspace_config_keeps", "workspace_fork_bases",
        "workspace_merge_proposals", "workspaces",
    ), "departments"),
    **dict.fromkeys(("organisations", "departments", "people"), ORGANISATION),
    **dict.fromkeys((
        "accounts", "alembic_version", "application_branding", "auth_configuration", "auth_login_events",
        "branding_icon_artifacts", "branding_images", "identities", "login_attempts", "oidc_flows",
        "push_provider_states", "pwa_system_versions", "rate_limits", "worker_heartbeats",
        # Deployment-wide cursors and insertion ordinals hold references to tenant rows as operational metadata.
        "read_projection_warm_cursors", "record_insertions",
    ), PLATFORM),
    "announcement_receipts": ("department_content", "event_occurrences"),
    "approvals": "workspaces",
    "assignments": "shifts",
    "change_sets": "workspaces",
    "job_candidate_evidence": "jobs",
    "job_feasibility_results": "jobs",
    "notifications": "outbox",
    "publication_people": "publications",
    "push_attempts": "push_deliveries",
    "push_subscription_versions": "push_installations",
    "push_transport_leases": "outbox",
    "review_decisions": "workspaces",
    "rotation_attachments": "rotations",
    "shift_services": "shifts",
    "shifts": "workspaces",
    "swap_events": "swap_requests",
    "swap_offer_audience": "swap_requests",
    "workspace_access_versions": "workspaces",
    "workspace_read_projections": "workspaces",
}

# The scope carried by a process store's key. Platform stores include pure calculations and worker bookkeeping.
CACHE_OWNERS = {
    "apps.api.live._events": "departments",
    "apps.api.live._versions": "departments",
    "apps.api.live._changes": "departments",
    "apps.api.main.create_app.list_cache": "departments",
    "apps.api.main.create_app.list_building": "departments",
    "apps.api.services.bulk_selection._ROWS_CACHE": "departments",
    "apps.api.services.home._HOME_CACHE": "departments",
    "apps.api.services.issues.PLANS": "workspaces",
    "apps.api.services.rule_catalogue._catalogue_cache": "departments",
    "apps.api.services.rule_catalogue._catalogue_building": "departments",
    "apps.api.services.rule_catalogue._baseline_catalogue_cache": "workspace_baselines",
    "apps.api.services.schedule_view._summaries": "workspaces",
    "apps.api.services.staffing._WHY_SOURCE_CACHE": "workspaces",
    "apps.api.services.staffing._WHY_RESULT_CACHE": "workspaces",
    **dict.fromkeys((
        "apps.api.db._live_relationship_options", "apps.api.db.live_mentorship_clause", "apps.api.live._waiters",
        "apps.api.main.create_app.open_streams", "apps.api.oidc._JWKS_CACHE", "apps.api.schema.supported_revision",
        "apps.api.services.catalogue._referencing_tables", "apps.api.services.catalogue._json_reference_columns",
        "apps.worker.main._beat", "apps.worker.main._app_beat", "apps.worker.main._pruned",
        "apps.worker.main._feedback_pruned", "apps.worker.main._bulk_staged_pruned", "apps.worker.main._generation_pruned",
        "apps.worker.main._supersessions_filled", "apps.worker.main._supersessions_retry_after",
        "apps.worker.main._supersessions_failures", "packages.contracts.schemas._primitive_adapter",
        "packages.contracts.schemas.table_condition_definitions", "packages.contracts.schemas.table_condition_registry",
        "packages.contracts.schemas.condition_field_definition", "packages.domain.conditions._is_date_field",
        "packages.domain.conditions._bucket_descriptor", "packages.domain.conditions._bucket_tree",
        "packages.domain.date_sets._resolved_entry", "packages.domain.participation._presence_intervals",
        "packages.domain.rule_lines._valid", "packages.domain.rule_lines._defaults", "packages.domain.rule_lines._sources",
        "packages.domain.rule_lines._expanded", "packages.domain.time._parsed", "packages.domain.time.local_midnight",
        "packages.domain.time.local_stamp", "packages.domain.validation._midnight",
        "packages.domain.validation._workload_windows",
    ), PLATFORM),
}

# A writer's qualified name identifies its file format. Separate writers when formats have different owners.
FILE_OWNERS = {
    "apps.api.identity_store._locked": PLATFORM,
    "apps.api.identity_store.AutheliaUsersFile._write": PLATFORM,
    "apps.api.services.score_check_isolation._main": PLATFORM,  # stdout and the null device
    "apps.process_memory.memory_probe": PLATFORM,
    "apps.worker.main._touch_alive_file": PLATFORM,
}
