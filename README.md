<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — Open-Source AI Quant Research Platform</strong></p>
  <p>Turn a market idea into a strategy you can test and run.</p>
  <p><em>Research with AI → Build in Python → Backtest → Paper trade → Go live</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <strong><a href="README.md">English</a></strong> ·
  <a href="README_CN.md">简体中文</a> ·
  <a href="README_TW.md">繁體中文</a> ·
  <a href="README_JA.md">日本語</a> ·
  <a href="README_KO.md">한국어</a> ·
  <a href="README_DE.md">Deutsch</a> ·
  <a href="README_FR.md">Français</a> ·
  <a href="README_RU.md">Русский</a> ·
  <a href="README_AR.md">العربية</a> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">Try QuantDinger</a> · <a href="https://youtu.be/y9EiCZSaIt0">Watch the demo</a> · <a href="#quick-start">Self-host</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[Overview](#overview) · [Product tour](#watch-quantdinger-in-action) · [Quick start](#quick-start) · [AI agents and MCP](#ai-agents-and-mcp) · [Documentation](#documentation) · [Community and support](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## Product tour

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="Product tour" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">Watch the product tour on YouTube</a>
</p>

<a id="overview"></a>

## Overview

QuantDinger brings AI research, indicators, Strategy API V2, backtesting, and trading operations into one workspace. The operator controls deployment, strategy code, data connections, and broker credentials.

- **AI research:** market analysis, news, fundamentals, and conversational research with configurable model providers.
- **Indicators and strategies:** Python authoring, server-side backtests, saved results, and a [community library](library/) of ready-to-copy [indicators](library/indicators/) and [strategies](library/strategies/).
- **Factor Lab:** point-in-time universe panels, factor comparison, time-ordered holdouts, out-of-sample diagnostics, and cost-aware scoring.
- **Strategy evolution:** random, grid, and TPE parameter search, walk-forward validation, a final blind holdout, and robustness diagnostics. Results compare parameter stability; they do not predict returns.
- **Execution:** paper and live workflows, order reconciliation, risk controls, notifications, and monitoring. Availability depends on the broker, instrument, account permissions, and market-data entitlement.
- **Signal-only virtual accounts:** Practice with virtual orders, fills, positions, PnL, and an equity curve without sending orders to a broker.
- **Access:** desktop web, mobile H5, Web API, Agent Gateway, and MCP. Desktop and mobile source are maintained in separate repositories.

<a id="quick-start"></a>

## Quick start

### Prebuilt installation

Install Docker with Compose v2 first. This path does not require Node.js or a local Python environment. See the [installation overview](docs/getting-started/INSTALLATION.md) for platform requirements.

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

The installer asks for administrator credentials, generates secrets, and starts the container stack. Open the web client and follow the [30-minute quickstart](docs/getting-started/QUICKSTART_30_MINUTES.md).

| Service | Local address |
| --- | --- |
| Desktop web | <http://127.0.0.1:8888> |
| Mobile H5 | <http://127.0.0.1:8889> |
| API health | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace:** the [Marketplace delivery](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari) provisions a single-node stack. Software has no fee; AWS infrastructure charges apply. Read the [AWS deployment guide](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md).

<details>
<summary>Source checkout</summary>

### Source checkout

Python 3 is needed for environment setup; application services run in Docker. On Windows, use `python` instead of `python3`.

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

Before starting, set `ADMIN_USER`, `ADMIN_PASSWORD`, and optional `ADMIN_EMAIL` in `.env`. Bootstrap generates independent database, signing, and credential-encryption secrets and preserves existing values.

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## AI agents and MCP

Bring your AI assistant into your quant workflow. Connect Cursor, Claude Code, or Codex through MCP to research markets, develop strategies, run backtests, and compare results. Broker credentials stay on your server.

[MCP server](mcp_server/README.md) · [MCP setup](docs/agent/MCP_SETUP.md) · [Agent quickstart](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## Documentation

The [documentation index](docs/README.md) links to English and Chinese guides for platform-specific installation, configuration, integrations, backup, troubleshooting, and development.

| Task | Guide |
| --- | --- |
| Install and configure | [Installation](docs/getting-started/INSTALLATION.md) · [Configuration](docs/deployment/CONFIGURATION_REFERENCE.md) |
| Write indicators and strategies | [Indicators](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| Use APIs and agents | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| Operate and recover | [Backup and restore](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [Upgrade and rollback](docs/deployment/UPGRADE_ROLLBACK.md) |
| Contribute safely | [Architecture](docs/architecture/README.md) · [Security policy](SECURITY.md) |

<details>
<summary>For developers: architecture, source layout, and checks</summary>

<a id="architecture"></a>

## Architecture

HTTP, trading control, closed-bar evaluation, scheduling, and finite background jobs have separate process owners. PostgreSQL stores durable business state; Kafka carries runtime events. Cache Redis and job Redis serve different reliability requirements.

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

Trusted workers own credentials and order submission. Untrusted indicator and strategy code runs in credential-free sandbox children; execution fails closed if required Linux confinement cannot be activated. Read the [architecture overview](docs/architecture/README.md), [process roles](docs/architecture/PROCESS_ROLES_AND_TASKS.md), and [scaling guide](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md). The [editable diagram](docs/screenshots/architecture-v5.svg) is included.

<a id="repository-layout"></a>

## Repository layout

This repository contains the backend, workers, deployment assets, documentation, community library, and MCP package. [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue) owns the desktop client; [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile) owns mobile H5 and native clients. Compose uses their published images.

```text
QuantDinger/
├── backend_api_python/
│   ├── app/
│   │   ├── routes/
│   │   ├── services/
│   │   ├── openapi/
│   │   ├── commands/
│   │   ├── workers/
│   │   ├── tasks/
│   │   ├── data_sources/
│   │   └── data_providers/
│   ├── migrations/
│   ├── scripts/
│   └── tests/
├── library/
│   ├── indicators/
│   └── strategies/
├── mcp_server/
├── docs/
├── deploy/
├── ops/
├── scripts/
├── .github/workflows/
├── docker-compose*.yml
├── install.sh / install.ps1
└── VERSION
```

| Location | Purpose |
| --- | --- |
| `backend_api_python/app/` | HTTP routes, service workflows, schemas, data adapters, and worker entrypoints |
| `backend_api_python/migrations/` | Versioned database schema and seed data |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | Backend tests, maintenance, and diagnostics |
| `library/` | Community indicator and strategy examples |
| `mcp_server/` | MCP package, tool contracts, and tests |
| `docs/` | Product, deployment, API, trading, and architecture guides |
| `deploy/`, `ops/` | Deployment assets, dashboards, and alert configuration |
| `scripts/` | Setup, version, encoding, and documentation checks |

Detailed package ownership: [backend guide](backend_api_python/README.md), [module boundaries](docs/architecture/MODULE_BOUNDARIES.md), and [extension guide](docs/architecture/EXTENSION_GUIDE.md).

<a id="development"></a>

## Development

Use Python 3.12 and follow [DEVELOPMENT.md](DEVELOPMENT.md) to create a virtual environment and install development dependencies. From the repository root, run the relevant checks:

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

For integration and release checks, see the [testing policy](docs/getting-started/TESTING.md). HTTP changes must update OpenAPI artifacts and contract tests according to the [API conventions](docs/architecture/API_CONVENTIONS.md).

</details>

<a id="contributing"></a>

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) and the [public roadmap](ROADMAP.md). Keep changes focused and include verification. Community indicators and strategies belong in `library/`, with chart-preview or backtest evidence. See the [library contribution requirements](library/README.md#contributing).

<a id="community-and-support"></a>

## Community and support

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

For bugs and feature requests, open a [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues). Report vulnerabilities privately using [SECURITY.md](SECURITY.md). Commercial licensing, branding, and deployment support: [support@quantdinger.com](mailto:support@quantdinger.com).

<a id="sponsors"></a>

## Sponsors

Thank you to Atlas Cloud for AI inference support, Amazon Web Services for cloud infrastructure support, and OpenAI for open-source development tooling support. Open Byte Inc. has joined NVIDIA Inception.

<table>
  <tr>
    <td align="center" width="33.33%">
      <a href="https://www.atlascloud.ai/?utm_source=github&utm_medium=link&utm_campaign=quantdinger">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="https://www.atlascloud.ai/logo-white.svg">
          <img src="https://www.atlascloud.ai/logo.svg" alt="Atlas Cloud" width="176" align="middle">
        </picture>
      </a>
      <br><br>
      <strong>Atlas Cloud</strong>
      <br>
      <sub>AI inference</sub>
    </td>
    <td align="center" width="33.33%">
      <a href="https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="https://a0.awsstatic.com/libra-css/images/logos/aws_smile-header-desktop-en-white_59x35.png">
          <img src="https://upload.wikimedia.org/wikipedia/commons/9/93/Amazon_Web_Services_Logo.svg" alt="Amazon Web Services" width="72" align="middle">
        </picture>
      </a>
      <br><br>
      <strong>Amazon Web Services</strong>
      <br>
      <sub>Cloud infrastructure</sub>
    </td>
    <td align="center" width="33.33%">
      <a href="https://openai.com/">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="docs/badges/openai-wordmark-white.svg">
          <img src="docs/badges/openai-wordmark-black.svg" alt="OpenAI" width="220" align="middle">
        </picture>
      </a>
      <br><br>
      <strong>OpenAI</strong>
      <br>
      <sub>Open-source development tooling</sub>
    </td>
  </tr>
</table>

  <p>
    <a href="https://www.nvidia.com/en-us/startups/" title="Open Byte Inc. has joined NVIDIA Inception">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/badges/nvidia-inception-member-dark.png">
        <img src="docs/badges/nvidia-inception-member.png" alt="NVIDIA Inception Program" width="64" align="middle">
      </picture>
    </a>
    &nbsp;&nbsp;
    <strong>NVIDIA Inception</strong>
  </p>

<sub>OpenAI and its logo are trademarks of OpenAI. Their inclusion acknowledges support and does not imply product certification or endorsement.</sub>

<a id="license-and-responsible-use"></a>

## License and responsible use

Backend code is licensed under [Apache License 2.0](LICENSE). Desktop and mobile repositories have their own source-available licenses. The QuantDinger name and branding belong to Open Byte Inc.; trademark use follows [TRADEMARKS.md](TRADEMARKS.md). Third-party components retain their own licenses; see the [dependency policy](docs/security/DEPENDENCY_POLICY.md).

Open Byte Inc. maintains [OpenChain conformance evidence](docs/compliance/README.md) for its defined management-program scope; this is not independent certification of the software. Use QuantDinger only for lawful research and compliant trading. Operators are responsible for applicable laws, market-data terms, and broker rules. The software provides no investment, legal, or tax advice and is provided under its applicable license terms.

> Live trading can submit real orders. Start with paper trading and review the [trading safety guide](docs/trading/LIVE_TRADING_SAFETY.md). AI output, backtests, and examples do not guarantee future results.

<details>
<summary>Quality and security</summary>

<p>
    <a href="https://codecov.io/gh/OpenByteInc/QuantDinger"><img src="https://codecov.io/gh/OpenByteInc/QuantDinger/branch/main/graph/badge.svg" alt="Codecov"></a>
    <a href="https://scorecard.dev/viewer/?uri=github.com/OpenByteInc/QuantDinger"><img src="https://api.scorecard.dev/projects/github.com/OpenByteInc/QuantDinger/badge" alt="OpenSSF Scorecard"></a>
    <a href="https://www.bestpractices.dev/projects/15860"><img src="https://www.bestpractices.dev/projects/15860/baseline" alt="OpenSSF Baseline"></a>
    <a href="https://www.bestpractices.dev/projects/15860"><img src="https://www.bestpractices.dev/projects/15860/badge" alt="OpenSSF Best Practices"></a>
    <a href="https://sonarcloud.io/summary/new_code?id=OpenByteInc_QuantDinger"><img src="https://sonarcloud.io/api/project_badges/measure?project=OpenByteInc_QuantDinger&metric=alert_status" alt="SonarQube Cloud Quality Gate"></a>
    <a href="https://api.reuse.software/info/github.com/OpenByteInc/QuantDinger"><img src="https://api.reuse.software/badge/github.com/OpenByteInc/QuantDinger" alt="REUSE status"></a>
    <a href="docs/compliance/OPENCHAIN_ISO_5230_SELF_ASSESSMENT.md" title="Open Byte Inc. OpenChain ISO/IEC 5230 conformant program"><img src="https://img.shields.io/badge/OpenChain_ISO%2FIEC_5230-conformant-0B6B53?style=flat-square" alt="OpenChain ISO/IEC 5230 conformant"></a>
    <a href="docs/compliance/OPENCHAIN_ISO_18974_SELF_ASSESSMENT.md" title="Open Byte Inc. OpenChain ISO/IEC 18974 conformant program"><img src="https://img.shields.io/badge/OpenChain_ISO%2FIEC_18974-conformant-0B6B53?style=flat-square" alt="OpenChain ISO/IEC 18974 conformant"></a>
    <img src="docs/badges/python-3.12.svg" alt="Python 3.12">
    <img src="https://img.shields.io/badge/PostgreSQL-18-4169E1?style=flat-square&logo=postgresql&logoColor=white" alt="PostgreSQL 18">
    <img src="https://img.shields.io/badge/Redis-8-DC382D?style=flat-square&logo=redis&logoColor=white" alt="Redis 8">
    <img src="docs/badges/docker-compose.svg" alt="Docker Compose">
</p>

</details>

<a id="acknowledgements"></a>

## Acknowledgements

Built with the following open-source projects and their communities. This list is not a complete dependency or license inventory; retain applicable copyright, license, NOTICE, and source-availability obligations when redistributing.

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

The name QuantDinger is a tribute to [Erwin Schrödinger](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger).
