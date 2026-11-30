"""Optional, per-node browser evidence. No field values, addresses or request bodies."""
import hashlib
import json
from functools import cache
from pathlib import Path
import re

from packages.contracts.schemas import ROLE_NAMES


INIT = Path(__file__).with_suffix('.js')
DESKTOP_WIDTH, PHONE_WIDTH = 1440, 390


class UICoverage:
    def __init__(self, folder, nodeid):
        self.folder = Path(folder)
        self.nodeid = nodeid
        self.rows = {kind: {} for kind in ('inventory', 'actions', 'visits')}

    def add(self, kind, row):
        self.rows[kind][json.dumps(row, sort_keys=True)] = row

    def record(self, source, kind, row):
        if source['frame'] != source['page'].main_frame:
            return
        roles = sorted(set(row.pop('roles')) & set(ROLE_NAMES))
        # The seeded Admin has all department roles. Other combinations stay distinct.
        row['role'] = 'admin' if 'admin' in roles else '+'.join(roles) or 'signed-out'
        if row['page'] == 'sign-in':
            row['role'] = 'signed-out'
        elif not roles:
            return  # Do not attribute a loaded page to a role before the account read arrives.
        self.add(kind, row)

    def write(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        filename = hashlib.sha256(self.nodeid.encode()).hexdigest() + '.json'
        rows = {kind: list(entries.values()) for kind, entries in self.rows.items()}
        (self.folder / filename).write_text(json.dumps({'node': self.nodeid, **rows}), encoding='utf-8')


@cache
def init_script(record):
    source = (INIT.parents[1] / 'apps/web/src/dom.ts').read_text(encoding='utf-8')
    phone_query = re.search(r"const phoneMedia=.*?matchMedia\('([^']+)'\)", source)
    assert phone_query, 'Read the client phone breakpoint from dom.ts'
    options = {'record': record, 'phoneQuery': phone_query[1], 'desktopWidth': DESKTOP_WIDTH, 'phoneWidth': PHONE_WIDTH}
    return f"({INIT.read_text(encoding='utf-8')})({json.dumps(options)})"


def install(context, coverage=None):
    if coverage is not None:
        context.expose_binding('__recordUiCoverage', coverage.record)
    context.add_init_script(init_script(coverage is not None))
