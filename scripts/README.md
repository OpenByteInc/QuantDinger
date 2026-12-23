# Repository Scripts

These scripts are backend and repository maintenance helpers. Frontend build and
i18n tooling belongs in the separate `QuantDinger-Vue` repository.

The end-user installers live at the repository root:

| Script | Purpose |
| --- | --- |
| [Desktop launcher](../docs/deployment/DESKTOP_LAUNCHER.md) | Double-click entry points and cold backups for local Docker Desktop installs. Run `python /path/to/scripts/launcher/package.py` from the desired output directory. The only optional argument is the literal `assets/launcher` for the website checkout. |
| `../install.sh` | Interactive Linux/macOS one-command installer. |
| `../install.ps1` | Interactive Windows PowerShell one-command installer. |

| Script | Purpose | Status |
| --- | --- | --- |
| `generate-secret-key.ps1` | Generate a secure `SECRET_KEY` and update the unified `.env` on Windows. | Keep |
| `generate-secret-key.sh` | Generate a secure `SECRET_KEY` and update the unified `.env` on macOS/Linux. | Keep |
| `bootstrap_env.py` | Create or safely upgrade `.env`, generate missing credentials, and preserve existing database access. | Keep |
| `sync_env.py` | Add missing keys from `.env.example` without overwriting existing values. | Keep |
| `bump_version.py` | Update the repo-root `VERSION` and `backend_api_python/VERSION` fallback files. | Keep |
| [`contribute.py`](../docs/llm-guides/README.md) | Print a contribution guide and run task-specific checks on request. | Keep |
| `check_docs.py` | Validate documentation structure, links, assets, and README translation alignment. | Keep |
| `check_mojibake.py` | Detect common text-encoding corruption in tracked files. | Keep |
| `check_version.py` | Verify version fallback files stay aligned; used by CI. | Keep |

## README translations

`README.md` is the source for the ten localized root READMEs. Update their content
together, keep command blocks and explicit section anchors unchanged, and use
existing Chinese guide counterparts where available. Run `python scripts/check_docs.py`
to check headings, links, images, commands, and the source revision marker.

After reviewing a translation against the English source, update its first-line
`README source: sha256:` marker to the SHA-256 of the UTF-8 source with LF line
endings. The digest can be obtained without external services:

```bash
python -c "from pathlib import Path; from hashlib import sha256; print(sha256(Path('README.md').read_text(encoding='utf-8').encode('utf-8')).hexdigest())"
```

The marker records the reviewed source revision; it does not certify translation
quality. Review meaning and terminology as well as the automated checks.

## Backend maintenance tools

The tools below live in [`backend_api_python/scripts/`](../backend_api_python/scripts/).
They are operational utilities, not normal application startup steps. Review the
script and its arguments before use. Database repair tools require a backup and
an explicit target; some write immediately rather than offering a dry run.

| Scripts | Purpose and scope |
| --- | --- |
| `backend_quality_check.py`, `check_requirements_lock.py`, `check_production_config.py` | Static quality, dependency-lock consistency, and production configuration validation. |
| `export_openapi.py`, `validate_strategy_v2_catalog.py` | API export and strategy catalog validation. |
| `build_default_cn_hk_universe_seed.py`, `build_default_global_universe_seed.py`, `generate_market_symbols_seed_sql.py` | Reproducible seed generation; inspect generated files before applying them. |
| `sync_market_symbols.py`, `refresh_public_universe_snapshots.py`, `backfill_public_universe_history.py`, `import_fundamental_snapshots.py` | Import or refresh market, universe, and fundamental data. These can write persistent data. |
| `audit_strategy_runtime.py`, `audit_macd_kdj_run.py` | Runtime and MACD/KDJ run diagnostics; the latter has strategy-specific assumptions. |
| `benchmark_grid_replay.py`, `stress_backtest_engine_v2.py` | Replay benchmarks and backtest load diagnostics. |
| `probe_crypto_history_pagination.py`, `verify_crypto_kline_matrix.py`, `verify_moex.py` | Live data-source diagnostics requiring network access. |
| `exchange_smoke_test.py`, `verify_grid_fill_sync.py` | Exchange and fill-sync diagnostics; review account and order settings before execution. |
| `migrate_canonical_symbols.py`, `migrate_robot_v2_capital_scaling.py`, `backfill_zero_trades.py`, `reconcile_grid_phantom_ledger.py` | Targeted data repairs; default to preview and require `--apply` to write. |
| `repair_strategy_source_contracts.py` | Repairs saved strategy contracts; use `--dry-run` to preview. |
| `backfill_marketplace_strategy_contracts.py` | Backfills marketplace contracts and writes directly. |
| `run_calibration.py`, `run_reflection_task.py` | Explicit calibration and reflection jobs; inspect provider and job configuration first. |

Versioned database upgrades belong in
[`backend_api_python/migrations/`](../backend_api_python/migrations/), not in ad hoc
source-rewriting utilities.
