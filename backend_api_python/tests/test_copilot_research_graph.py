import copy
import time
from unittest.mock import Mock

import pytest

from app.services.copilot_agent.graph import ResearchGraph, Cancelled
from app.services.copilot_agent import service


def initial(**changes):
    return {'version': 1, 'task_id': 'test-task', 'user_id': 9, 'phase': 'analyze', 'status': 'queued',
            'events': [], 'deadline': time.time() + 60,
            'request': {'run_id': 118, 'goal': 'reduce drawdown', 'validate': True}, **changes}


def report(proposals=None, **changes):
    return {'history_id': 3, 'history_saved': True,
            'conversation': [{'role': 'assistant', 'status': 'ok', 'content': 'Analysis',
                              'experiments': proposals if proposals is not None else [{'id': 'proposal-1'}]}], **changes}


@pytest.fixture
def harness():
    snapshots = []
    skills = Mock()
    skills.analyze.return_value = report()
    skills.submit.return_value = 'job-1'
    skills.poll.return_value = {'status': 'succeeded', 'result': {'kind': 'backtest_research', 'originalRunId': 118, 'sourceId': 197}}
    def checkpoint(state):
        snapshots.append(copy.deepcopy(state))
        return True
    graph = ResearchGraph(skills, checkpoint, lambda: False)
    return graph, skills, snapshots


def test_full_graph_restores_each_boundary_and_reuses_services(harness):
    graph, skills, snapshots = harness
    state = initial()
    for phase in ('analyze', 'submit', 'wait', 'compare'):
        assert state['phase'] == phase
        graph.run(state)
        state = copy.deepcopy(snapshots[-1])
    assert state['status'] == 'completed'
    assert state['result']['sourceId'] == 197
    assert skills.analyze.call_count == 2
    skills.submit.assert_called_once()
    assert [e['skill'] for e in state['events']] == ['backtest.analyze', 'strategy.validate_parameters', 'backtest.compare']


@pytest.mark.parametrize('validate,proposals', [(False, [{'id': 'a'}]), (True, [])])
def test_analysis_only_and_abstention_never_submit(harness, validate, proposals):
    graph, skills, snapshots = harness
    state = initial()
    state['request']['validate'] = validate
    skills.analyze.return_value = report(proposals)
    graph.run(state)
    assert snapshots[-1]['status'] == 'completed'
    skills.submit.assert_not_called()


def test_ambiguous_model_call_is_not_repeated(harness):
    graph, skills, snapshots = harness
    graph.run(initial(inference_started='analyze'))
    assert snapshots[-1]['status'] == 'attention'
    assert snapshots[-1]['error'] == 'researchTask.interrupted'
    skills.analyze.assert_not_called()


def test_analysis_that_exhausts_balance_saves_report_without_starting_validation(harness, monkeypatch):
    from app.services.copilot_agent import graph as module
    graph, skills, snapshots = harness
    monkeypatch.setattr(module, 'agent_balance_depleted', lambda: True)
    graph.run(initial())
    saved = snapshots[-1]
    assert saved['status'] == 'completed' and saved['outcome'] == 'analysis_only'
    assert saved['report']['history_id'] == 3
    skills.submit.assert_not_called()


def test_inference_intent_is_saved_before_call(harness):
    graph, skills, snapshots = harness
    def analyze(*args, **kwargs):
        assert snapshots[-1]['inference_started'] == 'analyze'
        raise RuntimeError('worker lost')
    skills.analyze.side_effect = analyze
    with pytest.raises(RuntimeError):
        graph.run(initial())
    graph.run(snapshots[-1])
    assert skills.analyze.call_count == 1


def test_poll_waits_without_resubmission(harness):
    graph, skills, snapshots = harness
    skills.poll.return_value = {'status': 'running', 'progress': {'completed': 1}}
    graph.run(initial(phase='wait', job_id='job-1'))
    assert snapshots[-1]['status'] == 'waiting'
    skills.submit.assert_not_called()
    skills.analyze.assert_not_called()


@pytest.mark.parametrize('status', ['failed', 'cancelled'])
def test_failed_child_never_retries_or_summarizes(harness, status):
    graph, skills, snapshots = harness
    skills.poll.return_value = {'status': status}
    graph.run(initial(phase='wait', job_id='job-1'))
    assert snapshots[-1]['status'] == 'failed'
    skills.analyze.assert_not_called()
    skills.submit.assert_not_called()


def test_cancel_before_side_effect(harness):
    graph, skills, _ = harness
    graph.check_cancelled = lambda: True
    with pytest.raises(Cancelled):
        graph.run(initial())
    skills.analyze.assert_not_called()


def test_cancel_during_submit_cancels_new_child(harness):
    graph, skills, _ = harness
    def submit(state):
        graph.check_cancelled = lambda: True
        return 'job-created'
    skills.submit.side_effect = submit
    with pytest.raises(Cancelled):
        graph.run(initial(phase='submit'))
    assert skills.cancel.call_args.args[0]['job_id'] == 'job-created'


def test_deadline_stops_child(harness):
    graph, skills, snapshots = harness
    graph.run(initial(deadline=0))
    skills.cancel.assert_called_once()
    assert snapshots[-1]['error'] == 'researchTask.timeout'


def test_unsaved_answer_does_not_launch_experiment(harness):
    graph, skills, snapshots = harness
    skills.analyze.return_value = report(history_saved=False)
    graph.run(initial())
    assert snapshots[-1]['status'] == 'attention'
    assert snapshots[-1]['report']['conversation'][0]['content'] == 'Analysis'
    skills.submit.assert_not_called()


@pytest.mark.parametrize('change', [
    {'run_id': True}, {'run_id': 0}, {'run_id': '1'}, {'goal': ''}, {'goal': 'x' * 4001},
    {'validate': 'true'}, {'budget': 'NaN'}, {'budget': 'Infinity'}, {'budget': -1},
    {'budget': 10001}, {'model': {}}, {'reasoning_choice': []},
])
def test_invalid_request_rejected_before_model_resolution(change, monkeypatch):
    resolver = Mock()
    monkeypatch.setattr(service, 'resolve', resolver)
    with pytest.raises(ValueError):
        service.validate_request({'run_id': 1, 'goal': 'test', **change})
    resolver.assert_not_called()


def test_capability_adapter_reuses_failed_job_without_retry(monkeypatch):
    from app.services.copilot_agent.skills import ResearchSkills, backtest_research
    monkeypatch.setattr(backtest_research, 'find_experiment', lambda *args: {'jobId': 'existing-failed-job'})
    submit = Mock()
    monkeypatch.setattr(backtest_research, 'submit_experiment', submit)
    state = initial(report_id=3, proposal={'id': 'a'})
    assert ResearchSkills().submit(state) == 'existing-failed-job'
    submit.assert_not_called()
