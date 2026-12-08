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

LIMIT = 32  # rotas x input versions
# Masks held across all entries. Each costs about 200 bytes, so this is about 100 MB per API process. One rota at
# the target scale (about 1,000 rules x 150 people) holds about 150,000 in its save entry and as many in its rule-map
# entry, and both must stay for an edit, its Undo and the reads after them to share them.
MASK_LIMIT = 500_000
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
            else:
                _MASKS[key] = {}
            # Entries fill after they are returned, so every call checks the total. The entry asked for is the
            # newest and is never evicted, so a rota whose masks alone exceed MASK_LIMIT still reuses them.
            total = sum(map(len, _MASKS.values()))
            while len(_MASKS) > LIMIT or total > MASK_LIMIT and len(_MASKS) > 1:
                total -= len(_MASKS.popitem(last=False)[1])
            return _MASKS[key]
    return held
