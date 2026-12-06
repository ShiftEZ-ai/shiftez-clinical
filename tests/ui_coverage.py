"""Optional, per-node browser evidence. No field values, addresses or request bodies."""
import hashlib
import json
from functools import cache
from pathlib import Path
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from packages.contracts.schemas import ROLE_NAMES


INIT = Path(__file__).with_suffix('.js')
DESKTOP_WIDTH, PHONE_WIDTH = 1440, 390


class UICoverage:
    def __init__(self, folder, nodeid):
        self.folder = Path(folder)
        self.nodeid = nodeid
        self.rows = {kind: {} for kind in ('inventory', 'actions', 'visits')}
        self.roles = {}
        self.awaiting_account = {}

    def add(self, kind, row):
        self.rows[kind][json.dumps(row, sort_keys=True)] = row

    def account_read(self, request):
        if urlsplit(request.url).path != '/api/me':
            return
        try:
            frame = request.frame
            page = frame.page
            if frame != page.main_frame:
                return
            reply = request.response()
            account = reply.json() if reply and reply.ok else None
        except (PlaywrightError, ValueError):
            return  # An interrupted read or non-account response cannot establish the role.
        if not isinstance(account, dict) or not isinstance(account.get('roles'), list):
            return
        roles = sorted(role for role in ROLE_NAMES if role in account['roles'])
        # The seeded Admin has all department roles. Other combinations stay distinct.
        role = 'admin' if 'admin' in roles else '+'.join(roles)
        self.roles[page] = role
        rows = self.awaiting_account.pop(page, [])
        if role:
            for kind, row in rows:
                self.add(kind, {**row, 'role': role})

    def record(self, source, rows):
        frame, page = source['frame'], source['page']
        if frame != page.main_frame:
            return
        for kind, row in rows:
            role = 'signed-out' if row['page'] == 'sign-in' else self.roles.get(page)
            if role is None:
                self.awaiting_account.setdefault(page, []).append((kind, row))
            elif role:
                self.add(kind, {**row, 'role': role})

    def write(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        filename = hashlib.sha256(self.nodeid.encode()).hexdigest() + '.json'
        rows = {kind: list(entries.values()) for kind, entries in self.rows.items()}
        (self.folder / filename).write_text(json.dumps({'node': self.nodeid, **rows}), encoding='utf-8')


@cache
def init_script(record):
    source = (INIT.parents[1] / 'apps/web/src/dom.ts').read_text(encoding='utf-8')
    phone_query = re.search(r"const phoneMedia=[^}]*?matchMedia\('([^']+)'\)", source)
    assert phone_query, 'Read the client phone breakpoint from dom.ts'
    options = {'record': record, 'phoneQuery': phone_query[1], 'desktopWidth': DESKTOP_WIDTH, 'phoneWidth': PHONE_WIDTH}
    return f"({INIT.read_text(encoding='utf-8')})({json.dumps(options)})"


def install(context, coverage=None):
    if coverage is not None:
        # Reading a completed Playwright response leaves the page's fetch and response stream alone.
        context.on('requestfinished', coverage.account_read)
        context.expose_binding('__recordUiCoverage', coverage.record)
    context.add_init_script(init_script(coverage is not None))
