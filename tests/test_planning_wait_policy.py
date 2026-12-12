"""UI-facing budgets come from the same authority as the worker cutoff."""
import pytest

from test_plan_api import frozen, new_job
from test_stage4 import basis


def test_capabilities_expose_finite_default_wait_and_inclusive_scope(basis):
    client, *_ = basis
    cap = client.get('/api/planning/capabilities').json()
    assert cap['default_budget_seconds'] == 1000
    assert cap['default_wall_budget_seconds'] == 2800
    assert cap['planning_budget_options'] == [
        {'budget_seconds': 1000, 'label': '基础规划'},
        {'budget_seconds': 2000, 'label': '进阶规划'},
        {'budget_seconds': 3000, 'label': '复杂规划'},
    ]
    assert cap['max_budget_seconds'] == 24000
    assert cap['max_calls'] is None
    policy = cap['wall_wait_policy']
    assert policy['extra_compute_multiplier'] == 2
    assert policy['extra_min_seconds'] == 120 and policy['extra_max_seconds'] == 1800
    assert policy['includes_queue'] and policy['includes_road_wait']
    assert policy['authority'] == 'SERVER_DEADLINE'
    assert 'PUBLICATION' in policy['scope']


@pytest.mark.parametrize('budget,explicit,expected', [
    (1000, None, 2800), (2000, None, 3800), (3000, None, 4800),
    (300, None, 900), (300, 90, 90), (24000, 28800, 28800),
])
def test_queued_job_metadata_reports_server_default_or_explicit_cutoff(basis, app, budget, explicit, expected):
    client, *_ = basis
    app.state.planning_runner.close()  # Metadata test; never start an optimizer.
    options = {'budget_seconds': budget}
    if explicit is not None:
        options['wall_budget_seconds'] = explicit
    job = new_job(client, frozen(basis), **options)
    assert job['status'] == 'QUEUED'
    assert job['budget_seconds'] == budget and job['wall_budget_seconds'] == expected
    fetched = client.get('/api/planning/jobs/' + job['id']).json()
    assert fetched['wall_budget_seconds'] == expected


def test_omitted_manual_budget_keeps_manual_defaults(basis, app):
    client, *_ = basis
    app.state.planning_runner.close()
    draft = {'routes': [], 'common_ids': [], 'unassigned_ids': []}
    job = new_job(client, frozen(basis), kind='MANUAL', draft=draft)
    assert job['status'] == 'QUEUED'
    assert job['budget_seconds'] == 300 and job['wall_budget_seconds'] == 900


def test_searches_and_api_follow_one_wait_policy(monkeypatch):
    from app import planning_budget
    from app.route_deep import _Budget
    from app.route_search import JointSearch
    from app.routing_engine import normalize
    from test_route_neighborhood import problem

    body, road = problem(n=2)
    data = normalize(body)
    monkeypatch.setattr(planning_budget, 'EXTRA_MULTIPLIER', 3)
    assert planning_budget.default_wall_wait_policy()['extra_compute_multiplier'] == 3
    for seconds, expected in ((5, 125), (300, 1200), (1000, 2800)):
        assert planning_budget.planning_wall_budget_seconds(seconds) == expected
        assert _Budget(road, seconds, lambda: False).wall_seconds == expected
        assert JointSearch(data, road, seconds, 1, lambda: False).wall_limit == expected
    assert _Budget(road, 300, lambda: False, wall_seconds=77).wall_seconds == 77
