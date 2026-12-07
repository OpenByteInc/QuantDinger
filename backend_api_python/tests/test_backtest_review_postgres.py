"""Opt-in persistence checks; all writes are confined to a disposable schema."""
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from app.services import backtest_review as review
from app.services.strategy_review_evidence import source_context
from app.utils.db_postgres import PostgresCursor


@unittest.skipUnless(os.environ.get('QD_TEST_POSTGRES_DSN'), 'Isolated PostgreSQL DSN required')
class BacktestReviewPostgres(unittest.TestCase):
    def test_migration_roundtrip_and_pair_isolation(self):
        dsn = os.environ['QD_TEST_POSTGRES_DSN']
        schema = 'qd_backtest_review_test_' + uuid4().hex
        admin = psycopg2.connect(dsn)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))

        @contextmanager
        def connect():
            native = psycopg2.connect(dsn)
            try:
                with native.cursor() as cur:
                    cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
                yield SimpleNamespace(cursor=lambda: PostgresCursor(native.cursor(cursor_factory=RealDictCursor)),
                                      commit=native.commit)
            finally:
                native.close()

        try:
            with connect() as db:
                cur = db.cursor()
                migration = (Path(__file__).parents[1] / 'migrations/20261206_backtest_ai_review.sql').read_text()
                cur.execute(migration)
                cur.execute(migration)
                db.commit()
            service = review.BacktestReviewService()
            source = source_context('def on_bar(ctx):\n    return 1', {})
            service.runs = SimpleNamespace(get_run=lambda user_id, run_id: {
                'id': run_id, 'status': 'success', 'code_hash': source['hash'],
                'result': {'aiSourceContext': source}, 'params': {}})
            llm = SimpleNamespace(provider='test', get_default_model=lambda _: 'fixture',
                                  safe_call_llm=lambda **kwargs: {'answer': 'Fixture answer 10%.'})
            with patch.object(review, 'get_db_connection', connect), patch.object(review, 'LLMService', return_value=llm), \
                    patch.object(review, 'current_receipt', return_value={'total_tokens': 42, 'charged_credits': '0.12'}):
                first = service.review(user_id=1, run_id=4, comparison_run_id=5, message='Compare')
                self.assertTrue(first['history_saved'])
                listed = service.history(1, 4, 5)
                self.assertEqual(listed[0]['id'], first['history_id'])
                loaded = service.history(1, 4, 5, first['history_id'])
                self.assertEqual(loaded['conversation'][-1]['ai_usage']['charged_credits'], '0.12')
                self.assertEqual(service.history(2, 4, 5), [])
                self.assertEqual(service.history(1, 4, 0), [])
                self.assertEqual(service.history(1, 5, 4), [])
                with self.assertRaisesRegex(ValueError, 'historyUnavailable'):
                    service.history(2, 4, 5, first['history_id'])
                second = service.review(user_id=1, run_id=4, comparison_run_id=5,
                                        parent_report_id=first['history_id'], message='Next')
                self.assertEqual(len(second['conversation']), 4)
                self.assertEqual(len(service.history(1, 4, 5, first['history_id'])['conversation']), 2)
        finally:
            with admin.cursor() as cur:
                cur.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
            admin.close()


if __name__ == '__main__':
    unittest.main()
