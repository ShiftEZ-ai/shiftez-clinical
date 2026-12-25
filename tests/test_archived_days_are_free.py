"""No day ever belongs to two rotas (issue 4840). An archived published rota keeps the days it was worked; its other days,
and all of a rota that was not worked, are free. They become the new rota's when that is published, in the same
transaction, and never before. The tests' today is Saturday 3 October, 09:00."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .test_archived_rota_counts import archive, day, rest, rotas, short_rests  # noqa: F401
from .test_archived_rota_withdrawn import deliver, inbox
from .test_planning_groups_drafts import edit

A, B = 0, 1


def running(h, *duties):
    """A rota for 28 September – 13 October, in force today. Duties: (person, day, from, to)."""
    w = h.workspace('Running rota', '2026-09-28', '2026-10-14')
    for who, *when in duties or ((A, 1, '08:00', '12:00'), (A, 5, '08:00', '12:00')):
        w = h.shift(w, *day(*when), people=[h.seed['people'][who]])['workspace']
    return h.publish(w)


def following(h, name='New rota', who=B, when=(4, '14:00', '18:00'), start='2026-10-04'):
    return h.shift(h.workspace(name, start, '2026-10-14'), *day(*when), people=[h.seed['people'][who]])['workspace']


def approved(h, w):
    return h.lifecycle(h.lifecycle(w, 'submit')['workspace'], 'approve', 'approver')['workspace']


def stored(h, publication):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Publication, publication['publication_id'])
        return row.current, row.effective_until and row.effective_until.isoformat()


def restore(h, w, status=200):
    w = h.detail(w)['workspace']
    return h.command('coordinator', 'workspace.restore', {'reason': 'Needed again', 'acknowledgements': []}, w['id'], w['revision'], status=status)


def say(h, w, worked, status=200):
    w = h.detail(w)['workspace']
    return h.command('coordinator', 'workspace.worked', {'worked': worked, 'reason': 'Said by the coordinator'}, w['id'], w['revision'], status=status)


def effect(h, w):
    return h.get('coordinator', f"/api/workspaces/{w['id']}/restore-effect")


def seen(h):
    rows = h.get('coordinator', '/api/schedule/sessions?start=2026-09-28&end=2026-10-14')['shifts']
    return sorted(row['start'][5:10] for row in rows)


def test_only_a_publication_frees_days_and_a_failed_one_frees_none(rotas, monkeypatch):  # noqa: F811
    from apps.api.services import wishes
    h = rotas
    old = running(h)
    archived = archive(h, old['workspace'])
    new = following(h)
    assert stored(h, old) == (True, None)
    new = approved(h, new)
    assert stored(h, old) == (True, None)
    with monkeypatch.context() as patch:
        patch.setattr(wishes, 'published', lambda *_, **__: (_ for _ in ()).throw(RuntimeError('Synthetic failure')))
        with pytest.raises(RuntimeError):
            h.lifecycle(new, 'publish')
    assert stored(h, old) == (True, None) and h.detail(new)['workspace']['status'] == 'approved'
    # Restore still brings all of it back. A new rota on its days has to say then how it fits.
    restore(h, archived)
    assert h.lifecycle(new, 'publish', status=409)['error']['code'] == 'OVERLAPPING_PUBLICATION'
    archive(h, old['workspace'])
    done = h.lifecycle(h.detail(new)['workspace'], 'publish')
    assert stored(h, old) == (True, '2026-10-04') and stored(h, done) == (True, None)


def test_of_two_new_rotas_published_at_the_same_moment_one_gets_the_days(rotas):  # noqa: F811
    h = rotas
    old = running(h)
    archive(h, old['workspace'])
    drafts = [approved(h, following(h, name, who)) for name, who in (('One', A), ('Two', B))]
    h.client('coordinator')
    together = Barrier(2)

    def press(w):
        together.wait(30)
        return h.command('coordinator', 'workspace.publish', {'reason': 'Publish'}, w['id'], w['revision'], status=(200, 409))
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(press, drafts))
    refused = [r['error'] for r in replies if 'error' in r]
    assert len(refused) == 1 and refused[0]['code'] != 'INTEGRITY_CONFLICT', refused
    assert stored(h, old) == (True, '2026-10-04')
    loser = next(w for w, r in zip(drafts, replies) if 'error' in r)
    again = h.command('coordinator', 'workspace.publish', {'reason': 'Publish'}, loser['id'], h.detail(loser)['workspace']['revision'], status=409)
    assert again['error']['code'] in {'OVERLAPPING_PUBLICATION', 'STALE_INPUTS', 'STALE_REVIEW'}, again


def test_restored_after_a_new_rota_took_the_later_days_only_the_worked_ones_come_back(rotas):  # noqa: F811
    h = rotas
    old = running(h)
    archived = archive(h, old['workspace'])
    assert effect(h, archived)['taken'] is None
    h.publish(following(h))
    found = effect(h, archived)
    assert found['taken'] == {'name': 'New rota', 'from': '2026-10-04'}
    assert (found['starts_on'], found['ends_on']) == ('2026-09-28', '2026-10-04')
    restore(h, archived)
    assert seen(h) == ['10-01', '10-04']  # 5 October was withdrawn, and its day is the new rota's


def test_a_rota_not_worked_whose_days_are_all_taken_cannot_come_back_and_says_why(rotas):  # noqa: F811
    h = rotas
    old = running(h)
    archived = archive(h, old['workspace'])
    say(h, archived, False)
    say(h, archived, True)  # taken back: nobody has the days yet
    say(h, archived, False)
    new = h.shift(h.workspace('New rota', '2026-09-28', '2026-10-14'), *day(4, '14:00', '18:00'))['workspace']
    h.publish(new)
    assert stored(h, old) == (False, None) and seen(h) == ['10-04']
    refused = restore(h, archived, status=409)['error']
    assert refused['code'] == 'ARCHIVED_DAYS_TAKEN' and '“New rota” was published for all of its days' in refused['message']
    assert say(h, archived, True, status=409)['error']['code'] == 'ARCHIVED_DAYS_TAKEN'
    with transaction(h.app.state.engine) as db:
        said = [(e.detail['worked'], e.reason) for e in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action == 'workspace.worked').order_by(m.AuditEvent.seq))]
    assert said == [(worked, 'Said by the coordinator') for worked in (False, True, False)]


def test_not_worked_is_not_taken_back_once_a_new_rota_has_one_of_the_worked_days(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, running(h)['workspace'])
    say(h, archived, False)
    h.publish(following(h, start='2026-10-02'))
    refused = say(h, archived, True, status=409)['error']
    assert refused['code'] == 'ARCHIVED_DAYS_TAKEN' and 'from 2 Oct 2026' in refused['message']


def test_today_belongs_to_the_archived_rota_and_the_refusal_leads_to_changing_it(rotas):  # noqa: F811
    h = rotas
    old = running(h)
    archive(h, old['workspace'])
    refused = h.command('coordinator', 'workspace.create', {'name': 'From today', 'starts_on': '2026-10-03', 'ends_on': '2026-10-14'}, status=409)['error']
    assert 'Start on 4 Oct 2026, or change the archived rota first.' in refused['message']
    [row] = refused['details']['archived']
    draft = h.command('coordinator', 'workspace.create', {'name': 'Running rota', **row['change'], 'replaces_publication_id': row['id']})['workspace']
    assert len(h.detail(draft)['shifts']) == 2


def test_a_worked_duty_taken_out_is_shown_to_the_approver_and_told_to_the_person(rotas):  # noqa: F811
    h = rotas
    a = h.get('staff', '/api/me')['person_id']
    other = next(p for p in h.seed['people'] if p != a)
    w = h.workspace('Running rota', '2026-09-28', '2026-10-14')
    for who, *when in ((a, 1, '08:00', '12:00'), (other, 2, '08:00', '12:00'), (a, 5, '08:00', '12:00')):
        w = h.shift(w, *day(*when), people=[who])['workspace']
    old = h.publish(w)
    archive(h, old['workspace'])
    deliver(h)
    before = len(inbox(h))
    draft = h.command('coordinator', 'workspace.create', {'name': 'Running rota', 'starts_on': '2026-09-28', 'ends_on': '2026-10-14',
                      'replaces_publication_id': old['publication_id']})['workspace']
    first = min(h.detail(draft)['shifts'], key=lambda s: s['start'])
    draft = edit(h, draft, first, [{'person_id': other, 'start': first['start'], 'end': first['end']}])['workspace']
    sent = h.lifecycle(draft, 'submit')['workspace']
    [change] = h.get('approver', f"/api/workspaces/{sent['id']}/review")['change_diff']['sessions']
    assert change['worked'] is True
    assert [p['person_id'] for p in change['before']['participants']] == [a] and [p['person_id'] for p in change['after']['participants']] == [other]
    done = h.lifecycle(h.lifecycle(sent, 'approve', 'approver')['workspace'], 'publish')
    with transaction(h.app.state.engine) as db:
        told = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + done['publication_id'])).payload['person_changes']
    days = lambda pid, side: [d['start'][5:10] for d in told[pid][side]]
    # A loses a worked day, and the withdrawn 5 October is back; B has the first and keeps the second, which is no news.
    assert (days(a, 'removed'), days(a, 'added'), days(other, 'removed'), days(other, 'added')) == (['10-01'], ['10-05'], [], ['10-01'])
    deliver(h)
    mine = inbox(h)
    assert len(mine) == before + 1 and '01 Oct' in mine[0][1] and '05 Oct' in mine[0][1]


def test_the_rest_between_the_archive_days_night_and_the_new_rotas_first_morning_is_checked_from_both_sides(rest):  # noqa: F811
    h = rest
    a, b = h.seed['people'][:2]
    old = running(h, (B, 3, '18:00', '24:00'))
    archive(h, old['workspace'])
    # From the new rota: whoever has the night cannot have the morning.
    morning = following(h, 'Next', B, (4, '06:00', '10:00'))
    assert short_rests(h, morning) == [6.0]
    morning = h.detail(morning)
    w = edit(h, morning['workspace'], morning['shifts'][0], [{'person_id': a, 'start': morning['shifts'][0]['start'], 'end': morning['shifts'][0]['end']}])['workspace']
    h.publish(w)
    # From the archived rota, changed first: whoever has the morning cannot be given the night.
    draft = h.command('coordinator', 'workspace.create', {'name': 'Running rota', 'starts_on': '2026-09-28', 'ends_on': '2026-10-04',
                      'replaces_publication_id': old['publication_id']})['workspace']
    [night] = h.detail(draft)['shifts']
    draft = edit(h, draft, night, [{'person_id': a, 'start': night['start'], 'end': night['end']}])['workspace']
    assert short_rests(h, draft) == [6.0]


def test_a_rota_archived_before_the_update_frees_its_days_the_same_way_and_each_day_counts_once(rotas):  # noqa: F811
    h = rotas
    person = h.seed['people'][A]
    old = running(h)
    archive(h, old['workspace'])
    with transaction(h.app.state.engine, write=True) as db:  # as an earlier release archived it
        row = db.get(m.Workspace, old['workspace']['id'])
        row.archive_state = {k: v for k, v in row.archive_state.items() if k not in ('worked', 'inputs')}
    totals = lambda: next(p for p in h.get('coordinator', f'/api/people/{person}/workload')['periods'] if p['key'] == 'this_month')['totals']
    assert (totals()['duties'], totals()['hours']) == (1, 4)
    h.publish(following(h, who=A, when=(5, '08:00', '12:00')))
    assert stored(h, old) == (True, '2026-10-04')
    assert (totals()['duties'], totals()['hours']) == (2, 8)  # 1 October from the archived rota, 5 October from the new one
    with transaction(h.app.state.engine) as db:
        days = sorted(d.isoformat() for d in db.scalars(select(m.FairnessLedger.bucket).where(
            m.FairnessLedger.person_id == person, m.FairnessLedger.metric_key == 'duties')))
    assert days == ['2026-10-01', '2026-10-05']


def test_what_a_publication_takes_for_good_is_said_before_it_and_the_archived_rota_stays_readable(rotas):  # noqa: F811
    h = rotas
    old = running(h)
    archived = archive(h, old['workspace'])
    takes = lambda w: h.get('coordinator', f"/api/schedule/overlaps?workspace_id={w['id']}")['takes']
    new = following(h)
    assert takes(new) == [{'id': old['publication_id'], 'name': 'Running rota', 'left': {'starts_on': '2026-09-28', 'ends_on': '2026-10-04'}}]
    # Over worked days it is refused, so nothing would be taken.
    assert h.get('coordinator', '/api/schedule/overlaps?starts_on=2026-10-03&ends_on=2026-10-14')['takes'] == []
    first = h.command('coordinator', 'workspace.create', {'name': 'Running rota', 'starts_on': '2026-09-28', 'ends_on': '2026-10-14',
                      'replaces_publication_id': old['publication_id']})['workspace']
    assert takes(first) == [{'id': old['publication_id'], 'name': 'Running rota', 'left': None}]
    say(h, archived, False)
    whole = h.shift(h.workspace('From the start', '2026-09-28', '2026-10-14'), *day(4, '14:00', '18:00'))['workspace']
    assert takes(whole) == [{'id': old['publication_id'], 'name': 'Running rota', 'left': None}]
    h.publish(whole)
    listed = {p['id']: p for p in h.get('coordinator', '/api/publications')['publications']}
    assert old['publication_id'] in listed
    assert len(h.get('coordinator', '/api/publications/' + old['publication_id'])['snapshot']['shifts']) == 2


def test_with_both_rotas_archived_every_worked_day_still_counts_once(rotas):  # noqa: F811
    """On main the month fell to 0. The second rota takes over from 2 October; both are archived on the 3rd."""
    h = rotas
    person = h.seed['people'][A]
    first = running(h, (A, 1, '08:00', '12:00'), (A, 2, '08:00', '12:00'), (A, 5, '08:00', '12:00'))
    second = h.command('coordinator', 'workspace.create', {'name': 'Second half', 'starts_on': '2026-10-02', 'ends_on': '2026-10-14',
                       'replaces_publication_id': first['publication_id']})['workspace']
    for when in ((2, '14:00', '18:00'), (6, '08:00', '12:00')):
        second = h.shift(second, *day(*when), people=[person])['workspace']
    second = h.publish(second)
    totals = lambda: next(p for p in h.get('coordinator', f'/api/people/{person}/workload')['periods'] if p['key'] == 'this_month')['totals']
    assert (totals()['duties'], totals()['hours']) == (3, 12)
    archive(h, first['workspace'])
    assert (totals()['duties'], totals()['hours']) == (3, 12)  # 1 October from the first rota
    archive(h, second['workspace'])
    assert (totals()['duties'], totals()['hours']) == (2, 8)  # 1 and 2 October were worked, 6 October is withdrawn
    later = h.workspace('Later rota', '2026-10-20', '2026-10-27')
    assert sorted(s['start'][5:10] for s in h.snapshot(later)['shifts']) == ['10-01', '10-02']
