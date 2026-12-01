"""Read spreadsheet leave and check proposed additions without changing availability."""
from collections import defaultdict
from pathlib import PurePath
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import department_person, require_role
from apps.api.errors import Problem, require
from packages.domain.leave_types import matching_type
from packages.domain.time import aware, overlaps

from . import availability, leave_types
from .leave_disclosure import display
from .score_check_parser import (
    EmptySpreadsheet, ScoreCheckParseError, SPREADSHEET_EXTENSIONS,
    day_grid_ranges, prepare_score_check_file, spreadsheet_days, spreadsheet_table,
)


def read_file(data, filename, sheet=None, person_column=None):
    suffix = PurePath(filename).suffix.casefold()
    require(suffix in SPREADSHEET_EXTENSIONS, 'LEAVE_FILE_FORMAT', 'Choose a .csv, .tsv or .xlsx file.', 400)
    try:
        prepared = prepare_score_check_file(data, filename)
    except EmptySpreadsheet as error:
        raise Problem(400, 'LEAVE_FILE_HEADER', 'This file has no header row.') from error
    except ScoreCheckParseError as error:
        message = 'This workbook could not be read.' if suffix == '.xlsx' else str(error)
        raise Problem(400, 'LEAVE_FILE_INVALID', message) from error
    sheets = list(prepared.sheets)
    selected = sheet if sheet is not None else sheets[0]
    require(selected in prepared.sheets, 'LEAVE_FILE_SHEET', 'Choose a worksheet from this file.')
    header, rows = spreadsheet_table(prepared, selected)
    days = spreadsheet_days(header)
    reply = {'sheets': sheets, 'sheet': selected, 'header': header, 'rows': rows, 'date_columns': sorted(days)}
    if not header:
        reply['findings'] = ['This file has no header row.']
    elif person_column is not None:
        require(0 <= person_column < len(header), 'LEAVE_FILE_PERSON', 'Choose the column that names the person.')
        require(days.keys() - {person_column}, 'LEAVE_FILE_DATES',
                'No column header reads as a date. Put a date over each day column.')
        ranges, codes, findings = day_grid_ranges(header, rows, person_column)
        reply.update(rows=ranges, codes=codes, findings=findings)
    return reply


def findings(db, actor, items, *, list_overlaps=True):
    """Find exact duplicates and prior retractions using one department-scoped read."""
    require_role(actor, 'coordinator')
    if not items:
        return []
    person_ids = {item.person_id for item in items}
    people = set(db.scalars(select(m.Person.id).where(m.Person.id.in_(person_ids),
        department_person(actor.organisation_id, actor.department_id))))
    types = leave_types.catalogue(db, actor.department_id)
    type_by_id = {row['id']: row for row in types}
    starts, ends = min(item.start for item in items), max(item.end for item in items)
    A = m.Availability
    rows = db.execute(select(A.id, A.revision, A.person_id, A.start, A.end, A.leave_type_id, A.leave_type,
        A.retracted, availability._decision_time('availability').label('retracted_at')).where(
        A.department_id == actor.department_id, A.person_id.in_(people), A.kind.in_(leave_types.LEAVE_KINDS),
        A.start < ends, A.end > starts, availability.visible_record_clause()).order_by(A.start, A.id))
    exact, previous, active = set(), {}, defaultdict(list)
    legacy_types = {}
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)
    show_type = db.get(m.Department, actor.department_id).leave_reason_display != 'none'
    for row in rows:
        type_id = row.leave_type_id
        if type_id is None:
            if row.leave_type not in legacy_types:
                matched = matching_type(row.leave_type, types)
                legacy_types[row.leave_type] = matched['id'] if matched else None
            type_id = legacy_types[row.leave_type]
        start, end = aware(row.start), aware(row.end)
        key = (row.person_id, type_id, start, end)
        if row.retracted:
            when = aware(row.retracted_at) if row.retracted_at is not None else None
            old = previous.get(key)
            if old is None or when is not None and (old[0] is None or when > old[0]):
                previous[key] = (when, f'{row.id}:{row.revision}')
        else:
            exact.add(key)
            if list_overlaps:
                active[row.person_id].append((start, end, type_id))

    result = []
    for item in items:
        key = (item.person_id, item.leave_type_id, item.start, item.end)
        kind = type_by_id.get(item.leave_type_id)
        if item.person_id not in people:
            result.append({'problem': 'No person with this name or number.'})
        elif not kind or not kind['active']:
            result.append({'problem': 'No leave type named like this.'})
        elif key in exact:
            result.append({'duplicate': True})
        else:
            item_result = {}
            if key in previous:
                when, token = previous[key]
                item_result['retraction'] = {'token': token, 'date': when.astimezone(zone).date().isoformat() if when else None}
            if list_overlaps:
                item_result['overlaps'] = [display('type',
                    type_by_id.get(type_id, {}).get('name', 'Leave') if show_type else 'Leave', start, end, '', zone)
                    for start, end, type_id in active[item.person_id]
                    if type_id != item.leave_type_id and overlaps(start, end, item.start, item.end)]
            result.append(item_result)
            exact.add(key)
    return result
