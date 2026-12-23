import ast
from pathlib import Path


def test_market_sync_routes_are_one_off_by_default():
    source = (Path(__file__).parents[1] / 'app' / 'routes' / 'fundamental_sync.py').read_text(encoding='utf-8')
    tree = ast.parse(source)
    defaults = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != 'get' or len(node.args) != 2:
            continue
        if isinstance(node.args[0], ast.Constant) and node.args[0].value == 'auto_update':
            defaults.append(node.args[1].value)
    assert defaults == [False]


def test_market_sync_opt_in_migration_only_pauses_schedules():
    migration = (Path(__file__).parents[1] / 'migrations' / '20261206_market_data_sync_opt_in.sql').read_text(encoding='utf-8')
    assert 'SET enabled = false' in migration
    assert 'qd_fundamental_sync_schedules' in migration
    assert 'DROP TABLE' not in migration.upper()


def test_fundamental_sync_surface_is_market_only():
    routes = (Path(__file__).parents[1] / 'app' / 'routes' / 'fundamental_sync.py').read_text(encoding='utf-8')
    factor_routes = (Path(__file__).parents[1] / 'app' / 'routes' / 'factors.py').read_text(encoding='utf-8')
    for source in (routes, factor_routes):
        assert '/fundamentals/universe' not in source
        assert 'UniverseFundamentals' not in source
    assert '/fundamentals/market/' in routes
