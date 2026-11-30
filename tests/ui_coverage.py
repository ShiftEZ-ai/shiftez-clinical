"""Optional, per-node browser evidence. No field values, addresses or request bodies."""
import hashlib
import json
from pathlib import Path

from packages.contracts.schemas import ROLE_NAMES


INIT = Path(__file__).with_suffix('.js')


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


def install(context, coverage=None):
    if coverage is not None:
        context.expose_binding('__recordUiCoverage', coverage.record)
    context.add_init_script(f"({INIT.read_text(encoding='utf-8')})({{record:{json.dumps(coverage is not None)}}})")
