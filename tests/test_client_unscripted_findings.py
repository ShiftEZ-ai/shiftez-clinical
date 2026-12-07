"""Client unit tests for unscripted smaller findings (issue 2137): secondary auto-schedule clash copy and score bar units."""
import json
import subprocess

from .test_client_autoschedule_live import FAKE_DOM, GLOBALS


def _run_node(client_modules, module_name, body, data=None):
    script = (
        GLOBALS + FAKE_DOM
        + "document.createElementNS=(ns,t)=>new N(t);"
        + "N.prototype.addEventListener=function(){};"
        + "N.prototype.replaceChildren=function(...ns){for(const k of this.children)k.remove();this._t=String();this.append(...ns);};"
        + f"const m=await import({json.dumps((client_modules / module_name).as_uri())});"
        + "const a=JSON.parse(process.argv[1]);" + body
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps(data)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return json.loads(out.stdout)


def test_secondary_clash_cause_never_shows_incomplete_total_jargon(client_modules):
    conflict = {
        'proven': True,
        'causes': [
            {
                'message': 'Minimum cover and maximum hours cannot both be met.',
                'requirements': [
                    {'kind': 'policy', 'rule_id': 'r1', 'name': 'Minimum cover'},
                    {'kind': 'policy', 'rule_id': 'r2', 'name': 'Max hours'},
                ],
                'evidence': {'complete': False, 'message': 'These named requirements conflict; a staffing total has not been established.'},
                'decisions': [],
            },
            {
                'message': '',
                'requirements': [{'kind': 'policy', 'rule_id': 'r1', 'name': 'Minimum cover'}],
                'evidence': {'complete': False, 'message': 'These named requirements conflict; a staffing total has not been established.'},
                'decisions': [],
            },
        ],
    }
    got = _run_node(
        client_modules,
        'autoschedule_result.js',
        """
        const h = {
          ruleName: id => id, person: id => id, clinic: () => '',
          openRule(){}, eligibility(){}, workspace: { id: 'w', revision: 1 }, done: async () => {},
        };
        const card = m.clashCard(a, h);
        console.log(JSON.stringify({ text: card.textContent }));
        """,
        conflict,
    )
    assert 'staffing total has not been established' not in got['text']
    assert 'These requirements cannot all be met together.' in got['text']


def test_score_why_labels_lost_points_with_pts_unit(client_modules):
    score = {
        'score': 0, 'uncapped_score': 0, 'publishable': False, 'blocking_count': 1,
        'components': {
            'coverage': {'value': 0, 'weight': 1, 'lost': 100},
            'fairness': {'value': 0.75, 'weight': 1, 'lost': 12.5},
        },
        'why': [], 'people': {},
    }
    got = _run_node(
        client_modules,
        'score.js',
        """
        const parts = m.scoreWhy(a, id => id);
        console.log(JSON.stringify({ bars: parts[1].textContent }));
        """,
        score,
    )
    assert '−100 pts' in got['bars']
    assert '−12.5 pts' in got['bars']
    assert '−100.0' not in got['bars']
