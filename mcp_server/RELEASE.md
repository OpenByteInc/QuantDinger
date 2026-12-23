# Release quantdinger-mcp to PyPI

## 0.9.2 — Match the GitHub organization namespace

The 80 tools, permissions and runtime behavior are unchanged from 0.9.0.
The [registry manifest](server.json) describes the PyPI stdio package. The
English package README includes the matching ownership marker. Preserve the
exact spelling of `OpenByteInc` in both files. GitHub OIDC grants a
[case-sensitive namespace](https://github.com/modelcontextprotocol/registry/issues/689).
Version 0.9.1 used a lowercase organization name.

1. Keep both manifest versions in sync with `pyproject.toml` and `__version__`.
   From `mcp_server/`, run `mcp-publisher validate` before publication.
2. After publishing to PyPI, verify that the release description contains the
   exact [PyPI ownership marker](https://modelcontextprotocol.io/registry/package-types).
3. The [registry workflow](../.github/workflows/publish-mcp-registry.yml)
   checks the manifest on `main` after changes and every six hours. To sync
   immediately after a PyPI release, run **Publish to MCP Registry** in
   GitHub Actions on `main`. Only a missing version with a matching public
   package is published via [GitHub OIDC](https://modelcontextprotocol.io/registry/github-actions).
   No PyPI or GitHub token needs to be stored for this workflow.
4. Run `python registry_check.py --verify` from `mcp_server/` to check the
   [public entry](https://registry.modelcontextprotocol.io/?q=io.github.OpenByteInc%2Fquantdinger).
   A missing PyPI version waits for the next run. Existing active versions
   are skipped. For metadata changes, release a new version.

## Previous release: 0.9.0

Published on [PyPI](https://pypi.org/project/quantdinger-mcp/0.9.0/). Both public
downloads were independently verified against the local build using SHA-256.

Expand two read-only tools while keeping all 80 tool names and their no-argument behavior.
`runtime_overview` now supports system, assets, runtime and local orders views, including
live/paper and symbol filters on assets. `list_portfolio_positions(overview=True)`
requests consolidated live holdings. These views require a matching Agent Gateway
and unrestricted market and instrument read access. Legacy counts or manual lists
cannot substitute for the requested snapshot.

## Previous release: 0.8.0

Published on [PyPI](https://pypi.org/project/quantdinger-mcp/0.8.0/) on 2026-12-07 with a universal wheel and source archive. Both public downloads were verified against the release artifacts.

Add explicit parameter batches, frozen backtest evidence, filtered history and saved-run comparisons. The 80-tool surface does not invoke platform AI for these operations. Ordinary per-candidate backtest pricing applies; read-only evidence and comparisons do not execute or charge. Deploy the matching backend and backtest workers.

## Previous release: 0.7.0

Align the MCP surface with the factor laboratory and Strategy Evolution. The 77
registered tools include full-period and optional segmented research, owned custom
factors, bounded evolution with explicit AI billing consent, saved result pagination,
canonical asset capabilities, stored fundamentals and model usage statements.
Backtests accept owned source versions. Venue identity is preserved in price/K-line
requests. Stop commands expose worker acknowledgement and polling.

Quick orders now stop before submission if the identity lookup fails or does not
return a boolean paper-only status. The tool requires R+T; explicit live-order
confirmation is checked against the verified identity. Regression coverage includes
permission failures, timeouts, malformed responses and paper/live confirmations.

Remove `cancel_open_paper_orders`: its previous implementation invoked the full
emergency stop, including T-token revocation. Clients must explicitly use
`emergency_stop_trading` for that operation. Deploy the matching backend before using
the new tools; MCP package installation alone does not add gateway routes.

## Previous release: 0.6.2

Disable inferred output schemas for heterogeneous gateway responses. On Python
3.10, FastMCP inferred an `Any` return as a required `result` wrapper and rejected
our explicit error `CallToolResult` before it reached the client. Error results
retain `isError=true`, redacted text, and structured details; successful responses
remain unwrapped JSON text. CI now completes every Python matrix job even when
one version fails, and regression tests cover both tool schemas and success payloads.

## Previous release: 0.6.1

Health probes now report MCP protocol errors for HTTP failures, timeouts, connection failures, and malformed or unsuccessful health responses. Error details still pass through the redaction contract. The accompanying backend patch fixes idempotency row counts, Alpaca account snapshots, and best-effort futures quotes; deploying the MCP package alone does not update the backend.

## Previous release: 0.6.0

Gateway HTTP errors, application errors, validation failures, and confirmation denials now return MCP `isError=true` while preserving redacted structured details. All 58 tools declare read-only, destructive, idempotent, and open-world hints. Write hints remain conservatively non-idempotent so clients cannot infer that retries against older gateways are safe. Confirmation and server-side permission checks remain required.

## Previous release: 0.5.0

This release expands MCP to complete research, strategy authoring, backtest, broker observation, notification, and safety-gated trading workflows. It adds atomic idempotency, distributed quotas, job cancellation, notional caps, and an emergency stop.

## Publishing checklist

Never upload an already published version. Review both
[English](README.md) and [Chinese](README_CN.md) tool inventories and the paired
Agent setup guides when changing tools, scopes or defaults.

Before uploading:

- configure and test a distinct `QUANTDINGER_MCP_AUTH_TOKEN` for every public HTTP deployment;
- verify the Strategy API V2 source, compile, backtest, and stopped-deployment workflow;
- rebuild in a fresh temporary directory so no older artifacts are included.

```powershell
cd mcp_server

# 1. Install build tools (once)
py -3.13 -m pip install -e ".[dev]"

# 2. Tests
py -3.13 -m pytest tests/ -q

# 3. Clean old artifacts (optional)
Remove-Item -Recurse -Force dist, build -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force src\quantdinger_mcp.egg-info -ErrorAction SilentlyContinue

# 4. Build
py -3.13 -m build

# 5. Upload (Twine prompts for the PyPI token without echoing it)
py -3.13 -m twine upload --username __token__ dist/quantdinger_mcp-0.9.2*

# 6. Verify
pip install --upgrade "quantdinger-mcp==0.9.2"
quantdinger-mcp
```

Linux / macOS upload:

```bash
cd mcp_server
pip install -e ".[dev]"
python -m pytest tests/ -q
rm -rf dist build src/*.egg-info
python -m build
python -m twine upload --username __token__ dist/quantdinger_mcp-0.9.2*
```

## Notes

- Upload **only** the intended new version's files from `dist/`; never reuse a published version.
- PyPI token: Account settings -> API tokens -> scope `quantdinger-mcp` or entire account.
- After publish: restart Cursor MCP or `pip install --upgrade quantdinger-mcp`.
