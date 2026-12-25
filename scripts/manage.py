#!/usr/bin/env python3
"""Explicit operator entry points. No migrations or demo seeding on normal reads."""
import argparse
from collections import defaultdict
from contextlib import contextmanager, redirect_stdout, suppress
from dataclasses import replace
from datetime import date
import json
import os
from pathlib import Path
import secrets
import sys
from urllib.parse import parse_qsl
from urllib.request import url2pathname
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.script.revision import ResolutionError
from pydantic import ValidationError
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from apps.api.settings import (Settings, new_department_display_settings, new_department_session_limits,
                               new_department_timezone, refuse_test_flags, secret_from_env)
from apps.api.db import make_engine, transaction
from apps.api.errors import Problem
from apps.api.auth import PASSWORDS
from apps.api import models as m
from apps.api.serialization import record
from packages.contracts.schemas import AccountInvite, Decision, DUTY_RELATIVE_FIX, INSTALLATION_ADMIN_ROLE, PERMISSIONS, ROLE_LABELS, TypeDefinition
from migrations import safety
from migrations.source_safety import assigned, preflight_analyzer, scan_cache
from migrations.sql_safety import CURRENT_SCHEMA, duplicate_precheck_tokens

ROOT = Path(__file__).resolve().parents[1]


def alembic_config(url):
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def migrate(url):
    command.upgrade(alembic_config(url), "head")


def check_duplicate_prechecks(db, pending, fresh):
    """DUPLICATE_PRECHECKS contains literal SELECTs that return a row on conflict."""
    fills = defaultdict(lambda: defaultdict(set))

    def name_key(name):
        return name.lower() if db.dialect.name == 'sqlite' else name

    def relation_key(table):
        schema, _, name = name_key(table).rpartition('.')
        return name, '' if schema == CURRENT_SCHEMA else schema

    def record_fill(table, columns):
        name, schema = relation_key(table)
        fills[name][schema].update({None} if columns is None else map(name_key, columns))

    unproved = False
    for step in pending:
        indexes = []

        def record_precheck(query, new_table, table, columns):
            name, schema = relation_key(table)
            inputs = None if columns is None else set(map(name_key, columns))
            # Unqualified relations can resolve to an explicitly named schema.
            affected = any((not schema or not scope or schema == scope)
                           and (inputs is None or None in writes or not inputs.isdisjoint(writes))
                           for scope, writes in fills.get(name, {}).items())
            indexes.append((query, new_table, affected))

        analyzer = preflight_analyzer(step.path, record_fill=record_fill, record_duplicate_precheck=record_precheck)
        kind = analyzer.run()['class']
        unproved |= kind == 'destructive'
        declared = assigned(analyzer.tree, 'DUPLICATE_PRECHECKS')
        if 'DUPLICATE_PRECHECKS' not in analyzer.globals:
            declared = ()
        try:
            if not isinstance(declared, (list, tuple)) or not all(isinstance(query, str) for query in declared):
                raise ValueError('DUPLICATE_PRECHECKS must be a literal sequence of queries')
            # A newly created table is empty only when the revision is proven additive.
            required, empty = set(), set()
            affected = False
            for query, new_table, inputs_changed in indexes:
                tokens = duplicate_precheck_tokens(query)
                if new_table and kind == 'additive':
                    empty.add(tokens)
                else:
                    required.add(tokens)
                    affected |= inputs_changed
            queries = [(duplicate_precheck_tokens(query), query) for query in declared]
            if required - {tokens for tokens, _ in queries}:
                raise ValueError('missing duplicate pre-check matching the unique expression index')
            if affected:
                raise ValueError('pending fill may change unique expression index inputs before creation')
            if required and unproved and not fresh:
                raise ValueError('unproved pending migration may change unique expression index inputs before creation')
        except ValueError as exc:
            raise SystemExit(f'Refusing migration {step.revision}: {exc}') from None
        if fresh:
            continue  # There are no retained rows to check on a fresh database.
        for tokens, query in queries:
            if tokens in empty and tokens not in required:
                continue
            try:
                with db.exec_driver_sql(query) as result:
                    duplicate = result.fetchone() is not None
            except SQLAlchemyError:
                raise SystemExit(f'Refusing migration {step.revision}: could not run duplicate pre-check') from None
            if duplicate:
                raise SystemExit(f'Refusing migration {step.revision}: duplicate rows found by pre-check')


def _sqlite_migration_inspection_url(url):
    # Use the same filename and URI flag coercion as the SQLite driver.
    (filename,), options = url.get_dialect()().create_connect_args(url)
    if filename == ':memory:':
        return url
    if options.get('uri') and filename.startswith('file:'):
        # SQLAlchemy has already decoded the outer URL. A literal URI delimiter in its database
        # component can change the filename or swallow the read-only mode passed to SQLite.
        if '?' in url.database or '#' in filename:
            raise ValueError('Invalid SQLite URI path: encode reserved characters for both URL layers')
        location, _, native_query = filename[5:].partition('?')
        native_modes = [value for key, value in parse_qsl(native_query, keep_blank_values=True) if key == 'mode']
        if native_modes != ([url.query['mode']] if 'mode' in url.query else []):
            raise ValueError('Invalid SQLite URI options: cannot establish a read-only open')
        mode = url.query.get('mode', 'rwc')
        if mode == 'memory' or location == ':memory:':
            return url
        if mode not in {'ro', 'rw', 'rwc'}:
            raise ValueError('Unsupported SQLite database open mode')
        readonly = url.update_query_dict({'mode': 'ro'})
        location = location.removeprefix('//localhost') if location.startswith('//localhost/') else location
        local_path = not location.startswith('//') or location.startswith('///')
        if mode != 'rwc' or 'vfs' in url.query or not local_path or not location:
            return readonly
        path = Path(url2pathname(location))
    else:
        path = Path(filename).absolute()
        driver_options = {key: value for key, value in url.query.items() if key in options}
        readonly = url.set(database=path.as_uri(), query={**driver_options, 'mode': 'ro', 'uri': 'true'})
    try:
        path.stat()
    except FileNotFoundError:
        # Inspect an empty store only when the requested target can be created by the upgrade.
        return 'sqlite://'
    return readonly


def check_migrations(url, confirmed=()):
    """Read-only deploy gate, run before any backup, writer stop or upgrade.

    Refuses: a database whose recorded head this image does not contain (it is newer: an image downgrade), several
    recorded heads, any pending destructive revision without DESTRUCTIVE_REVIEWED, and, in production, a reviewed
    destructive revision the operator has not confirmed by id, unless the schema is fresh and empty.
    Returns the pending revision ids, oldest first.
    """
    script = ScriptDirectory.from_config(alembic_config(url))
    parsed = make_url(url)
    if parsed.get_backend_name() == 'sqlite':
        engine = create_engine(_sqlite_migration_inspection_url(parsed), hide_parameters=True)
    else:
        engine = make_engine(url)
    try:
        with engine.connect() as db:
            db.exec_driver_sql('SET TRANSACTION READ ONLY' if db.dialect.name == 'postgresql'
                               else 'PRAGMA query_only=ON')
            return _check_pending_migrations(db, script, confirmed)
    finally:
        engine.dispose()


def check_rule_dates(url):
    """Name every stored rule line whose date is relative to the duty, with what it does now. Reads only, on the schema
    before or after an upgrade. The output names real rules: keep it on the host."""
    from apps.api.services.duty_relative import stored
    parsed = make_url(url)
    sqlite = parsed.get_backend_name() == 'sqlite'
    engine = create_engine(_sqlite_migration_inspection_url(parsed), hide_parameters=True) if sqlite else make_engine(url)
    O, D, W = m.Organisation, m.Department, m.Workspace
    effects = {'never': 'never applies', 'never_met': 'can never be met', 'every_date': 'applies on every date', 'no_effect': 'its date has no effect'}
    found = checked = 0

    def reading():
        db.exec_driver_sql('PRAGMA query_only=ON' if sqlite else 'SET TRANSACTION READ ONLY')
        if not sqlite:  # a read that row security would shorten fails, so a rule is never left out in silence
            db.exec_driver_sql('SET LOCAL row_security = off')
        return db

    try:
        with engine.connect() as db:
            with db.begin():
                schema = inspect(reading())
                organisations = db.execute(select(O.id, O.name).order_by(O.name, O.id)).all() if O.__tablename__ in schema.get_table_names() else []
                fact_columns = {column['name'] for column in schema.get_columns(m.SchedulingFact.__tablename__)} if organisations else set()
            for organisation in organisations:
                with db.begin():
                    departments = {row.id: row.name for row in reading().execute(
                        select(D.id, D.name).where(D.organisation_id == organisation.id))}
                    rows = stored(db, list(departments), fact_columns=fact_columns)
                    checked += sum(db.scalar(select(func.count()).select_from(cls).where(
                        cls.department_id.in_(departments), cls.status.in_(('active', 'proposed')))) for cls in (m.Policy, m.SchedulingFact))
                    rotas = {row["workspace_id"] for row in rows} - {None}
                    rotas = {row.id: row.name for row in db.execute(select(W.id, W.name).where(W.id.in_(rotas)))} if rotas else {}
                    for row in rows:
                        found += 1
                        line = 'the whole rule' if row['line'] is None else f"line {row['line'] + 1}"
                        print(' | '.join((
                            organisation.name, departments[row['department_id']], f"{row['name']} ({row['rule_id']})", line,
                            'active' if row['status'] == 'active' else 'waiting for approval',
                            'mandatory' if row['mandatory'] else 'advisory', effects[row['effect']],
                            f"from {row['starts_on'] or 'any date'} until {row['ends_on'] or 'no end'}",
                            *([f"only in the rota {rotas.get(row['workspace_id'], 'that no longer exists')} ({row['workspace_id']})"]
                              if row['workspace_id'] else []))))
    except DBAPIError as error:
        if getattr(error.orig, 'sqlstate', None) != '42501':
            raise
        raise SystemExit('Not checked: this database role may not read every rule of every organisation. '
                         'Run the command as the role that runs the migrations.') from None
    finally:
        engine.dispose()
    if not organisations:
        raise SystemExit('Not checked: this database holds no organisation. Is it the right one?')
    looked = (f"{len(organisations)} organisation{'' if len(organisations) == 1 else 's'} and "
              f"{checked} rule{'' if checked == 1 else 's'} checked, personal limits included.")
    print(f"{found} rule line{'' if found == 1 else 's'} with a date relative to the duty: {looked} Nothing was changed. {DUTY_RELATIVE_FIX}"
          if found else f'None found: {looked}')


def _check_pending_migrations(db, script, confirmed):
    current = MigrationContext.configure(db).get_current_heads()
    fresh = not current and not (set(inspect(db).get_table_names()) - {"alembic_version"})
    if len(current) > 1:
        raise SystemExit(f"Refusing: the database records several migration heads {list(current)}; repair it first")
    base = current[0] if current else None
    try:
        pending = list(reversed(list(script.iterate_revisions("heads", base or "base"))))
    except ResolutionError:
        raise SystemExit(f"Refusing: the database is at migration {base}, which this image does not contain. The database "
                         "is newer than this release; deploying it would be a downgrade. Deploy the matching or a newer release.") from None
    with scan_cache():
        invalid = {r.revision: errors for r in pending if (errors := safety.declaration_errors(r.path))}
        if invalid:
            raise SystemExit(f"Refusing migration SAFETY_CLASS declarations: {invalid}. "
                             "Correct the declaration or review the changed source; see docs/release/data-safety.md")
        unsafe = {r.revision: issues for r in pending if (issues := safety.unreviewed(r.path))}
        if unsafe:
            raise SystemExit(f"Refusing destructive migration(s) without DESTRUCTIVE_REVIEWED: {unsafe}. See docs/release/data-safety.md")
        need = [r.revision for r in pending if safety.needs_confirmation(r.path)]
        missing = [r for r in need if r not in confirmed]
        if fresh:
            print("fresh database: destructive confirmations not required")
        if missing and not fresh and os.getenv("ROTA_ENV") == "production":
            raise SystemExit(f"Refusing: {missing} are reviewed DESTRUCTIVE migrations. Confirm a fresh verified backup, read "
                             f"their DESTRUCTIVE_REVIEWED notes, then rerun with --confirm-destructive {','.join(missing)} "
                             f"(deploy: FMUC_CONFIRM_DESTRUCTIVE={','.join(missing)})")
        check_duplicate_prechecks(db, pending, fresh)
        print(f"Database head: {base or 'empty'}; image head: {script.get_current_head()}; pending: {len(pending)}")
        for r in pending:
            print(f"  {r.revision}  {safety.classification(r.path)}" +
                  (f" (reviewed): {safety.marker(r.path)}" if r.revision in need else ""))
        return [r.revision for r in pending]


def demo_data(db, passwords=None, empty=False, *, timezone=None):
    if db.scalar(select(func.count()).select_from(m.Organisation)):
        raise RuntimeError("Refusing to seed a nonempty installation")
    credentials = passwords or {name: secrets.token_urlsafe(18) for name in ("admin", "coordinator", "approver", "credentialer", "staff", "operator", "auditor")}
    organisation = m.Organisation(name="Demonstration organisation · fictional data",
                                  timezone=new_department_timezone(timezone), week_start=6)
    db.add(organisation); db.flush()
    from apps.api.db import bind_organisation
    bind_organisation(db, organisation.id)
    department = m.Department(organisation_id=organisation.id, name="Department A",
                              **new_department_session_limits())
    db.add(department); db.flush()
    from apps.api.services.event_defaults import seed_department
    seed_department(db, department)
    from apps.api.services.leave_types import seed as seed_leave_types
    seed_leave_types(db, department.id)
    from apps.api.services.contacts import seed as seed_contacts
    seed_contacts(db, department.id)
    people = []
    for number in range(1, 4):
        # Keep the number with its marker so it is visible in short labels too.
        label = f"{ROLE_LABELS['staff']} {number:02}(test)"
        row = m.Person(organisation_id=organisation.id, display_name=label)
        db.add(row); db.flush(); people.append(row)
        db.add(m.PersonTestClassification(organisation_id=organisation.id, person_id=row.id))
    identities = {}
    hashes = {}
    for username, password in credentials.items():
        if password not in hashes:
            hashes[password] = PASSWORDS.hash(password)
        identity = m.Identity(issuer="local-development", subject=username, display_name=username.title() + " · Demo",
                              password_hash=hashes[password], person_id=people[0].id if username == "staff" else None)
        db.add(identity); db.flush(); identities[username] = identity
        db.add(m.TestClassification(identity_id=identity.id))
        db.add(m.RoleBinding(identity_id=identity.id, department_id=department.id, role=username, starts_on=date(2020, 1, 1)))
    db.flush()
    from apps.api.services.scoring_defaults import seed as seed_scoring_defaults
    seed_scoring_defaults(db, department.id)
    result = {"organisation_id": organisation.id, "department_id": department.id, "people": [p.id for p in people],
              "identities": {k: v.id for k, v in identities.items()}, "credentials": credentials}
    if empty:
        return result
    effective = {"department_id": department.id, "starts_on": date(2020, 1, 1), "active": True}
    from packages.contracts.schemas import OperatingCalendarDefinition
    calendar = m.OperatingCalendar(name="Demo departmental working days", description="Fictional quota calendar",
        definition=OperatingCalendarDefinition(timezone=organisation.timezone, week=[
            {'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]}
            for day in range(7) if day not in department.weekend_days]).model_dump(mode='json'), **effective)
    db.add(calendar); db.flush()
    department.operating_calendar_id = calendar.id
    category = m.Category(name="Demo practitioners", description="Fictional category; no implicit privileges", **effective)
    trainee_category = m.Category(name="Demo learners", description="Fictional training group", **effective)
    cap = m.Capability(name="Demo independent practice", description="Synthetic evidence only", **effective)
    supervisor = m.Capability(name="Demo supervision", description="Synthetic evidence only", **effective)
    location_type = m.LocationType(name="Outpatient room", description="Demo resource category", **effective)
    service = m.Service(name="Continuity clinic", description="Fictional service", **effective)
    secondary = m.Service(name="Review clinic", description="Fictional second service", **effective)
    db.add_all([category, trainee_category, cap, supervisor, location_type, service, secondary]); db.flush()
    location = m.Location(name="North consulting room", location_type_id=location_type.id, capacity=2, **effective)
    location2 = m.Location(name="South consulting room", location_type_id=location_type.id, capacity=2, **effective)
    definition = TypeDefinition(maximum_duration_minutes=960).model_dump(mode="json")
    typ = m.AssignmentType(name="Clinical review session", description="Fictional manual planning example", definition=definition, **effective)
    db.add_all([location, location2, typ]); db.flush()
    for person in people:
        db.add(m.Membership(person_id=person.id, category_id=category.id, department_id=department.id, starts_on=date(2020, 1, 1)))
        for svc in (service, secondary):
            db.add(m.Eligibility(person_id=person.id, service_id=svc.id, department_id=department.id, starts_on=date(2020, 1, 1)))
        for capability in (cap, supervisor):
            db.add(m.CapabilityGrant(person_id=person.id, capability_id=capability.id, department_id=department.id,
                                     granted_by=identities["credentialer"].id, evidence="Fictional demo evidence, not a clinical authorisation", starts_on=date(2020, 1, 1)))
    for kind, row in (("operating_calendars", calendar), ("categories", category), ("categories", trainee_category), ("capabilities", cap), ("capabilities", supervisor),
                      ("location_types", location_type), ("locations", location), ("locations", location2), ("services", service), ("services", secondary), ("assignment_types", typ)):
        db.add(m.DefinitionHistory(department_id=department.id, kind=kind, object_id=row.id, object_revision=row.revision,
                                   snapshot=record(row), actor_id=identities["admin"].id, reason="Fictional bootstrap configuration"))
    result.update({"category": category.id, "trainee_category": trainee_category.id, "capability": cap.id, "supervisor_capability": supervisor.id,
                   "location_type": location_type.id, "locations": [location.id, location2.id], "services": [service.id, secondary.id], "type": typ.id})
    return result


BOOTSTRAP_AUDIT_ACTION = "installation.bootstrap"
UNVERIFIED_BOOTSTRAP = ("No unique pending first administrator with verifiable setup evidence. "
                        "Use the original setup link if it still works. Otherwise ask the installation "
                        "owner for verified recovery before upgrading.")
OTHER_ADMIN_RECOVERY = ("This department already has another accepted, enabled administrator who can resend this invitation. "
                        "Ask that administrator to resend the invitation in the app on the Access page.")


def first_admin_invitation(db):
    """Find the original pending bootstrap invitation from its receipt, audit and stored link."""
    from apps.api.auth import held_roles
    from apps.api.services.access import other_invite_resenders
    from apps.api.services.accounts import LOCAL_ISSUER, lock_link_account
    from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT

    maintenance = db.scalar(select(m.Identity).where(m.Identity.issuer == MAINTENANCE_ISSUER,
        m.Identity.subject == MAINTENANCE_SUBJECT, m.Identity.disabled.is_(True)))
    if maintenance is None:
        raise RuntimeError(UNVERIFIED_BOOTSTRAP)
    events = list(db.scalars(select(m.AuditEvent).where(
        m.AuditEvent.actor_id == maintenance.id, m.AuditEvent.action == BOOTSTRAP_AUDIT_ACTION).limit(2)))
    if len(events) != 1:
        raise RuntimeError(UNVERIFIED_BOOTSTRAP)
    event, = events
    receipt_id = event.detail.get("receipt_id")
    receipt = db.get(m.CommandReceipt, receipt_id) if receipt_id is not None else None
    if (not event.detail.get("maintenance") or receipt is None or receipt.actor_id != maintenance.id
            or receipt.department_id != event.department_id or receipt.command_kind != "account.invite"):
        raise RuntimeError(UNVERIFIED_BOOTSTRAP)
    target_id = receipt.result.get("record", {}).get("id")
    link_id = receipt.result.get("link", {}).get("id")
    if not target_id or target_id != event.target_id or not link_id or link_id != event.detail.get("link_id"):
        raise RuntimeError(UNVERIFIED_BOOTSTRAP)
    # Acceptance and disable can change eligibility while recovery waits for the account.
    if lock_link_account(db, target_id) is None:
        raise RuntimeError(UNVERIFIED_BOOTSTRAP)
    link = db.get(m.AccountLink, link_id)
    if (link is None or link.identity_id != target_id or link.department_id != event.department_id
            or link.created_by != maintenance.id or link.purpose != "invite" or link.used_at is not None):
        raise RuntimeError(UNVERIFIED_BOOTSTRAP)
    pending = db.scalar(select(m.Account).join(m.Identity, m.Identity.id == m.Account.identity_id).where(
        m.Account.identity_id == target_id, m.Account.accepted_at.is_(None), m.Identity.disabled.is_(False),
        m.Identity.issuer == LOCAL_ISSUER, m.Identity.subject == m.Account.username))
    department = db.get(m.Department, event.department_id)
    if pending is None or department is None or "admin" not in held_roles(db, target_id, department.id):
        raise RuntimeError(UNVERIFIED_BOOTSTRAP)
    if other_invite_resenders(db, department.id, target_id, lock_accounts=True):
        raise RuntimeError(OTHER_ADMIN_RECOVERY)
    return maintenance, department, pending


@contextmanager
def private_output(output, operation, recovery_hint, *, staging_prefix):
    """Keep the published file only after it is durable and commit can have started."""
    if os.name != "posix":
        raise RuntimeError(f"The {operation} operation needs a POSIX host and a private output directory")
    directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    created = None
    prepared = False

    def write_output(make_text):
        nonlocal created, prepared
        # Keep the requested name free until the private inode is known and its contents are durable.
        staging = f".{staging_prefix}-{m.uid()}"
        staged = f"{staging}/link"
        os.mkdir(staging, mode=0o700, dir_fd=directory)
        try:
            with open(staged, "x", encoding="utf-8",
                      opener=lambda name, flags: os.open(name, flags, 0o600, dir_fd=directory)) as private:
                created = os.fstat(private.fileno())
                if created.st_uid != os.geteuid() or created.st_mode & 0o077:
                    raise RuntimeError("The output filesystem did not create a private file")
                private.write(make_text() + "\n")
                private.flush()
                os.fsync(private.fileno())
            os.link(staged, output.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            if not os.path.samestat(os.stat(output.name, dir_fd=directory, follow_symlinks=False), created):
                raise RuntimeError(f"The private output file changed during {operation}")
        finally:
            with suppress(FileNotFoundError):
                os.unlink(staged, dir_fd=directory)
            os.rmdir(staging, dir_fd=directory)
        os.fsync(directory)
        prepared = True

    try:
        parent = os.fstat(directory)
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
            raise RuntimeError("Use an existing output directory accessible only to its owner")
        yield write_output
    except BaseException as exc:
        if prepared:
            raise RuntimeError(f"Could not confirm the {operation} transaction. Keep the output private. "
                               f"{recovery_hint}") from exc
        if created is not None:
            try:
                current = os.stat(output.name, dir_fd=directory, follow_symlinks=False)
                if os.path.samestat(current, created):
                    os.unlink(output.name, dir_fd=directory)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(directory)


def private_setup_link(output, operation):
    next_step = ("retry recovery to a new file" if operation == "recovery" else
                 "check whether the installation was initialized before retrying with a new file")
    return private_output(output, operation, f"If the link does not work, {next_step}.", staging_prefix="first-admin")


def grant_operator(database_url, username, reason, output):
    from apps.api.auth import allowed_departments, held_roles
    from apps.api.schema import require_current_schema
    from apps.api.services.access import require_sign_in
    from apps.api.services.independence import today
    from scripts.system_command import apply, maintenance_identity

    with private_output(output, "operator grant", "Check the account's roles before retrying with a new file.",
                        staging_prefix="operator-grant") as write_receipt:
        engine = make_engine(database_url)
        try:
            with transaction(engine, write=True) as db:
                require_current_schema(db)
                accounts = list(db.scalars(select(m.Account).where(
                    m.Account.username_normalized == username.casefold()).limit(2).with_for_update()))
                if len(accounts) != 1:
                    raise RuntimeError("No unique account matches that sign-in name")
                account, = accounts
                identity = db.get(m.Identity, account.identity_id)
                require_sign_in(identity)
                if identity.disabled or account.accepted_at is None:
                    raise RuntimeError("Use an enabled account that has accepted its invitation")
                try:
                    departments = allowed_departments(db, identity)
                except Problem as exc:
                    if exc.code != "UNPROVISIONED_IDENTITY":
                        raise
                    departments = list(db.scalars(select(m.Department.id).limit(2)))
                if len(departments) != 1:
                    raise RuntimeError("Could not determine a single department for the account")
                department = db.get(m.Department, departments[0])
                day = today(db, department.id)
                if "operator" in held_roles(db, identity.id, department.id, day=day):
                    return False
                actor = maintenance_identity(db, m, select)
                apply(db, actor, department, [{"kind": "role.grant", "target_id": identity.id, "payload": {
                    "identity_id": identity.id, "role": "operator", "starts_on": day.isoformat(), "reason": reason,
                }}], m.uid(), Settings(database_url=database_url))
                write_receipt(lambda: json.dumps({
                    "account_id": identity.id, "role": "operator", "utc": m.now().isoformat(),
                }))
        finally:
            engine.dispose()
    return True


def reissue_first_admin(settings, reason, output):
    from apps.api.auth import Actor
    from apps.api.schema import require_current_schema
    from apps.api.services.accounts import issue_link, store

    engine = None
    try:
        with private_setup_link(output, "recovery") as write_link:
            engine = make_engine(settings.database_url, settings=settings)
            with transaction(engine, write=True) as db:
                require_current_schema(db)
                maintenance, department, account = first_admin_invitation(db)
                target_id = account.identity_id
                user = store(settings).get(account.username)
                if not user or user.get("disabled") is not True or user.get("email") != account.email:
                    raise RuntimeError("The pending first administrator is missing or changed in the sign-in store")

                def replacement_link():
                    actor = Actor(maintenance.id, department.id, department.organisation_id, maintenance.display_name,
                                  frozenset(PERMISSIONS["access.system_roles"]), None, "maintenance")
                    link = issue_link(db, actor, target_id, "invite", settings)
                    db.add(m.AuditEvent(department_id=department.id, actor_id=maintenance.id, action="account.resend",
                        target_id=target_id, reason=reason, detail={"link_id": link["id"], "maintenance": True},
                        correlation_id=m.uid()))
                    db.flush()
                    return db.info.pop("one_time_link")

                write_link(replacement_link)
    finally:
        if engine is not None:
            engine.dispose()


def _audit_seeded_roles(db, department_id, actor_id, source, reason, correlation_id):
    """Record every grant in the department being initialized within its seed transaction."""
    from apps.api.services.audit_log import command_event

    db.flush()
    for binding in db.scalars(select(m.RoleBinding).where(m.RoleBinding.department_id == department_id)):
        db.add(command_event(db, "role.grant", {"record": record(binding)}, department_id=department_id,
            actor_id=actor_id, target_id=binding.id, reason=reason, correlation_id=correlation_id,
            detail={"role": binding.role, "source": source}))


def init_institution(settings, args, invite, confirmed):
    from scripts.system_command import apply, maintenance_identity

    engine = None
    try:
        with private_setup_link(args.output, "bootstrap") as write_link:
            with redirect_stdout(sys.stderr):
                check_migrations(settings.database_url, confirmed)
                migrate(settings.database_url)
            engine = make_engine(settings.database_url)
            with transaction(engine, write=True) as db:
                if db.scalar(select(func.count()).select_from(m.Organisation)):
                    raise RuntimeError("Refusing to bootstrap a nonempty installation")
                org = m.Organisation(name=args.organisation, timezone=args.timezone, week_start=args.week_start)
                db.add(org); db.flush()
                dept = m.Department(organisation_id=org.id, name=args.department,
                                    **({} if args.weekend is None else {'weekend_days': sorted(set(args.weekend))}),
                                    display_settings=new_department_display_settings(), **new_department_session_limits())
                db.add(dept); db.flush()
                from apps.api.services.event_defaults import seed_department
                seed_department(db, dept)
                from apps.api.services.leave_types import seed as seed_leave_types
                seed_leave_types(db, dept.id)
                from apps.api.services.contacts import seed as seed_contacts
                seed_contacts(db, dept.id)
                from apps.api.services.scoring_defaults import seed as seed_scoring_defaults
                seed_scoring_defaults(db, dept.id)
                actor = maintenance_identity(db, m, select)
                correlation_id = m.uid()
                [receipt] = apply(db, actor, dept, [{"kind": "account.invite", "payload": invite.model_dump(mode="json")}],
                                  correlation_id, settings)
                _audit_seeded_roles(db, dept.id, actor.id, "setup", invite.reason, correlation_id)
                db.add(m.AuditEvent(department_id=dept.id, actor_id=actor.id, action=BOOTSTRAP_AUDIT_ACTION,
                    target_id=receipt["record"]["id"], reason=invite.reason, correlation_id=correlation_id,
                    detail={"receipt_id": receipt["receipt_id"], "link_id": receipt["link"]["id"], "maintenance": True}))
                # Flush bootstrap evidence before publishing the setup file.
                db.flush()
                write_link(lambda: receipt["one_time_link"])
    finally:
        if engine is not None:
            engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["migrate", "check-migrations", "init-demo", "init-institution",
                        "reissue-first-admin", "grant-operator", "init-production-seed", "rebuild-fairness",
                        "check-rule-dates"])
    parser.add_argument("--confirm-destructive", default="", metavar="REV[,REV]",
                        help="Production: allow these exact reviewed destructive revisions to run")
    parser.add_argument("--database-url", default=secret_from_env("DATABASE_URL", "sqlite:///./var/rota.db"))
    parser.add_argument("--empty", action="store_true", help="Demo identities/people only, no operational catalogues")
    parser.add_argument("--organisation")
    parser.add_argument("--department")
    parser.add_argument("--username", help="Sign-in name for bootstrap or operator grant")
    parser.add_argument("--email", help="First administrator's email")
    parser.add_argument("--display-name", help="First administrator's display name")
    parser.add_argument("--seed-version", type=int, choices=[1])
    parser.add_argument("--reason", help="Recorded owner reason for bootstrap, recovery or operator grant")
    parser.add_argument("--output", type=Path, help="New file in a private directory for the setup link or operator receipt")
    parser.add_argument("--timezone", help="IANA timezone for bootstrap, overriding the install default")
    parser.add_argument("--week-start", type=int, choices=range(7), default=6, help="Institution calendar: Monday=0 through Sunday=6")
    parser.add_argument("--weekend", type=int, nargs="+", choices=range(7), metavar="DAY",
                        help="The department's weekend days, Monday=0 through Sunday=6 (without it: 4 5, Friday and Saturday)")
    args = parser.parse_args()
    try:
        refuse_test_flags(os.getenv("ROTA_ENV", "development"))
        if args.action in {"init-demo", "init-institution"}:
            args.timezone = new_department_timezone(args.timezone)
    except RuntimeError as exc:
        parser.error(str(exc))
    # Reject invalid bootstrap requests before any migration/database creation.
    if args.action == "init-demo" and os.getenv("ROTA_ENV") == "production":
        parser.error("Demo bootstrap is prohibited in production")
    if args.action == "init-institution":
        if not all([args.organisation, args.department, args.username, args.email, args.display_name, args.reason]):
            parser.error("Institution bootstrap requires --organisation, --department, --username, --email, --display-name and --reason")
        if args.output is None:
            parser.error("Institution bootstrap requires --output")
        try:
            invite = AccountInvite(username=args.username, email=args.email, display_name=args.display_name,
                                   roles=["admin", INSTALLATION_ADMIN_ROLE], reason=args.reason)
            settings = replace(Settings.from_env(), database_url=args.database_url)
            if not settings.identity_users_file:
                parser.error("Institution bootstrap requires a managed sign-in users file")
            settings.check()
        except ValidationError:
            parser.error("Enter a valid sign-in name, email, display name and reason for the first administrator")
        except RuntimeError as exc:
            parser.error(str(exc))
    if args.action == "grant-operator":
        if not args.username or not args.username.strip() or args.output is None:
            parser.error("Operator grant requires --username, --reason and --output")
        try:
            reason = Decision(reason=args.reason).reason
        except ValidationError:
            parser.error("Enter a valid reason for granting operator access")
        if not args.database_url.startswith("postgresql+psycopg://"):
            parser.error("Operator grant requires direct PostgreSQL database access on the host")
        try:
            granted = grant_operator(args.database_url, args.username.strip(), reason, args.output)
        except (Problem, RuntimeError) as exc:
            parser.error(str(exc))
        except FileExistsError:
            parser.error("Operator grant needs a new receipt file")
        except OSError:
            parser.error("Could not write the private operator receipt. Check the output directory and try again")
        except (SQLAlchemyError, ValueError):
            parser.error("Operator grant could not use the installation database. Check its configuration and availability")
        print("Operator access granted. Private receipt written." if granted else "Account already holds the operator role.")
        return
    if os.getenv("ROTA_ENV") == "production" and not args.database_url.startswith("postgresql+psycopg://"):
        parser.error("Production migration/bootstrap requires an explicit PostgreSQL psycopg URL")
    if args.action == "check-rule-dates":
        check_rule_dates(args.database_url)
        return
    if args.action == "reissue-first-admin":
        if args.output is None:
            parser.error("First administrator recovery requires --output and --reason")
        try:
            decision = Decision(reason=args.reason)
            settings = replace(Settings.from_env(), database_url=args.database_url)
            if not settings.identity_users_file:
                parser.error("First administrator recovery requires a managed sign-in users file")
            settings.check()
        except ValidationError:
            parser.error("Enter a valid reason for replacing the first administrator invitation")
        reissue_first_admin(settings, decision.reason, args.output)
        return
    if args.action == "init-production-seed":
        if args.seed_version is None or not args.reason:
            parser.error("Initial seed requires --seed-version 1 and --reason; it never runs automatically")
        from scripts.initial_seed import load
        engine = make_engine(args.database_url)
        try:
            print(json.dumps(load(engine, Settings(environment=os.getenv("ROTA_ENV", "production"), database_url=args.database_url),
                                  args.seed_version, args.reason), sort_keys=True))
        finally:
            engine.dispose()
        return
    confirmed = {r for r in args.confirm_destructive.split(",") if r}
    if args.action == "init-institution":
        init_institution(settings, args, invite, confirmed)
        print(args.output)
        return
    check_migrations(args.database_url, confirmed)
    if args.action == "check-migrations":
        return
    migrate(args.database_url)
    if args.action == "migrate":
        print("Migrations are at head. No data was seeded.")
        return
    engine = make_engine(args.database_url)
    try:
        if args.action == "rebuild-fairness":
            # Backfill (or repair) the fairness ledger from every current publication; safe to repeat.
            from apps.api.services.fairness import backfill
            with transaction(engine, write=True) as db:
                print(json.dumps(backfill(db, args.department)))
            return
        if args.action == "init-demo":
            if os.getenv("ROTA_ENV") == "production":
                raise RuntimeError("Demo bootstrap is prohibited in production")
            from scripts.system_command import maintenance_identity

            with transaction(engine, write=True) as db:
                values = demo_data(db, empty=args.empty, timezone=args.timezone)
                db.add(m.RoleBinding(identity_id=values["identities"]["admin"], department_id=values["department_id"],
                                     role=INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
                actor = maintenance_identity(db, m, select)
                _audit_seeded_roles(db, values["department_id"], actor.id, "demo", "Initialize demo roles", m.uid())
            directory = ROOT / ".run"
            directory.mkdir(exist_ok=True)
            path = directory / "demo-credentials.json"
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
                json.dump({"warning": "Local fictional demonstration only", "accounts": values["credentials"]}, handle, indent=2)
            print(f"Fictional demo initialized. Generated credentials: {path}\nNo credentials are committed or included in deliverable archives.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
