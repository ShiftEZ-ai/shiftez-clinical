"""The copy of a rota that an edit keeps for Undo (``ChangeSet.before_snapshot``), in the forms it may be stored in.

Without ``_form`` it is the rota's content as it was. With ``FORM`` it holds each duty type and series of its sessions
once, under ``_shared``, and a session names them by position; it stays complete in itself. Everything else is the same
in both, so a query may read ``workspace`` and the marks beside it (``_undo_of``, ``_edit_action``) without asking.
"""
import json

from packages.contracts import schemas

from .errors import require

FORM = 'shared-parts-1'
SHARED_PARTS = ('type_snapshot', 'series_snapshot')
MARKS = ('_form', '_shared')


def stored(content):
    """The form to store a rota's content in. Parts are the same only if their JSON text is: 1, 1.0 and true differ."""
    if not schemas.UNDO_SHARED_PARTS_WRITES:
        return content
    shared, positions = {key: [] for key in SHARED_PARTS}, {key: {} for key in SHARED_PARTS}

    def position(key, part):
        text = json.dumps(part)
        if text not in positions[key]:
            positions[key][text] = len(shared[key])
            shared[key].append(part)
        return positions[key][text]

    return {**content, '_form': FORM, '_shared': shared,
            'shifts': [{key: position(key, value) if key in shared else value for key, value in row.items()}
                       for row in content['shifts']]}


def content(copy):
    """The rota's content in a stored copy, equal in every value and in its order whichever form it has.

    A form this version does not know, or a copy that does not fit its form, is refused: nothing is put back from a guess."""
    if not any(mark in copy for mark in MARKS):
        return copy
    shared, rows = copy.get('_shared'), copy.get('shifts')
    require(copy.get('_form') == FORM and isinstance(rows, list) and isinstance(shared, dict)
            and shared.keys() == set(SHARED_PARTS)
            and all(isinstance(parts, list) for parts in shared.values())
            and all(isinstance(row, dict) for row in rows)
            and all(type(row[key]) is int and 0 <= row[key] < len(shared[key])
                    for row in rows for key in SHARED_PARTS if key in row),
            'UNDO_COPY_UNKNOWN', 'This edit was saved in a form that this version cannot read. Nothing was changed.', 409)
    return {**{key: value for key, value in copy.items() if key not in MARKS},
            'shifts': [{key: shared[key][value] if key in shared else value for key, value in row.items()} for row in rows]}
