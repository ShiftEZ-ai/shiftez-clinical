import logging

from sqlalchemy import and_, or_, select
from packages.contracts import schemas as s
from apps.api import models as m
from apps.api.auth import _live, current_roles, department_person, has_installation_admin, require_role, person_access
from apps.api.errors import require
from apps.api.serialization import record, generation_defaults_record, offline_duties_ttl_hours
from .common import scoped, expected, history, range_overlaps, bump_inputs
from .bulk_settings import limits as bulk_limits


log = logging.getLogger(__name__)
SWAP_AUTOMATION_ISSUER = "fmuc:swap-automation"
ROLE_TARGET_IDENTITY_FIELDS = ("id", "display_name", "disabled")


def finish_store_disable(db, row, account, settings):
    """Repeating Disable on a disabled sign-in finishes a store write that an outage deferred. It writes only when the
    store can be read and still has this managed sign-in enabled; every other repeat stays "already disabled"."""
    from apps.api.identity_store import IdentityStoreError, store_for
    users = store_for(settings)
    if db.info.get("bulk") or account is None or users is None:
        return False
    try:
        entry = users.get(account.username)
    except IdentityStoreError:
        return False
    if entry is None or entry.get("disabled") is True:
        return False
    from .accounts import written
    written(lambda: users.set_disabled(account.username, True))
    db.info["sign_in_store_synced"] = True
    log.info("identity_disable_store_finished", extra={"identity_id": row.id})
    return True


def require_sign_in(identity):
    from scripts.system_command import MAINTENANCE_ISSUER
    system = {SWAP_AUTOMATION_ISSUER: "Department swap automation", MAINTENANCE_ISSUER: "System maintenance"}
    require(identity.issuer not in system, "AUTOMATION_IDENTITY",
            f"{system.get(identity.issuer, 'This identity')} is not a sign-in account", 409)


def require_unlinked_person(db, person_id, *, identity_id=None):
    # Serialize links across departments and count every linked sign-in, including pending invitations.
    locked = db.scalar(select(m.Person.id).where(m.Person.id == person_id).with_for_update(key_share=True))
    require(locked is not None, "NOT_FOUND", "Person not found", 404)
    linked = select(m.Identity.id).where(m.Identity.person_id == person_id)
    if identity_id is not None:
        linked = linked.where(m.Identity.id != identity_id)
    require(db.scalar(linked.limit(1)) is None,
            "PERSON_LINKED", "This person is already linked to another sign-in. Remove that link first", 409)


def identity_for_change(db, actor, target_id):
    """The shared sign-in change boundary, before exposing a target's revision or values."""
    require_role(actor, "admin")
    row = db.get(m.Identity, target_id)
    require(row is not None, "NOT_FOUND", "Identity not found", 404)
    require_sign_in(row)
    bindings = list(db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == target_id)))
    require(bindings and all(b.department_id == actor.department_id for b in bindings),
            "OPERATOR_REQUIRED", "Cross-department sign-in changes require the institutional operator", 403)
    return row


def _sign_in_role_state(identity, *, managed, accepted_at):
    if identity is None:
        return "unavailable"
    if identity.disabled:
        return "disabled"
    return "pending" if managed and accepted_at is None else "current"


def live_role_holder(db, binding, today, *, lock_account=False):
    """A current, enabled sign-in holder can sign in only after accepting a managed account."""
    if not _live(binding, today):
        return False
    identity = db.get(m.Identity, binding.identity_id)
    from scripts.system_command import MAINTENANCE_ISSUER
    if identity is None or identity.disabled or identity.issuer in (SWAP_AUTOMATION_ISSUER, MAINTENANCE_ISSUER):
        return False
    if lock_account:
        from . import accounts
        account = accounts.lock_link_account(db, binding.identity_id)
    else:
        account = db.scalar(select(m.Account).where(m.Account.identity_id == binding.identity_id))
    return _sign_in_role_state(identity, managed=account is not None,
                               accepted_at=account.accepted_at if account is not None else None) == "current"


def role_history_state(binding, day, identity, account):
    if binding.revoked:
        return "revoked"
    if not _live(binding, day):
        return "scheduled" if binding.starts_on > day else "ended"
    return _sign_in_role_state(identity, managed=account is not None,
                               accepted_at=account["accepted_at"] if account is not None else None)


def other_role_holders(db, department_id, identity_ids, role, *, permanent=True, lock_accounts=False):
    """Return whether another live holder exists outside the excluded sign-ins (open-ended by default)."""
    from .independence import today as local_today
    today = local_today(db, department_id)
    checked = set()
    bindings = list(db.scalars(
        select(m.RoleBinding)
        .where(m.RoleBinding.department_id == department_id, m.RoleBinding.role == role)
        .order_by(m.RoleBinding.identity_id, m.RoleBinding.id)
    ))
    for binding in bindings:
        if binding.identity_id in identity_ids or binding.identity_id in checked:
            continue
        if (permanent and binding.ends_on is not None) or not _live(binding, today):
            continue
        checked.add(binding.identity_id)
        if live_role_holder(db, binding, today, lock_account=lock_accounts):
            return True
    return False


def other_admins(db, department_id, identity_id, *, permanent=True, lock_accounts=False):
    return other_role_holders(db, department_id, {identity_id}, "admin",
                              permanent=permanent, lock_accounts=lock_accounts)


def has_protected_explicit_role(db, identity_id, day):
    """Active or future unrevoked EXPLICIT_ROLES bindings require access.system_roles for credential links."""
    return db.scalar(select(m.RoleBinding.id).where(
        m.RoleBinding.identity_id == identity_id, m.RoleBinding.role.in_(s.EXPLICIT_ROLES),
        m.RoleBinding.revoked.is_(False),
        or_(m.RoleBinding.ends_on.is_(None), m.RoleBinding.ends_on > day)).limit(1)) is not None


def other_invite_resenders(db, department_id, target_id, *, lock_accounts=False):
    """Return whether another live, accepted, enabled sign-in can resend target_id's invite in this department."""
    from apps.api.auth import effective_roles, held_roles
    from apps.api.commands import command_roles
    from .independence import today as local_today

    if any(dept_id != department_id for dept_id in db.scalars(
            select(m.RoleBinding.department_id).where(m.RoleBinding.identity_id == target_id))):
        return False
    today = local_today(db, department_id)
    resend_roles = tuple(command_roles(s.Command(kind="account.resend", payload={"reason": "Recovery eligibility check"})))
    candidate_roles = tuple(dict.fromkeys((*resend_roles, "admin")))
    protected = has_protected_explicit_role(db, target_id, today)
    system_roles = s.PERMISSIONS["access.system_roles"]
    checked = set()
    bindings = list(db.scalars(
        select(m.RoleBinding)
        .where(m.RoleBinding.department_id == department_id, m.RoleBinding.role.in_(candidate_roles))
        .order_by(m.RoleBinding.identity_id, m.RoleBinding.id)
    ))
    for binding in bindings:
        if binding.identity_id == target_id or binding.identity_id in checked:
            continue
        if not _live(binding, today):
            continue
        checked.add(binding.identity_id)
        if not live_role_holder(db, binding, today, lock_account=lock_accounts):
            continue
        roles = effective_roles(held_roles(db, binding.identity_id, department_id, day=today))
        if s.INSTALLATION_ADMIN_ROLE in system_roles and has_installation_admin(db, binding.identity_id):
            roles = roles | {s.INSTALLATION_ADMIN_ROLE}
        if roles.intersection(resend_roles) and (not protected or roles.intersection(system_roles)):
            return True
    return False


def keep_developer(db, identity_ids, department_id=None):
    """Disabling sign-ins must leave Developer cover in every affected department."""
    from .independence import today as local_today
    query = select(m.RoleBinding).where(
        m.RoleBinding.identity_id.in_(identity_ids), m.RoleBinding.role.in_(s.SYSTEM_ROLES))
    if department_id is not None:
        query = query.where(m.RoleBinding.department_id == department_id)
    for binding in db.scalars(query):
        if live_role_holder(db, binding, local_today(db, binding.department_id)):
            require(other_role_holders(db, binding.department_id, identity_ids, binding.role), "LAST_DEVELOPER",
                    "Keep at least one Developer: give someone else the Developer role first", 409)


def keep_installation_admin(db, actor, *, binding_id=None, identity_ids=()):
    """Keep cover in every affected organisation and the installation under the command writer lock."""
    if db.info.get("bulk"):
        db.flush()
    if any(has_installation_admin(db, identity_id) for identity_id in identity_ids):
        require_role_change(db, actor, s.INSTALLATION_ADMIN_ROLE)
    # A sign-in may hold grants in several organisations; removing it must not strip another one's last holder.
    others = set(db.scalars(select(m.Department.organisation_id).join(
        m.RoleBinding, m.RoleBinding.department_id == m.Department.id).where(
        m.RoleBinding.identity_id.in_(identity_ids), m.RoleBinding.role == s.INSTALLATION_ADMIN_ROLE))) if identity_ids else set()
    for organisation_id in (actor.organisation_id, *sorted(others - {actor.organisation_id}), None):
        scope = {'organisation_id': organisation_id, 'permanent': True}
        require(has_installation_admin(db, excluding_binding_id=binding_id, excluding_identities=identity_ids, **scope)
                or not has_installation_admin(db, **scope), "LAST_INSTALLATION_ADMIN",
                f"Give someone else the {s.ROLE_LABELS[s.INSTALLATION_ADMIN_ROLE]} role before removing this access", 409)


def organisation_identities(actor):
    """Exclude sign-ins that belong to another organisation."""
    departments = select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id)
    people = select(m.Person.id).where(m.Person.organisation_id == actor.organisation_id)
    return and_(m.Identity.id.not_in(select(m.RoleBinding.identity_id).where(m.RoleBinding.department_id.not_in(departments))),
                or_(m.Identity.person_id.is_(None), m.Identity.person_id.in_(people)))


def department_identities(actor):
    """An unbound sign-in is selectable by the department that registered it."""
    bindings = select(m.RoleBinding.id).where(m.RoleBinding.identity_id == m.Identity.id)
    registered = select(m.AuditEvent.id).where(m.AuditEvent.department_id == actor.department_id,
        m.AuditEvent.action == "identity.bind", m.AuditEvent.target_id == m.Identity.id).exists()
    # Older registrations have a receipt but no audit target ID.
    registration_receipts = select(m.CommandReceipt.result["record"]["id"].as_string()).where(
        m.CommandReceipt.department_id == actor.department_id, m.CommandReceipt.command_kind == "identity.bind")
    people = select(m.Person.id).where(department_person(actor.organisation_id, actor.department_id))
    unlinked = and_(m.Identity.person_id.is_(None), or_(
        bindings.where(m.RoleBinding.department_id == actor.department_id).exists(),
        and_(~bindings.exists(), or_(registered, m.Identity.id.in_(registration_receipts)))))
    return and_(organisation_identities(actor), or_(m.Identity.person_id.in_(people), unlinked))


def sign_in_identities(actor, settings):
    """Access and bulk pickers expose the same managed sign-ins, including unbound accounts."""
    from scripts.system_command import MAINTENANCE_ISSUER
    return and_(department_identities(actor),
                or_(m.Identity.issuer.in_(["local-development", settings.oidc_issuer,
                    select(m.AuthConfiguration.data["issuer"].as_string()).where(
                        m.AuthConfiguration.id == "environment").scalar_subquery()]),
                    m.Identity.id.in_(select(m.Account.identity_id)),
                    m.Identity.id.in_(select(m.RoleBinding.identity_id))),
                m.Identity.issuer.not_in([SWAP_AUTOMATION_ISSUER, MAINTENANCE_ISSUER]))


def can_edit_organisation_settings(db, actor):
    # Connected agents never hold the installation role (auth.agent_roles), whatever their sign-in holds.
    return (actor.agent_grant_id is None and actor.permits('admin')
            and has_installation_admin(db, actor.identity_id, organisation_id=actor.organisation_id))


def display_settings(db, actor, command):
    from .display_settings import change
    return change(db, actor, command)


def department_settings(db, actor, command, settings):
    require_role(actor, 'admin')
    require(command.target_id == actor.department_id, 'NOT_FOUND', 'Department not found', 404)
    value = s.DepartmentSettingsInput.model_validate(command.payload)
    require(value.generation_defaults is None or value.generation_defaults.weight_preset == 'department_defaults',
            'INVALID_OPTIONS', 'Named weight presets apply only to individual runs; save department defaults with '
            'weight_preset set to department_defaults')
    department = db.scalar(select(m.Department).where(m.Department.id == actor.department_id).with_for_update())
    organisation = db.get(m.Organisation, actor.organisation_id)
    expected(department, value.department_revision)
    expected(organisation, command.expected_revision)
    calendar_id = (value.operating_calendar_id if 'operating_calendar_id' in value.model_fields_set
                   else department.operating_calendar_id)
    changed_calendar = calendar_id != department.operating_calendar_id
    if changed_calendar and calendar_id is not None:
        calendar = scoped(db, m.OperatingCalendar, calendar_id, actor)
        require(calendar.active, 'CALENDAR_INACTIVE', 'Choose an active department operating calendar', 409)
    org_values = {'name': value.organisation_name, 'timezone': value.timezone, 'week_start': value.week_start}
    if value.share_people_between_departments is not None:
        org_values['share_people_between_departments'] = value.share_people_between_departments
    changed_org = any(getattr(organisation, key) != val for key, val in org_values.items())
    if changed_org:
        require(can_edit_organisation_settings(db, actor), 'ORGANISATION_ADMIN_REQUIRED',
                f"Changing organisation-wide settings requires the {s.ROLE_LABELS[s.INSTALLATION_ADMIN_ROLE]} role", 403)
    stored_defaults = s.GenerationOptions.model_validate(generation_defaults_record(department.generation_defaults) or {})
    from . import score_settings
    previous_score_definition = score_settings.definition_from_options(stored_defaults.model_dump(mode='json'))
    from .jobs import merged
    generation_defaults = stored_defaults.model_dump(mode='json', exclude_unset=True)
    if value.generation_defaults is not None:
        generation_defaults = s.GenerationOptions.model_validate(merged(generation_defaults,
            value.generation_defaults.model_dump(mode='json', exclude_unset=True))).model_dump(mode='json')
    wish_settings = (value.wish_settings.model_dump(mode='json') if value.wish_settings is not None
                     else department.wish_settings)
    from .wishes import require_default_points, require_supported_approval
    if value.wish_settings is not None:
        for preference in value.wish_settings.types.values():
            require_supported_approval(preference)
    budget = s.GenerationOptions.model_validate(generation_defaults).scoring.wish_budget_points
    for kind, preference in s.WishSettings.model_validate(wish_settings or {}).types.items():
        require_default_points(kind, preference.default_points, budget)
    if value.inherit_generation_mode:
        generation_defaults.pop('mode', None)
    elif value.generation_defaults is not None and 'mode' not in value.generation_defaults.model_fields_set:
        # Saving other defaults must neither change a saved choice nor pin an inherited assignment mode.
        current_defaults = department.generation_defaults or {}
        if 'mode' in current_defaults:
            generation_defaults['mode'] = current_defaults['mode']
        else:
            generation_defaults.pop('mode', None)
    resolved_defaults = s.GenerationOptions.model_validate({**s.GenerationOptions().model_dump(), **generation_defaults})
    changed_generation = department.generation_defaults != generation_defaults
    changed_score_settings = previous_score_definition != score_settings.definition_from_options(generation_defaults)
    changed_department = department.name != value.department_name or department.wish_settings != wish_settings
    changed_inputs = (changed_department or changed_calendar
                      or ('mode' in stored_defaults.model_fields_set) != ('mode' in generation_defaults)
                      or stored_defaults.model_dump(mode='json', exclude=s.GENERATION_RUNTIME_OPTIONS) !=
                      resolved_defaults.model_dump(mode='json', exclude=s.GENERATION_RUNTIME_OPTIONS))
    weekend = value.weekend_days if value.weekend_days is not None else department.weekend_days
    changed_weekend = department.weekend_days != weekend
    changed_inputs |= changed_weekend and calendar_id is None
    # How leave shows on findings is applied when they are read (leave_disclosure.py): no rota input changes either.
    leave = value.leave_reason_display or department.leave_reason_display
    swap_kinds = value.swap_kinds_allowed if value.swap_kinds_allowed is not None else department.swap_kinds_allowed
    swap_open = value.swap_open_offers if value.swap_open_offers is not None else department.swap_open_offers
    changed_display = (changed_weekend or department.leave_reason_display != leave
                       or department.swap_kinds_allowed != swap_kinds or department.swap_open_offers != swap_open)
    announcement_settings = {key: getattr(value, key) for key in (
        'announcement_send_time', 'announcement_auto_reminder_days', 'announcement_reminder_interval_hours')
        if key in value.model_fields_set}
    require(all(val is not None or key == 'announcement_auto_reminder_days' for key, val in announcement_settings.items()),
            'VALUE_INVALID', 'Send time and reminder interval cannot be empty')
    changed_announcements = any(getattr(department, key) != val for key, val in announcement_settings.items())
    event_settings = {key: getattr(value, key) for key in ('event_horizon_days', 'event_receipt_window_days')
                      if key in value.model_fields_set}
    require(all(val is not None for val in event_settings.values()), 'VALUE_INVALID', 'Event windows cannot be empty')
    changed_events = any(getattr(department, key) != val for key, val in event_settings.items())
    cover_alert_hours = (value.cover_alert_lead_hours if 'cover_alert_lead_hours' in value.model_fields_set
                         else department.cover_alert_lead_hours)
    changed_cover_alerts = department.cover_alert_lead_hours != cover_alert_hours
    swap_settings = {key: getattr(value, key) if key in value.model_fields_set else getattr(department, key)
                     for key in ('swap_review_route_id', 'swap_auto_prepare', 'swap_auto_publish')}
    swap_settings.update({key: getattr(value, key) if getattr(value, key) is not None else getattr(department, key)
                          for key in ('swap_offer_window_days', 'swap_open_offer_cap')})
    if 'swap_review_route_id' in value.model_fields_set and value.swap_review_route_id is not None:
        route = scoped(db, m.ReviewRoute, value.swap_review_route_id, actor)
        require(route.purpose == 'swap', 'ROUTE_PURPOSE', 'Choose a swap review route for swaps', 409)
        if value.swap_review_route_id != department.swap_review_route_id:
            require(route.status == 'active', 'ROUTE_STATE', 'Choose an active review route for swaps', 409)
    changed_swaps = any(getattr(department, key) != val for key, val in swap_settings.items())
    bulk_settings = value.bulk_settings.model_dump() if value.bulk_settings is not None else department.bulk_settings
    changed_bulk = department.bulk_settings != bulk_settings
    policy_approvals = (value.policy_retire_approvals_required if value.policy_retire_approvals_required is not None
                        else department.policy_retire_approvals_required)
    changed_policy_approvals = policy_approvals != department.policy_retire_approvals_required
    display = department.display_settings or {}
    controls = (value.generation_controls.model_dump(mode='json') if value.generation_controls is not None
                else display.get('generation_controls'))
    changed_controls = display.get('generation_controls') != controls
    animation = (value.autoschedule_animation.model_dump(mode='json') if value.autoschedule_animation is not None
                 else display.get('autoschedule_animation'))
    changed_animation = display.get('autoschedule_animation') != animation
    print_min_scale = (float(value.print_min_scale) if value.print_min_scale is not None
                       else display.get('print_min_scale'))
    changed_print_min_scale = display.get('print_min_scale') != print_min_scale
    offline_ttl = value.offline_duties_ttl_hours
    changed_offline_duties_ttl = offline_ttl is not None and offline_ttl != offline_duties_ttl_hours(display)
    score_check_enabled = (value.score_check_enabled if value.score_check_enabled is not None
                           else department.score_check_enabled)
    changed_score_check = department.score_check_enabled != score_check_enabled
    agent_access_enabled = (value.agent_access_enabled if value.agent_access_enabled is not None
                            else department.agent_access_enabled)
    changed_agent_access = department.agent_access_enabled != agent_access_enabled
    if (changed_score_check and score_check_enabled) or (changed_agent_access and agent_access_enabled):
        require_role(actor, *s.PERMISSIONS['access.system_roles'])
    # What Undo puts back (the client sends it with the new revisions).
    previous = {'department_name': department.name, 'organisation_name': organisation.name, 'timezone': organisation.timezone,
                'score_check_enabled': department.score_check_enabled,
                'agent_access_enabled': department.agent_access_enabled,
                'week_start': organisation.week_start, 'weekend_days': department.weekend_days,
                'operating_calendar_id': department.operating_calendar_id,
                'leave_reason_display': department.leave_reason_display,
                'swap_kinds_allowed': department.swap_kinds_allowed,
                'swap_open_offers': department.swap_open_offers,
                'announcement_send_time': department.announcement_send_time,
                'announcement_auto_reminder_days': department.announcement_auto_reminder_days,
                'announcement_reminder_interval_hours': department.announcement_reminder_interval_hours,
                'event_horizon_days': department.event_horizon_days,
                'event_receipt_window_days': department.event_receipt_window_days,
                'cover_alert_lead_hours': department.cover_alert_lead_hours,
                'policy_retire_approvals_required': department.policy_retire_approvals_required,
                **{key: getattr(department, key) for key in swap_settings}}
    if value.generation_defaults is not None or changed_generation:
        previous['generation_defaults'] = stored_defaults.model_dump(mode='json')
        if 'mode' not in stored_defaults.model_fields_set:
            previous['generation_defaults'].pop('mode')
            previous['inherit_generation_mode'] = True
    if value.bulk_settings is not None:
        previous['bulk_settings'] = bulk_limits(db, actor, settings)
    if value.wish_settings is not None:
        previous['wish_settings'] = s.WishSettings.model_validate(department.wish_settings or {}).model_dump(mode='json')
    if value.autoschedule_animation is not None:
        previous['autoschedule_animation'] = s.AutoscheduleAnimationSettings.model_validate(
            display.get('autoschedule_animation') or {}).model_dump(mode='json')
    if value.generation_controls is not None:
        previous['generation_controls'] = s.GenerationControls.model_validate(
            display.get('generation_controls') or {}).model_dump(mode='json')
    if value.print_min_scale is not None:
        raw_scale = display.get('print_min_scale')
        previous['print_min_scale'] = (
            float(raw_scale)
            if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool)
            else s.PRINT_MIN_SCALE_DEFAULT
        )
    if offline_ttl is not None:
        previous['offline_duties_ttl_hours'] = offline_duties_ttl_hours(display)
    if value.share_people_between_departments is not None:
        previous['share_people_between_departments'] = organisation.share_people_between_departments
    if changed_org:
        for key, val in org_values.items():
            setattr(organisation, key, val)
        organisation.revision += 1
    if changed_department or changed_calendar or changed_generation or changed_display or changed_announcements or changed_events or changed_cover_alerts or changed_swaps or changed_bulk or changed_policy_approvals or changed_animation or changed_controls or changed_print_min_scale or changed_offline_duties_ttl or changed_score_check or changed_agent_access:
        department.score_check_enabled = score_check_enabled
        department.agent_access_enabled = agent_access_enabled
        department.name = value.department_name
        if changed_score_settings:
            score_settings.sync_projection(db, actor, department, generation_defaults, value.reason)
        department.generation_defaults = generation_defaults
        department.wish_settings = wish_settings
        department.weekend_days = weekend
        department.operating_calendar_id = calendar_id
        department.leave_reason_display = leave
        department.bulk_settings = bulk_settings
        department.policy_retire_approvals_required = policy_approvals
        if changed_animation or changed_controls or changed_print_min_scale or changed_offline_duties_ttl:
            from .display_settings import append
            append(db, actor, department, {**display,
                **({'autoschedule_animation': animation} if changed_animation else {}),
                **({'generation_controls': controls} if changed_controls else {}),
                **({'print_min_scale': print_min_scale} if changed_print_min_scale else {}),
                **({'offline_duties_ttl_hours': offline_ttl} if changed_offline_duties_ttl else {})}, value.reason)
        department.swap_kinds_allowed = swap_kinds
        department.swap_open_offers = swap_open
        department.cover_alert_lead_hours = cover_alert_hours
        for key, val in (announcement_settings | event_settings | swap_settings).items():
            setattr(department, key, val)
        department.revision += 1
        history(db, actor, 'department_settings', department, value.reason)
    if changed_org or changed_inputs:
        bump_inputs(db, actor)
    if changed_org:
        history(db, actor, 'organisation_settings', organisation, value.reason)
    if changed_events or changed_org:
        department.events_checked_on = None
    return {'organisation': record(organisation), 'department': record(department),
            'previous': {**previous, 'department_revision': department.revision}}


def require_role_change(db, actor, role, *, grant=False):
    permission = s.ROLE_GRANT_PERMISSIONS[role]
    allowed = s.PERMISSIONS[permission]
    if permission == "access.installation_admin":
        require(actor.permits(*allowed), "FORBIDDEN",
                f"Ask an {s.ROLE_LABELS[role]} to change this access", 403)
        if db is not None and db.info.get("bulk"):
            # Bulk commands defer flushing; read revocations already made by this batch.
            db.flush()
            identity = db.get(m.Identity, actor.identity_id)
            held = current_roles(db, actor.identity_id, actor.department_id) - {role}
            installation_admin = role in allowed and actor.permits(role) and has_installation_admin(db, actor.identity_id)
            require(identity is not None and not identity.disabled and
                    (installation_admin or bool(held.intersection(allowed, actor.roles))), "INSTALLATION_ADMIN_REQUIRED",
                    f"Ask an {s.ROLE_LABELS[role]} to change this role", 403)
        return
    if permission == "role.grant":
        require_role(actor, *allowed)
        return
    if actor.permits(*allowed):
        return
    action = "grant" if grant else "revoke"
    require(False, "SYSTEM_ROLE_" + action.upper(),
            f"Only a Developer can {action} {s.ROLE_LABELS[role]} access"
            + "; ask the system owner to recover missing Developer access", 403)


def access_command(db, actor, command, settings):
    if not command.kind.startswith("role."):
        require_role(actor, "admin")
    if command.kind == "identity.bind":
        value = s.IdentityInput.model_validate(command.payload)
        require_sign_in(value)
        from .auth_configuration import current
        issuer = current(db, settings).issuer
        require(value.issuer == issuer and bool(issuer),
                "ISSUER_MISMATCH", "Identity binding must reference the configured institutional issuer")
        if value.person_id:
            person_access(db, actor, value.person_id)
        require(db.scalar(select(m.Identity).where(m.Identity.issuer == value.issuer, m.Identity.subject == value.subject)) is None,
                "IDENTITY_EXISTS", "This sign-in already exists. If it was disabled, use Enable sign-in on the Access page", 409)
        from .test_classification import write_classification
        row = m.Identity(**value.model_dump(exclude={"reason", "is_test"}))
        db.add(row)
        db.flush()
        if value.is_test:
            write_classification(db, row, True)
        return {"record": {**record(row, exclude=("password_hash",)), "is_test": value.is_test}}
    if command.kind in {"role.grant", "role.restore"}:
        restoring = command.kind == "role.restore"
        if restoring:
            decision = s.Decision.model_validate(command.payload)
            row = scoped(db, m.RoleBinding, command.target_id, actor)
            require_role_change(db, actor, row.role, grant=True)
            expected(row, command.expected_revision)
            require(row.revoked, "WORKFLOW_STATE", "Only a revoked access binding can be restored", 409)
        value = s.RoleInput.model_validate({**{key: getattr(row, key) for key in s.RoleInput.model_fields if key != "reason"},
                                           "reason": decision.reason} if restoring else command.payload)
        require_role_change(db, actor, value.role, grant=True)
        identity = db.scalar(select(m.Identity).where(m.Identity.id == value.identity_id, organisation_identities(actor)))
        require(identity is not None, "NOT_FOUND", "Identity not found", 404)
        require_sign_in(identity)
        require(db.scalar(select(m.Identity.id).where(m.Identity.id == identity.id, department_identities(actor))),
                "NOT_FOUND", "Identity not found", 404)
        require(not identity.disabled, "NOT_FOUND", "Identity not found", 404)
        existing = list(db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == identity.id,
                   m.RoleBinding.department_id == actor.department_id, m.RoleBinding.role == value.role)))
        for old in existing:
            if old.revoked:
                continue
            require(not range_overlaps(old.starts_on, old.ends_on, value.starts_on, value.ends_on),
                    "DUPLICATE_ROLE", "An overlapping access binding already exists", 409)
        if value.role in s.EXPLICIT_ROLES:
            from .accounts import lock_link_account, open_links
            lock_link_account(db, identity.id)
            for link in open_links(db, identity.id):
                link.revoked_at, link.revision = m.now(), link.revision + 1
        if restoring:
            row.revoked = False
            row.revision += 1
        else:
            row = m.RoleBinding(department_id=actor.department_id, **value.model_dump(exclude={"reason"}))
            db.add(row)
            db.flush()
        history(db, actor, "access", row, value.reason)
        return {"record": record(row)}
    if command.kind == "role.revoke":
        value = s.Decision.model_validate(command.payload)
        row = scoped(db, m.RoleBinding, command.target_id, actor)
        require_role_change(db, actor, row.role)
        expected(row, command.expected_revision)
        require(not row.revoked, "WORKFLOW_STATE", "This access binding has already been revoked", 409)
        if row.role == "admin":
            require(other_admins(db, actor.department_id, row.identity_id), "LAST_ADMIN",
                    "Keep at least one admin: give someone else the Admin role first", 409)
        if row.role == s.INSTALLATION_ADMIN_ROLE:
            keep_installation_admin(db, actor, binding_id=row.id)
        if row.role in s.SYSTEM_ROLES:
            from .independence import today as local_today
            if live_role_holder(db, row, local_today(db, actor.department_id)):
                keep_developer(db, {row.identity_id}, actor.department_id)
        row.revoked = True
        row.revision += 1
        from .auth_configuration import protect_break_glass
        protect_break_glass(db, settings, outage_affected={row.identity_id})
        history(db, actor, "access", row, value.reason)
        return {"record": record(row)}
    if command.kind in {"identity.disable", "identity.enable"}:
        s.Decision.model_validate(command.payload)  # the reason is kept in the audit log
        row = identity_for_change(db, actor, command.target_id)
        enable = command.kind == "identity.enable"
        if not enable:
            require(other_admins(db, actor.department_id, command.target_id), "LAST_ADMIN",
                    "Keep at least one admin: give someone else the Admin role first", 409)
        expected(row, command.expected_revision)
        from .accounts import lock_link_account
        if not enable and row.disabled and finish_store_disable(db, row, lock_link_account(db, row.id), settings):
            return {"record": record(row, exclude=("password_hash",))}
        require(row.disabled == enable, "IDENTITY_STATE", "Sign-in is already " + ("enabled" if enable else "disabled"), 409)
        account = lock_link_account(db, row.id)
        if not enable:
            keep_developer(db, {row.id})
            keep_installation_admin(db, actor, identity_ids={row.id})
        row.disabled = not enable
        row.revision += 1
        if not enable:
            from .auth_configuration import protect_break_glass
            protect_break_glass(db, settings, outage_affected={row.id})
        # A managed account follows in the sign-in service (an invitation not yet accepted stays disabled there).
        from apps.api.identity_store import store_for
        users = store_for(settings)
        require(not (db.info.get("bulk") and account and users and (not enable or account.accepted_at)),
                "BULK_EXTERNAL_SIDE_EFFECT", "Change this managed sign-in individually through Access", 409)
        if account and users and (not enable or account.accepted_at):
            from apps.api.identity_store import IdentityStoreError
            try:
                users.set_disabled(account.username, not enable)
            except IdentityStoreError as exc:
                # Disabling always succeeds here: the app already refuses this identity on every request. The audit
                # event records that the sign-in store still has to follow; enabling later writes it again.
                require(not enable, "SIGN_IN_SERVICE_UNAVAILABLE", str(exc), 503)
                db.info["sign_in_store_synced"] = False
                log.warning("identity_disable_store_unsynced", extra={"identity_id": row.id, "error": str(exc)})
        return {"record": record(row, exclude=("password_hash",))}
    if command.kind == "identity.link_person":
        value = s.IdentityPersonLink.model_validate(command.payload)
        from .accounts import managed
        row, _ = managed(db, actor, command.target_id, need_account=False)
        # Your own link decides whose duties, requests and approvals are yours: another admin changes it.
        require(row.id != actor.identity_id, "OWN_SIGN_IN",
                "Ask another admin to change the person linked to your own sign-in", 409)
        expected(row, command.expected_revision)
        require(row.person_id != value.person_id, "IDENTITY_STATE", "This sign-in is already linked to that person"
                if value.person_id else "This sign-in has no linked person", 409)
        from .agent_grants import lock_agent_identity
        lock_agent_identity(db, row.id)
        if value.person_id:
            person_access(db, actor, value.person_id)
            require_unlinked_person(db, value.person_id, identity_id=row.id)
        previous = row.person_id
        row.person_id, row.revision = value.person_id, row.revision + 1
        return {"record": record(row, exclude=("password_hash",)), "previous_person_id": previous}
    require(False, "UNKNOWN_COMMAND", "Unknown access command")
