"""Staff overtime offers: request lifecycle effects, using the scheduling resolver."""
from copy import deepcopy
from datetime import date, timedelta
from itertools import groupby
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, select, true

from packages.contracts import schemas as s
from packages.domain.fairness import OVERTIME_LOOKBACK, local_day, overtime_service_sets
from packages.domain.generation import overtime_duties, overtime_scope_choices
from packages.domain.rule_lines import overtime_offer_context, resolved_overtime_offers
from packages.domain.time import aware, local_midnight, local_stamp
from packages.domain.validation import person_active_for_interval
from apps.api import models as m
from apps.api.auth import person_access, require_role
from apps.api.errors import require
from apps.api.serialization import json_array_rows, record
from .common import history_many


def days(value):
    if value.dates:
        return sorted(value.dates)
    return [value.starts_on + timedelta(days=n) for n in range((value.ends_on - value.starts_on).days)
            if (value.starts_on + timedelta(days=n)).weekday() in value.weekdays]


def _value(row):
    return s.OvertimeAvailabilityInput.model_validate({
        **{k: v for k, v in row.overtime.items() if k in s.OvertimeAvailabilityInput.model_fields},
        "person_id": row.person_id, "kind": row.kind, "note": row.private_reason})


def _context(db, actor, person_id, starts_on, ends_on):
    from .policies import people_data
    data, _, _ = people_data(db, actor, starts_on, last=ends_on)
    if person_id not in data["people"]:
        return data
    data["policies"] = [record(p) for p in db.scalars(select(m.Policy).where(
        m.Policy.department_id == actor.department_id)) if not p.definition.get("workspace_id")]
    for key, cls in (("services", m.Service), ("location_types", m.LocationType),
                     ("locations", m.Location), ("assignment_types", m.AssignmentType)):
        data[key] = {r.id: record(r) for r in db.scalars(select(cls).where(cls.department_id == actor.department_id))}
    data["types"] = data["assignment_types"]
    data["_overtime_observations"] = overtime_observations(db, actor.department_id, data, starts_on, ends_on)
    data["_overtime_service_sets"] = overtime_service_sets(data, actor.department_id, starts_on, ends_on)
    data["_overtime_resolved"] = overtime_offer_context(data)
    return data


def overtime_observations(db, department_id, data, starts_on, ends_on):
    """Freeze only distinct shared or service-free combinations by local day, never another rota's shifts."""
    zone = data["organisation"]["timezone"]
    # ponytail: scan one year before the request. Aggregate sets in SQL if this outgrows the read budget.
    duties = (select(m.Shift.id, m.Shift.start, m.ShiftService.service_id)
            .join(m.Workspace, m.Workspace.id == m.Shift.workspace_id)
            .outerjoin(m.ShiftService, m.ShiftService.shift_id == m.Shift.id)
            .where(m.Workspace.department_id == department_id, m.Shift.cancelled.is_(False),
                   m.Shift.start >= local_midnight(starts_on - OVERTIME_LOOKBACK, zone),
                   m.Shift.start < local_midnight(ends_on, zone))
            .order_by(m.Shift.id, m.ShiftService.service_id))
    observations = set()
    services = {sid for sid, row in data["services"].items() if row["department_id"] == department_id}
    for (_, start), rows in groupby(db.execute(duties.execution_options(yield_per=1000)), lambda row: row[:2]):
        ids = tuple(sid for _, _, sid in rows if sid in services)
        if len(ids) != 1:
            observations.add((local_day(start, zone).isoformat(), ids))
    return [[day, list(ids)] for day, ids in sorted(observations)]


def _clock(day, clock, zone):
    return local_stamp(day, clock, zone)


def _narrow_where(where, value):
    leaves = ([{"field": "service_ids", "op": "any", "values": [value.service_id]}] if value.service_id else [])
    leaves += ([{"field": "assignment_type_ids", "op": "any", "values": [value.assignment_type_id]}]
               if value.assignment_type_id else [])
    return {"match": "all", "conditions": ([where] if where else []) + leaves} if leaves else where


def _selected_scope(data, value, policy, start, end, choices, allowed=None):
    services, types, _ = choices
    candidates = {"services": {sid for ids in services for sid in ids}, "assignment_types": set(types)}
    prepared = data["_overtime_resolved"]
    found = False
    for duty in overtime_duties(prepared, policy, value.person_id, aware(start), aware(end), choices, allowed=allowed):
        if allowed is None:
            return True
        found = True
        allowed["services"].update(duty["service_ids"])
        allowed["assignment_types"].add(duty["assignment_type_id"])
        if all(ids <= allowed[key] for key, ids in candidates.items()):
            break
    return found


def offers(db, actor, value, *, validate=True, cache=None, allowed=None):
    person_access(db, actor, value.person_id)
    require(actor.permits("coordinator") or actor.person_id == value.person_id,
            "FORBIDDEN", "Staff may offer overtime only for themselves", 403)
    key = value.person_id, value.starts_on, value.ends_on
    if cache is None:
        data = _context(db, actor, *key)
    else:
        if key not in cache:
            cache[key] = _context(db, actor, *key)
        data = cache[key]
    if value.person_id not in data["people"]:
        require(not validate, "OVERTIME_NOT_ELIGIBLE", "Choose an active department member eligible for overtime", 400)
        return []
    for key, selected in (("services", value.service_id), ("assignment_types", value.assignment_type_id)):
        require(selected is None or selected in data[key], "OVERTIME_SCOPE_NOT_ELIGIBLE",
                "Choose a clinic or duty type within this person's overtime eligibility", 400)
    result = []
    zone = data["organisation"]["timezone"]
    requested_days = days(value)
    if not requested_days:
        return result
    first = requested_days[0]
    prepared = data["_overtime_resolved"]
    initial = resolved_overtime_offers(data, value.person_id,
        _clock(first, value.start_time, zone), _clock(first, value.end_time, zone), prepared=prepared)
    choices = data.setdefault("_overtime_scope_choices", {})
    for day in requested_days:
        a, b = _clock(day, value.start_time, zone), _clock(day, value.end_time, zone)
        candidates = []
        if person_active_for_interval(data, value.person_id, a, b):
            candidates = initial if day == first else resolved_overtime_offers(data, value.person_id, a, b, prepared=prepared)
        found = []
        services = data["_overtime_service_sets"][day]
        for policy in candidates:
            scope = policy["definition"]["scope"]
            key = value.service_id, value.assignment_type_id, id(scope), id(services)
            if key not in choices:
                choices[key] = overtime_scope_choices(data, scope, services, value.service_id, value.assignment_type_id)
            for start, end in policy["_overtime_windows"]:
                if not _selected_scope(data, value, policy, start, end, choices[key], allowed):
                    continue
                tz = ZoneInfo(zone)
                found.append((policy, start.astimezone(tz), end.astimezone(tz)))
        if validate:
            require(bool(found), "OVERTIME_SCOPE_NOT_ELIGIBLE" if candidates and (value.service_id or value.assignment_type_id)
                    else "OVERTIME_NOT_ELIGIBLE",
                    f"Overtime is not available on {day.day} {day:%b %Y} at the selected times. Choose another date or time.", 400)
        result.extend(found)
    return result


def eligibility(db, actor, starts_on, ends_on, person_id=None):
    require_role(actor, "staff", "coordinator")
    person_id = person_id or actor.person_id
    require(person_id is not None, "PERSON_REQUIRED", "Link your account to a person before offering overtime")
    value = s.OvertimeAvailabilityInput(person_id=person_id, starts_on=starts_on, ends_on=ends_on, weekdays=list(range(7)))
    allowed = {"services": set(), "assignment_types": set()}
    cache = {}
    matches = offers(db, actor, value, validate=False, cache=cache, allowed=allowed)
    data = cache[person_id, starts_on, ends_on]
    choices = {key: sorted(
        ({"id": id_, "name": data[key][id_]["name"]} for id_ in ids), key=lambda row: (row["name"], row["id"]))
        for key, ids in allowed.items()}
    return {"person_id": person_id, "eligible": bool(matches), "choices": choices, "offers": [
        {"policy_id": policy["id"], "line_id": policy.get("template_line", {}).get("id"),
         "starts_on": a.date().isoformat(), "ends_on": (a.date() + timedelta(days=1)).isoformat(),
         "start_time": a.strftime("%H:%M"), "end_time": "24:00" if b.date() > a.date() else b.strftime("%H:%M"),
         "where": policy["_overtime_line"].get("where"),
         "volunteer_required": policy["definition"]["rule"].get("volunteer_required", False),
         "required_policy_ids": policy["definition"]["rule"].get("required_policy_ids", [])}
        for policy, a, b in matches]}


def create(db, actor, value):
    offers(db, actor, value)
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    return m.RequestRecord(department_id=actor.department_id, person_id=value.person_id, kind=value.kind,
        start=local_midnight(value.starts_on, zone), end=local_midnight(value.ends_on, zone),
        private_reason=value.note, counts_as_unavailable=False, created_by=actor.identity_id,
        overtime=value.model_dump(mode="json", exclude={"person_id", "kind", "note"}))


def offer_labels(db, department_id, items):
    """Name each offer's clinic and duty type from the row it references, whatever its dates or state now.

    The names come from the department's own rows, so a later change to the person's lines, or a clinic or duty type
    that has since ended, never loses what the offer named. Items gain copies; the request's stored payload is unchanged.
    """
    offers = [item for item in items if item.get("kind") == "overtime_availability" and item.get("overtime")]
    names = {}
    for key, cls in (("service_id", m.Service), ("assignment_type_id", m.AssignmentType)):
        ids = {item["overtime"][key] for item in offers if item["overtime"].get(key)}
        names[key] = dict(db.execute(select(cls.id, cls.name).where(
            cls.department_id == department_id, cls.id.in_(ids))).all()) if ids else {}
    for item in offers:
        overtime = item["overtime"]
        item["overtime"] = {**overtime, "service_name": names["service_id"].get(overtime.get("service_id")),
                            "assignment_type_name": names["assignment_type_id"].get(overtime.get("assignment_type_id"))}
    return items


def approve(db, actor, row, reason, *, cache=None):
    value = _value(row)
    facts = []
    groups = {}
    for policy, start, end in offers(db, actor, value, cache=cache):
        source = {"policy_id": policy["id"], "line_id": policy.get("template_line", {}).get("id"),
                  "line_index": policy.get("template_line", {}).get("line")}
        clocks = start.strftime("%H:%M"), "24:00" if end.date() > start.date() else end.strftime("%H:%M")
        key = (*source.values(), *clocks)
        if key not in groups:
            groups[key] = (policy, source, clocks, set())
        groups[key][3].add(start.date())
    for policy, source, clocks, offered in groups.values():
        first, last = min(offered), max(offered) + timedelta(days=1)
        weekdays = sorted({day.weekday() for day in offered})
        line = deepcopy(policy["_overtime_line"])
        line.update(id=m.uid(), who=None, where=_narrow_where(line.get("where"), value),
                    starts_on=first.isoformat(), ends_on=last.isoformat(),
                    weekdays=weekdays, start_time=clocks[0], end_time=clocks[1],
                    numbers={"apply": {"level": policy["definition"].get("strength", "medium")}},
                    settings={"allocation_overtime": {k: v for k, v in policy["definition"]["rule"].items() if k != "kind"}},
                    source_bindings={})
        line["settings"]["allocation_overtime"]["volunteer_required"] = False
        data = {"catalogue_id": "overtime_offers", "catalogue_version": 1,
                "line": s.RuleLine.model_validate(line).model_dump(mode="json"), "offer_source": source}
        # Irregular dates must not grant the gaps that a range plus weekdays would include.
        if any(first + timedelta(days=n) not in offered
               for n in range((last - first).days) if (first.weekday() + n) % 7 in weekdays):
            data["offer_dates"] = sorted(day.isoformat() for day in offered)
        fact = m.SchedulingFact(department_id=actor.department_id, kind="overtime_offer", person_id=row.person_id,
            request_id=row.id, status="active", on=True, starts_on=first, ends_on=last,
            proposed_by=row.created_by, approved_by=actor.identity_id, approved_at=m.now(), reason=reason,
            data=data)
        db.add(fact)
        facts.append(fact)
    history_many(db, actor, [("scheduling_fact", fact, reason) for fact in facts])
    return len(facts)


def locked(db, actor, row):
    value = _value(row)
    offered = days(value)
    rotas = db.execute(select(m.Workspace.starts_on, m.Workspace.ends_on).where(
        m.Workspace.department_id == actor.department_id, m.Workspace.submitted_at.is_not(None),
        m.Workspace.starts_on < value.ends_on, m.Workspace.ends_on > value.starts_on)).all()
    if any(a <= day < b for a, b in rotas for day in offered):
        return True
    # Reopening clears submitted_at. The original submission receipt retains its exact submitted date range.
    result = m.CommandReceipt.result["workspace"]
    historic = db.execute(select(result["starts_on"].as_string(), result["ends_on"].as_string()).where(
        m.CommandReceipt.department_id == actor.department_id, m.CommandReceipt.command_kind == "workspace.submit",
        result["starts_on"].as_string() < value.ends_on.isoformat(),
        result["ends_on"].as_string() > value.starts_on.isoformat())).all()
    return any(a <= day.isoformat() < b for a, b in historic for day in offered)


def require_unlocked(db, actor, row):
    require(not locked(db, actor, row), "OVERTIME_ROTA_SUBMITTED",
            "This overtime offer cannot be withdrawn or undone after a rota covering its dates has been submitted", 409)


def _request_facts(db, actor, request_id):
    rows = dict.fromkeys([*db.scalars(select(m.SchedulingFact).where(m.SchedulingFact.request_id == request_id)),
                          *(fact for fact in [*db.new, *db.dirty] if isinstance(fact, m.SchedulingFact))])
    return [fact for fact in rows if fact not in db.deleted and fact.department_id == actor.department_id
            and fact.request_id == request_id]


def offer_reader_reason(db, actor):
    """Project the retirement and the retained approval without changing the operative offer."""
    from .audit_log import AMBIGUOUS_DECISION_REASON, REQUEST_WITHDRAWAL_REASON, can_read_withdrawal, shared_overtime_fact

    fact, history, request = m.SchedulingFact, m.DefinitionHistory, m.RequestRecord
    withdrawn = json_array_rows(db, request.overtime['withdrawn_facts'], 'withdrawn_offer_ids', strings=True)
    reason = case((can_read_withdrawal(actor, request, history.actor_id), history.reason), else_=REQUEST_WITHDRAWAL_REASON)
    retired = (select(reason).select_from(request).join(withdrawn, true())
        .join(history, and_(history.object_id == fact.id, history.department_id == fact.department_id,
            history.object_revision == fact.revision, history.kind == 'scheduling_fact'))
        .where(request.id == fact.request_id, request.department_id == fact.department_id, request.person_id == fact.person_id,
               request.status == 'withdrawn', withdrawn.c.value == fact.id,
               history.snapshot['status'].as_string() == 'retired').correlate(fact).scalar_subquery())
    return case((and_(fact.kind == 'overtime_offer', fact.request_id.is_not(None)),
        func.coalesce(case((fact.status == 'retired', retired)),
            case((shared_overtime_fact(db, fact), AMBIGUOUS_DECISION_REASON)), fact.reason)), else_=fact.reason)


def project_offer_reasons(db, actor, rows):
    offers = {row['id']: row for row in rows if row['kind'] == 'overtime_offer' and row.get('request_id')}
    if offers:
        for ident, wording in db.execute(select(m.SchedulingFact.id, offer_reader_reason(db, actor)).where(
                m.SchedulingFact.department_id == actor.department_id, m.SchedulingFact.id.in_(offers))):
            offers[ident]['reason'] = wording


def retire(db, actor, row, reason):
    facts = [fact for fact in _request_facts(db, actor, row.id) if fact.status == "active"]
    for fact in facts:
        fact.status = "retired"
        fact.revision += 1
    history_many(db, actor, [("scheduling_fact", fact, reason) for fact in facts])
    return [fact.id for fact in facts]


def restore(db, actor, row, reason):
    # Restore precisely the facts this withdrawal retired, never an earlier undone approval.
    facts = [fact for fact in _request_facts(db, actor, row.id) if fact.id in row.overtime.get("withdrawn_facts", [])]
    for fact in facts:
        require(fact.status == "retired", "STALE_REVISION", "The overtime offer changed after withdrawal", 409)
        fact.status = "active"
        fact.revision += 1
    history_many(db, actor, [("scheduling_fact", fact, reason) for fact in facts])
    return len(facts)
