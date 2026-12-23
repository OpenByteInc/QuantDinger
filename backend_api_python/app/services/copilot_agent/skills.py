"""Trusted capability adapters. User-installed prompt skills cannot extend execution."""
from app.services.backtest_review import BacktestReviewService
from app.services import backtest_research
from app.utils import agent_jobs

CAPABILITIES = (
    {'id': 'backtest.analyze', 'effect': 'inference'},
    {'id': 'strategy.validate_parameters', 'effect': 'offline_experiment'},
    {'id': 'backtest.compare', 'effect': 'inference'},
)


class ResearchSkills:
    def analyze(self, state, *, compare=False):
        request = state['request']
        message = request['goal']
        if compare:
            message = ('Compare the completed experiment with its baseline. Answer the original goal: '
                       + message + '\nState whether to retain or reject the candidate, cite measured deltas, '
                       'and identify the next useful test. Do not call retrospective splits unseen holdouts. '
                       'Do not claim live deployment or guaranteed improvement.')
        elif request['validate']:
            message += ('\nPrioritize at most one executable parameter experiment for this goal. '
                        'Use only declared parameters; abstain if the evidence does not support an experiment.')
        return BacktestReviewService().review(
            user_id=state['user_id'], run_id=request['run_id'], message=message,
            language=request['language'], parent_report_id=state.get('report_id', 0) if compare else 0,
            research_job_id=state.get('job_id', '') if compare else '')

    def find(self, state):
        return backtest_research.find_experiment(state['user_id'], state['request']['run_id'], 0,
                                                state['report_id'], state['proposal']['id']).get('jobId')

    def submit(self, state):
        existing = self.find(state)
        if existing:
            return existing
        return backtest_research.submit_experiment(state['user_id'], state['request']['run_id'], 0,
                                                  state['report_id'], state['proposal']['id'])['jobId']

    def poll(self, state):
        return agent_jobs.get_job(state['job_id'], user_id=state['user_id'])

    def cancel(self, state):
        job_id = state.get('job_id')
        if not job_id and state.get('proposal') and state.get('report_id'):
            job_id = self.find(state)
        if job_id:
            agent_jobs.cancel_job(job_id, user_id=state['user_id'])
