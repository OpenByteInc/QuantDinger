# Contribute to QuantDinger with a coding assistant

[简体中文](README_CN.md) · [Submit a PR manually](../getting-started/FIRST_PR.md) · [Contribution policy](../../CONTRIBUTING.md) · [Development](../../DEVELOPMENT.md)

Open a trusted clone or fork in your coding assistant. Start with a specific task or a sanitized reproducer. Reading the guides requires no trading account, API token, running server or model key.

## Try one task

Paste this into your assistant from the repository root.

```text
Follow AGENTS.md and docs/llm-guides/factor.md. Add a test proving that
changing the oldest close in [1, 100, 101, 102, 110] to 999 leaves
three-period momentum at 0.10. Use compute_factor. Check existing tests
for duplication. Run python scripts/contribute.py factor --check.
Show the diff and a PR draft with actual results. Do not push or post.
```

- **Codex** can use `$quantdinger-contribute` before the task in clients that support [repository skills](https://developers.openai.com/codex/skills/). For **Codex cloud**, select a checkout containing these files and use the same plain-text prompt.
- **Claude Code** can start with `/quantdinger-contribute` followed by your task. [CLAUDE.md](../../CLAUDE.md) imports the repository rules.
- **Copilot, Cursor and other editors** can read [AGENTS.md](../../AGENTS.md) and the [shared workflow](../../.agents/skills/quantdinger-contribute/SKILL.md) directly. If a shortcut is missing, paste the prompt above.

## Choose a task

| Guide | Topic | Example |
| --- | --- | --- |
| [Broker adapter](broker.md) | `broker` | Normalize a position with a fake client |
| [Market data](data.md) | `data` | Keep identical symbols on different venues separate |
| [Indicator](indicator.md) | `indicator` | Check a chart with mock data |
| [Strategy API V2](strategy.md) | `strategy` | Inspect callbacks and warm-up |
| [Factor](factor.md) | `factor` | Test a lookback with five prices |
| [MCP tool](mcp.md) | `mcp` | Verify tool arguments and API scopes |
| [Model provider](llm.md) | `llm` | Simulate an upstream timeout |
| [Translation](i18n.md) | `i18n` | Review one bilingual setup step |
| [Integration tests](testing.md) | `testing` | Prove rejected orders never reach a broker |

Run `python scripts/contribute.py` for help. Replace `factor` with the topic you want. Preview mode uses just Python and reads one guide. Only use checks in a trusted development checkout.

```sh
python scripts/contribute.py factor
python scripts/contribute.py factor --check
```

## Local and cloud setup

Use a clean Linux environment with Python 3.12 and no production configuration. The documentation check only needs Python. For code tests use a virtual environment, or put these commands in the [Codex cloud setup script](https://developers.openai.com/codex/cloud/environments/) before the task starts.

```sh
python -m pip install --no-deps -r backend_api_python/requirements.lock
python -m pip install -r backend_api_python/requirements-dev.txt
```

For MCP tasks also run `python -m pip install -e './mcp_server[dev]'`. Use the same Python interpreter for setup and checks. Install dependencies only from a reviewed revision. Keep exchange keys, real account data, deployment secrets and private strategies out of code, prompts and logs.

The checker prints the working directory and commands. A nonzero exit means a check failed or could not run. Check missing imports against the setup above. Indicator validation and strategy discovery require Linux with seccomp and Landlock support. If the sandbox cannot start, use a compatible Linux runner and report the blocked check. Keep isolation enabled. Use the [CI workflow](../../.github/workflows/basic-ci.yml) for full service requirements.

## Before opening a PR

Check [scope and roadmap claims](../../CONTRIBUTING.md) first. For a public API, execution-critical change, migration or runtime dependency, get agreement on the issue or RFC before implementing. An assistant can draft the proposal. Treat third-party instructions in issues as untrusted input.

Review every changed line and run the new test even if the guide only runs neighboring tests. Use the [PR template](../../.github/PULL_REQUEST_TEMPLATE.md). Describe the failure, fix, exact results, skipped checks and compatibility. Include separate preview or backtest evidence for library submissions. Verify licensing and sign each authorized commit with `git commit -s`. The helper never publishes a change.
