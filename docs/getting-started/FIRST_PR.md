# Open your first QuantDinger pull request

[简体中文](FIRST_PR_CN.md) · [Contribution policy](../../CONTRIBUTING.md) · [Development setup](../../DEVELOPMENT.md)

For a small documentation fix, you need a GitHub account, Git, Python 3.12 and an editor. You can work without an AI assistant, model key, trading account or running services.

## 1. Pick one change

Start with a typo, a broken link or a step you could not reproduce. For example, compare the [English](FIRST_RUN.md) and [Chinese](FIRST_RUN_CN.md) first-run guides and fix one discrepancy if you find one. Check existing issues and PRs first.

For roadmap tasks, follow the [claim process](../../CONTRIBUTING.md) before starting. Agree on a scoped issue or RFC first for public API changes, execution-critical work, migrations or new runtime dependencies.

## 2. Fork and create a branch

[Fork QuantDinger](https://github.com/OpenByteInc/QuantDinger/fork) on GitHub. Replace `YOUR-USERNAME` with your GitHub handle. Clone your fork and branch from its up-to-date `main`.

```sh
git clone https://github.com/YOUR-USERNAME/QuantDinger.git
cd QuantDinger
git switch -c docs/first-run-fix
```

## 3. Edit and verify

Make the correction in your editor. Keep both language editions consistent. From the repository root, run the documentation check and inspect your changes.

```sh
python scripts/check_docs.py
git diff --check
git diff
```

The checks should exit successfully. If a link fails, check the filename, case and relative path from the document. Confirm the revised instruction works by following it yourself.

For code contributions, use the [testing guide](TESTING.md) to install dependencies and run the tests for your change. For example, run `python -m pytest tests/test_factor_registry.py -q` from `backend_api_python/` for a factor change. For [library submissions](../../library/README.md), include a chart preview for an indicator or compilation and backtest evidence for a strategy.

## 4. Sign off and open the PR

Stage only files you changed. Adjust these paths and the commit message to match your fix. Check the staged diff for credentials and private data. Use `-s` on every commit to certify the [DCO](../../CONTRIBUTING.md#developer-certificate-of-origin).

```sh
git add -- docs/getting-started/FIRST_RUN.md docs/getting-started/FIRST_RUN_CN.md
git diff --cached
git commit -s -m "docs: clarify the first-run instructions"
git log -1 --format=%B
```

Confirm the log contains `Signed-off-by:` before pushing to your fork.

```sh
git push -u origin docs/first-run-fix
```

On GitHub choose **Compare & pull request** from your fork's branch into **OpenByteInc/QuantDinger → main**. Use the [PR template](../../.github/PULL_REQUEST_TEMPLATE.md) to describe the problem, fix, commands, results and checks you skipped. Respond to review by pushing signed-off commits to the same branch.

If you prefer a [coding assistant](../llm-guides/README.md), the same testing, sign-off and human review requirements apply.
