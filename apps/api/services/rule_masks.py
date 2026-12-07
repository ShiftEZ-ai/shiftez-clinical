"""Per-person rule masks shared between one rota's requests in this process.

Every assignment save and every rule-map rebuild asks, for each person and rule, on which rota days the person side
of the rule holds. Those masks never depend on who is assigned, so an edit, its Undo and the rule-map reads after them
share one computation. Entries are keyed by database, organisation, rota and packages.domain.rule_map.mask_token,
a digest of the snapshot without the assignment-only fields: any rule, person, fact or session change makes a new
token, and the old entry is never read again and ages out.
"""
from collections import OrderedDict
from threading import Lock
from weakref import ref

from apps.api import models as m

LIMIT = 32  # rotas x input versions; one entry holds a few thousand integers
_MASKS: OrderedDict[tuple, dict] = OrderedDict()
_LOCK = Lock()


def rule_masks(db, workspace):
    """The `masks` store of packages.domain.rule_map.rule_map for this rota."""
    organisation_id = db.get(m.Department, workspace.department_id).organisation_id
    scope = ref(db.get_bind().engine), organisation_id, workspace.id

    def held(token):
        key = (*scope, token)
        with _LOCK:
            if key in _MASKS:
                _MASKS.move_to_end(key)
                return _MASKS[key]
            _MASKS[key] = value = {}
            while len(_MASKS) > LIMIT:
                _MASKS.popitem(last=False)
            return value
    return held
