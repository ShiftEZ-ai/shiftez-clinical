"""The same scheduled duties and presence intervals in each tabular view."""
import csv
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO, TextIOWrapper
from itertools import chain
import re
from string import ascii_uppercase
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from packages.contracts.schemas import ScheduleExportGrouping
from .participation import presence_intervals
from .recurrence import inactive
from .reports import safe_cell
from .time import aware


CSV_MEDIA = "text/csv"
XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHEETS: dict[ScheduleExportGrouping, str] = {"day": "By day", "person": "By person", "service": "By service"}
COLUMNS = ("Date", "Session ID", "Duty", "Location", "Services", "Status", "Session start", "Session end",
           "Person", "Role", "Reserved start", "Reserved end", "Presence start", "Presence end", "Presence interval")

# Open Packaging Conventions and SpreadsheetML namespaces.
_OPC = "http://schemas.openxmlformats.org/package/2006/"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PART_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml."
_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_XSTRING_ESCAPE = re.compile(r"_(?=x[0-9a-fA-F]{4}_)")


@dataclass(frozen=True, slots=True)
class ScheduleExportRow:
    session_start: datetime
    person_key: tuple[str, str]
    service_key: tuple[tuple[str, str], ...]
    cells: tuple[str | int, ...]


def presence_rows(shifts, people, locations, services, timezone, person_id=None):
    """Preserve each reservation and its explicit presence, without multiplying by service."""
    zone = ZoneInfo(timezone)

    def stamp(value):
        return aware(value).astimezone(zone).isoformat()

    for shift in shifts:
        start = aware(shift["start"])
        service_key = tuple(sorted((services[sid].casefold(), sid) for sid in set(shift["service_ids"]) if sid in services))
        service_names = " | ".join(services[sid] for _, sid in service_key)
        participants = shift["participants"] if not inactive(shift) else []
        status = ("Cancelled" if shift.get("cancelled") else "Closed" if shift.get("closed")
                  else "Scheduled" if participants else "Unassigned")
        session_cells = (start.astimezone(zone).date().isoformat(), shift["id"], shift["type_snapshot"]["name"],
                         locations.get(shift["location_id"], ""), service_names, status,
                         stamp(start), stamp(shift["end"]))
        if not participants and person_id is None:
            yield ScheduleExportRow(start, ("", ""), service_key, (*session_cells, "", "", "", "", "", "", ""))
        for participant in participants:
            pid = participant["person_id"]
            if person_id is not None and person_id != pid:
                continue
            name = people.get(pid, "Former staff")
            reservation = (name, participant.get("participation") or "staff", stamp(participant["start"]),
                           stamp(participant["end"]))
            for index, (first, last) in enumerate(presence_intervals(participant, cache_result=False), 1):
                yield ScheduleExportRow(start, (name.casefold(), pid), service_key,
                                        (*session_cells, *reservation, stamp(first), stamp(last), index))


def grouped_rows(rows, grouping: ScheduleExportGrouping):
    def day(row):
        return row.session_start, row.cells[1], row.person_key, row.cells[-1]

    key = {
        "day": day,
        "person": lambda row: (not row.person_key[1], row.person_key, day(row)),
        "service": lambda row: (not row.service_key, row.service_key, day(row)),
    }[grouping]
    return chain((COLUMNS,), (row.cells for row in sorted(rows, key=key)))


def schedule_csv(rows, grouping: ScheduleExportGrouping):
    output = BytesIO()
    with TextIOWrapper(output, encoding="utf-8-sig", newline="") as text:
        writer = csv.writer(text, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
        for cells in grouped_rows(rows, grouping):
            writer.writerow(safe_cell(cell) for cell in cells)
        text.flush()
        return output.getvalue()


def _cell(column, index, value):
    address = f'{column}{index}'
    if isinstance(value, int):
        return f'<c r="{address}"><v>{value}</v></c>'
    # Inline strings cannot become formulas, hyperlinks or external references.
    value = _XSTRING_ESCAPE.sub('_x005F_', _INVALID_XML.sub('\ufffd', value))
    value = escape(value, {'\r': '&#13;'})
    return f'<c r="{address}" t="inlineStr"><is><t xml:space="preserve">{value}</t></is></c>'


def schedule_xlsx(rows):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as workbook:
        parts = [(i, key, name, f"worksheets/sheet{i}.xml") for i, (key, name) in enumerate(SHEETS.items(), 1)]
        types = ''.join(f'<Override PartName="/xl/{path}" ContentType="{_PART_TYPE}worksheet+xml"/>'
                        for _, _, _, path in parts)
        workbook.writestr("[Content_Types].xml", f'<Types xmlns="{_OPC}content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_PART_TYPE}sheet.main+xml"/>{types}</Types>')
        workbook.writestr("_rels/.rels", f'<Relationships xmlns="{_OPC}relationships">'
            f'<Relationship Id="rId1" Type="{_OFFICE_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        names = ''.join(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i, _, name, _ in parts)
        workbook.writestr("xl/workbook.xml",
            f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_OFFICE_REL}"><sheets>{names}</sheets></workbook>')
        links = ''.join(f'<Relationship Id="rId{i}" Type="{_OFFICE_REL}/worksheet" Target="{path}"/>'
                        for i, _, _, path in parts)
        workbook.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{_OPC}relationships">{links}</Relationships>')
        for _, grouping, _, path in parts:
            with workbook.open(f"xl/{path}", "w") as sheet:
                sheet.write(f'<worksheet xmlns="{_SHEET_NS}"><sheetData>'.encode())
                for index, values in enumerate(grouped_rows(rows, grouping), 1):
                    cells = ''.join(_cell(col, index, value) for col, value in zip(ascii_uppercase, values))
                    sheet.write(f'<row r="{index}">{cells}</row>'.encode())
                sheet.write(b"</sheetData></worksheet>")
    return output.getvalue()
