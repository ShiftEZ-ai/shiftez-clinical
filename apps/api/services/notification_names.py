"""Stored notifications name people in our own fixed sentences. Where the person has left and their details were removed
(leavers.anonymise), a reader gets the sentence with the current label. The stored row does not change.

The event, or the record it points to, says who is meant; the sentence says where the name stands. Text that a person typed
(an announcement, an event, a reason) is passed on as it is."""
from functools import partial
import re

from sqlalchemy import select

from apps.api import models as m
from . import former_staff

SWAP_STEP = {"exchange": {"offered": ("Swap offered", "{a} offered a duty to {b}. {b} can offer a duty in return."),
             "counteroffer": ("Swap: duty offered in return", "{b} offered a duty in return. Confirmation from {a} is still needed."),
             "confirm": ("Swap agreed", "{a} and {b} agreed the pair. The published duties change only after review and publication."),
             "prepare": ("Swap rota change in review", "The swap between {a} and {b} is waiting for approval."),
             "prepare_again": ("Swap needs approval again", "The swap between {a} and {b} is waiting for approval again: another change was made meanwhile. The swap itself is the same."),
             "prepare_refused": ("Swap needs coordinator attention", "The agreed swap between {a} and {b} could not be prepared automatically. A coordinator can read the reason and arrange the amendment."),
             "publish_refused": ("Swap needs coordinator attention", "The swap between {a} and {b} was approved but could not be published automatically. A coordinator can read the reason; published duties have not changed."),
             "published": ("Swap published", "The swap between {a} and {b} is now in the published rota."),
             "withdraw": ("Swap withdrawn", "The swap between {a} and {b} was withdrawn."),
             "reject": ("Swap declined", "The swap between {a} and {b} was closed without changes."),
             "reopened": ("Swap step undone", "A step on the swap between {a} and {b} was undone; the swap is open again where it was before.")},
             "give": {"offered": ("Give-away offered", "{a} offered a duty to {b}. {b} can accept without offering a duty in return."),
             "accept": ("Give-away accepted by recipient", "{b} accepted the duty from {a}. Confirmation from {a} is still needed."),
             "confirm": ("Give-away agreed", "{a} and {b} agreed the duty transfer. The published duty changes only after review and publication."),
             "prepare": ("Give-away rota change in review", "The duty transfer from {a} to {b} is waiting for approval."),
             "prepare_again": ("Give-away needs approval again", "The duty transfer from {a} to {b} is waiting for approval again: another change was made meanwhile. The transfer itself is the same."),
             "prepare_refused": ("Give-away needs coordinator attention", "The agreed duty transfer from {a} to {b} could not be prepared automatically. A coordinator can read the reason and arrange the amendment."),
             "publish_refused": ("Give-away needs coordinator attention", "The duty transfer from {a} to {b} was approved but could not be published automatically. A coordinator can read the reason; the published duty has not changed."),
             "published": ("Give-away published", "The duty transfer from {a} to {b} is now in the published rota."),
             "withdraw": ("Give-away withdrawn", "The give-away from {a} to {b} was withdrawn."),
             "reject": ("Give-away declined", "The give-away from {a} to {b} was closed without changes."),
             "reopened": ("Give-away step undone", "A step on the give-away from {a} to {b} was undone; the give-away is open again where it was before.")}}

# How an earlier release wrote a step. A stored message keeps those words, so a sentence changed above moves here.
EARLIER_STEP = {("exchange", "counteroffer"): ("{b} offered a duty in return. {a} confirms the exact pair.",)}


def swap_step(kind, step):
    return SWAP_STEP[kind].get(step, ("Swap updated", "A swap between {a} and {b} changed."))


def _earlier_swap_text(text, a, b):
    return re.sub(r"(^|\. )you\b", lambda x: x.group(1) + "You", text.format(a=a, b=b))


def swap_text(text, a, b):
    # Two lines of it show on a phone: what the reader has to do comes first.
    return _earlier_swap_text(text, a, b).replace("Confirmation from you is still needed.", "You need to confirm.")


# The one name in the other sentences of worker.describe: (field, what stands before it, the name, what follows).
NAMED = tuple((field, re.compile(pattern, re.DOTALL)) for field, pattern in (
    ("title", r"(Absence approved for |Leave or absence (?:removed|recorded) for |Weekly unavailability to approve for "
              r"|New [^\n]+? request from )(.+)()"),
    ("title", r"()(.+)( can't make this duty| decided their own work"
              r"|'s (?:weekly unavailability was (?:approved|declined)|[^']+ request was [^']+))"),
    ("message", r"()(.+?)( sent it back to draft(?:\. |: “).*)")))


def _swap(message, kind, step, pair, names, gone, reader):
    """The whole sentence again, as today's release or an earlier one wrote it: two names in one sentence cannot always be
    told apart, the step and the pair can."""
    text = swap_step(kind, step)[1]
    for write, words in ((swap_text, text), *((_earlier_swap_text, one) for one in (text, *EARLIER_STEP.get((kind, step), ())))):
        if shown := _rewritten(message, partial(write, words), pair, names, gone, reader):
            return {"message": shown}
    return {}


def _rewritten(message, write, pair, names, gone, reader):
    """`message` with the current names, or None where `write` did not make it. A colleague who stays keeps the name in the
    sentence, or has today's where the sentence can be read in two ways."""
    you = next((index for index, pid in enumerate(pair) if reader is not None and pid == reader), None)

    def said(words):
        return write(*("you" if index == you else word for index, word in enumerate(words)))
    marks = ("<first>", "<second>")
    pattern = re.escape(said(marks))
    for index, mark in enumerate(marks):
        pattern = pattern.replace(re.escape(mark), f"(?P<n{index}>.+?)", 1).replace(re.escape(mark), f"(?P=n{index})")
    found = re.fullmatch(pattern, message, re.DOTALL)
    if not found:
        return None
    written = found.groupdict()
    if re.fullmatch(pattern.replace(".+?", ".+"), message, re.DOTALL).groupdict() != written:
        written = {}
    return said([names.get(pid, "someone") if pid in gone else written.get(f"n{index}") or names.get(pid, "someone")
                 for index, pid in enumerate(pair)])


def _one_name(note, kind, payload, name):
    places = NAMED
    if kind == "credential_impact":  # the affected duties follow the name, and the first one begins with its type
        first = re.escape(((payload.get("sessions") or [{}])[0]).get("type") or "")
        places = (("message", re.compile(rf"(\d+ published duties affected for )(.+?)(\. {first}.*)", re.DOTALL)),)
    for field, pattern in places:
        if found := pattern.fullmatch(getattr(note, field) or ""):
            return {field: found[1] + name + found[3]}
    return {}


def current_labels(db, rows, reader):
    """notification id -> its changed words, for the rows of notifications._rows. One query for all of them, and a second
    one only where somebody in a swap has left."""
    meant = {}
    for note, kind, payload, _, _, _, _, proposer, recipient, swap_kind, event_key, requested_for, acted in rows:
        payload = payload or {}
        if kind in ("announcement", "event"):
            continue
        pair = (proposer, recipient) if swap_kind else ()
        one = None if pair else acted if kind in ("self_approval", "returned") else requested_for or payload.get("person_id")
        if ids := {*pair, one} - {None}:
            meant[note.id] = (ids, note, kind, payload, pair, swap_kind, event_key.rsplit(":", 1)[-1], one)
    gone = former_staff.left(db, set().union(*(row[0] for row in meant.values())))
    meant = {ident: row for ident, row in meant.items() if row[0] & gone.keys()}
    others = set().union(*(row[0] for row in meant.values())) - gone.keys()
    names = {**gone, **(dict(db.execute(select(m.Person.id, m.Person.display_name).where(m.Person.id.in_(others))).all()) if others else {})}
    return {ident: _swap(note.message, swap_kind, step, pair, names, gone, reader) if pair else _one_name(note, kind, payload, gone[one])
            for ident, (_, note, kind, payload, pair, swap_kind, step, one) in meant.items()}
