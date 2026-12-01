"""The duty approval comparison and Undo notice preserve what the reviewer needs to know."""
from .test_client_autoschedule_live import node


def test_duty_staffing_diff_includes_timed_bounds_and_other_fields(client_modules):
    assert node(client_modules, 'duty_staffing.js', """
      const current={name:'Day duty',starts_on:'2026-01-01',definition:{requirements:[{minimum:2,maximum:5}]}};
      const proposed={...current,name:'Revised duty',definition:{requirements:[{minimum:1,maximum:5,to_minute:120}]}};
      console.log(JSON.stringify(m.staffingChanges(current,proposed)));
    """) == [
        {'key': 'name', 'current': 'Day duty', 'proposed': 'Revised duty'},
        {'key': 'requirements', 'current': [{'minimum': 2, 'maximum': 5}],
         'proposed': [{'minimum': 1, 'maximum': 5, 'to_minute': 120}]},
    ]


def test_configuration_undo_waiting_for_staffing_approval(client_modules):
    assert node(client_modules, 'api.js', """
      console.log(JSON.stringify([{}, {staffing_proposal:{id:'pending'}},
        {items:[{results:[{staffing_proposal:{id:'bulk-pending'}}]}]}].map(m.staffingApprovalWaiting)));
    """) == [False, True, True]
