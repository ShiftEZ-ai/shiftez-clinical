"""Four cases of an archived published rota (issue 4840): a corrected rota over the same days, an evening nobody will work,
the same days counted in every sum, and two rotas on the same days on purpose. The tests' today is Saturday 3 October."""
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.quotas import METRIC_VERSION
from .test_archived_rota_counts import archive, day, rest, rotas, short_rests  # noqa: F401
from .test_planning_groups_drafts import edit

WRONG = ('A', 1, '08:00', '12:00'), ('A', 3, '18:00', '24:00'), ('B', 5, '08:00', '12:00')


def planned(h, name, start, end, *duties, **extra):
    """A draft with its duties: (A or B, October day, from, to)."""
    w = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': '2026-' + start, 'ends_on': '2026-' + end, **extra})['workspace']
    for who, *when in duties:
        w = h.shift(w, *day(*when), people=[h.seed['people']['AB'.index(who)]])['workspace']
    return w


def counted(h):
    """(duties, hours) of A in October, and the days of A's duties that the check of a later rota reads."""
    person = h.seed['people'][0]
    month = next(p for p in h.get('coordinator', f'/api/people/{person}/workload')['periods'] if p['key'] == 'this_month')['totals']
    later = h.workspace('Later rota', '2026-10-20', '2026-10-27')
    read = sorted(s['start'][8:10] for s in h.snapshot(later)['shifts'] if any(p['person_id'] == person for p in s['participants']))
    h.lifecycle(later, 'archive')
    return month['duties'], month['hours'], read


def change_first(h, publication, start, end):
    return planned(h, 'Changed first', start, end, replaces_publication_id=publication['publication_id'])


def give(h, w, nth, who):
    """The nth session of a draft, by its start, goes to A or B."""
    shift = sorted(h.detail(w)['shifts'], key=lambda s: s['start'])[nth]
    return edit(h, w, shift, [{'person_id': h.seed['people']['AB'.index(who)], 'start': shift['start'], 'end': shift['end']}])['workspace']


def not_worked(h, archived):
    h.command('coordinator', 'workspace.worked', {'worked': False, 'reason': 'Nobody worked it'}, archived['id'], archived['revision'])


@pytest.mark.parametrize('way', ['change first', 'not worked', 'the day after'])
def test_a_corrected_rota_over_the_same_days_counts_every_day_once(rotas, way):  # noqa: F811
    h = rotas
    wrong = h.publish(planned(h, 'Wrong rota', '09-28', '10-07', *WRONG))
    assert counted(h) == (2, 10, ['01', '03'])
    archived = archive(h, wrong['workspace'])
    assert counted(h) == (2, 10, ['01', '03'])
    if way == 'change first':
        corrected = give(h, change_first(h, wrong, '09-28', '10-07'), 2, 'A')
    elif way == 'not worked':
        not_worked(h, archived)
        assert counted(h) == (0, 0, [])
        corrected = planned(h, 'Corrected rota', '09-28', '10-07', *WRONG[:2], ('A', 5, '08:00', '12:00'))
    else:
        corrected = planned(h, 'Corrected rota', '10-04', '10-07', ('A', 5, '08:00', '12:00'))
    corrected = h.publish(corrected)
    assert counted(h) == (3, 14, ['01', '03', '05'])
    # With both archived the worked days still count, and only once; 5 October is withdrawn.
    archive(h, corrected['workspace'])
    assert counted(h) == (2, 10, ['01', '03'])


@pytest.mark.parametrize('way', ['change first', 'not worked'])
def test_an_evening_nobody_will_work_has_a_way_out_before_the_next_early_duty(rest, way):  # noqa: F811
    h = rest
    wrong = h.publish(planned(h, 'Wrong rota', '09-28', '10-04', ('A', 3, '18:00', '24:00')))
    archived = archive(h, wrong['workspace'])
    following = planned(h, 'Next rota', '10-04', '10-11', ('A', 4, '06:00', '10:00'))
    assert short_rests(h, following) == [6.0]
    if way == 'change first':
        h.publish(give(h, change_first(h, wrong, '09-28', '10-04'), 0, 'B'))
    else:
        not_worked(h, archived)
    assert short_rests(h, following) == []
    assert h.publish(h.detail(following)['workspace'])['publication_id']


def test_the_worked_days_of_a_rota_that_shared_its_period_go_on_counting(rotas):  # noqa: F811
    h = rotas
    first = h.publish(planned(h, 'First rota', '09-28', '10-07', ('A', 1, '08:00', '12:00'), ('A', 2, '08:00', '12:00'), ('A', 6, '08:00', '12:00')))
    h.publish(planned(h, 'Second half', '10-02', '10-07', ('A', 2, '14:00', '18:00'), replaces_publication_id=first['publication_id']))
    assert counted(h) == (2, 8, ['01', '02'])
    archive(h, first['workspace'])
    assert counted(h) == (2, 8, ['01', '02'])  # the second rota has no 1 October, so that duty stays


def test_a_rota_of_another_department_on_the_same_days_changes_nothing(rotas):  # noqa: F811
    h = rotas
    there = planned(h, 'Rota over there', '09-28', '10-07', ('A', 1, '14:00', '18:00'))
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Department over there')
        db.add(other)
        db.flush()
        w = db.get(m.Workspace, there['id'])
        w.department_id, w.status = other.id, 'published'
        db.flush()
        db.add(m.Publication(department_id=other.id, workspace_id=w.id, sequence=1, starts_on=date(2026, 9, 28), ends_on=date(2026, 10, 7),
            published_by=h.seed['identities']['coordinator'], snapshot={'shifts': []}, fingerprint='0' * 64,
            validation={'contracts': {'block_quota': METRIC_VERSION, 'programmes': 'programmes-v1'}}))
    here = h.publish(planned(h, 'Rota here', '09-28', '10-07', ('A', 1, '08:00', '12:00')))
    assert counted(h) == (1, 4, ['01', '01'])
    archive(h, here['workspace'])
    assert counted(h) == (1, 4, ['01', '01'])
