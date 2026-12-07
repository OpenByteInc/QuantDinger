<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — 开源 AI 量化投研平台</strong></p>
  <p>把市场想法，变成可以验证和运行的交易策略。</p>
  <p><em>AI 投研 → Python 策略 → 回测验证 → 模拟交易 → 实盘运行</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <strong><a href="README_CN.md">简体中文</a></strong> ·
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

  <p><strong><a href="https://ai.quantdinger.com">在线体验</a> · <a href="https://youtu.be/y9EiCZSaIt0">观看演示</a> · <a href="#quick-start">自行部署</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[产品概览](#overview) · [产品演示](#watch-quantdinger-in-action) · [快速开始](#quick-start) · [AI Agent 与 MCP](#ai-agents-and-mcp) · [文档](#documentation) · [社区与支持](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## 产品演示

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="产品演示" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">在 YouTube 观看产品演示</a>
</p>

<a id="overview"></a>

## 产品概览

QuantDinger 将 AI 投研、指标、Strategy API V2、回测与交易运维整合到一个工作空间。部署、策略代码、数据连接和券商凭证由运营者掌控。

- **AI 投研：**市场分析、新闻、基本面与对话式研究，可配置模型供应商。
- **指标与策略：**Python 开发、服务端回测、结果保存，以及提供即用型[指标](library/indicators/)和[策略](library/strategies/)的[社区代码库](library/)。
- **因子实验室：**点时成分股面板、因子比较、按时间划分的留出集、样本外诊断与考虑成本的评分。
- **策略进化：**随机、网格和 TPE 参数搜索，滚动前推验证、最终盲测集与稳健性诊断。结果用于比较参数稳定性，不预测收益。
- **交易执行：**模拟与实盘流程、订单对账、风控、通知及监控。可用能力取决于券商、标的、账户权限与行情授权。
- **仅通知虚拟账户：** 用虚拟订单、成交、持仓、盈亏和净值曲线验证策略，无需向券商提交订单。
- **访问入口：**桌面网页、移动 H5、Web API、Agent Gateway 和 MCP。桌面端与手机端源码在独立仓库维护。

<a id="quick-start"></a>

## 快速开始

### 预构建镜像安装

先安装 Docker 和 Compose v2。此方式不需要 Node.js 或本地 Python 环境。各平台要求见[安装总览](docs/getting-started/INSTALLATION_CN.md)。

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

安装器会要求设置管理员凭证、生成密钥并启动容器。打开网页端后，按[30 分钟快速上手](docs/getting-started/QUICKSTART_30_MINUTES_CN.md)完成首次使用。

| 服务 | 本地地址 |
| --- | --- |
| 桌面网页 | <http://127.0.0.1:8888> |
| 移动 H5 | <http://127.0.0.1:8889> |
| API 健康检查 | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace：**[Marketplace 交付方式](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari)提供单节点部署。软件免费，AWS 基础设施收费。参阅[AWS 部署指南](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT_CN.md)。

<details>
<summary>从源码部署</summary>

### 从源码部署

环境初始化需要 Python 3；应用服务在 Docker 中运行。Windows 下请用 `python` 替代 `python3`。

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

启动前在 `.env` 中设置 `ADMIN_USER`、`ADMIN_PASSWORD` 和可选的 `ADMIN_EMAIL`。初始化工具会生成独立的数据库、签名与凭证加密密钥，并保留已有配置。

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## AI Agent 与 MCP

让你的 AI 助手加入量化工作流。通过 MCP 连接 Cursor、Claude Code 或 Codex，研究市场、开发策略、运行回测并比较结果。券商凭证始终保留在你的服务器上。

[MCP 服务](mcp_server/README.md) · [MCP 配置](docs/agent/MCP_SETUP_CN.md) · [Agent 快速上手](docs/agent/AGENT_QUICKSTART_CN.md)

<a id="documentation"></a>

## 文档

[文档索引](docs/README.md)提供中英文指南入口，涵盖各平台安装、配置、集成、备份、排错与开发。

| 任务 | 指南 |
| --- | --- |
| 安装与配置 | [安装](docs/getting-started/INSTALLATION_CN.md) · [配置](docs/deployment/CONFIGURATION_REFERENCE_CN.md) |
| 开发指标与策略 | [指标](docs/trading/INDICATOR_DEV_GUIDE_CN.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE_CN.md) |
| 使用 API 与 Agent | [Web API](docs/api/README_CN.md) · [Agent Gateway](docs/agent/README_CN.md) |
| 运维与恢复 | [备份与恢复](docs/deployment/BACKUP_RESTORE_MIGRATION_CN.md) · [升级与回滚](docs/deployment/UPGRADE_ROLLBACK_CN.md) |
| 安全参与贡献 | [架构](docs/architecture/README_CN.md) · [安全政策](SECURITY.md) |

<details>
<summary>开发者入口：架构、源码结构与检查</summary>

<a id="architecture"></a>

## 系统架构

HTTP、交易控制、K 线收盘求值、调度和有限后台任务分别由独立进程负责。PostgreSQL 保存持久业务状态，Kafka 传递运行时事件；缓存 Redis 与任务 Redis 承担不同的可靠性职责。

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

可信工作进程管理凭证和订单提交。不受信任的指标与策略代码在不含凭证的沙箱子进程中执行；无法启用必要的 Linux 隔离时拒绝执行。参阅[架构总览](docs/architecture/README_CN.md)、[进程职责](docs/architecture/PROCESS_ROLES_AND_TASKS.md)和[扩容指南](docs/deployment/DISTRIBUTED_RUNTIME_SCALING_CN.md)，并可使用[可编辑架构图](docs/screenshots/architecture-v5.svg)。

<a id="repository-layout"></a>

## 仓库结构

本仓库包含后端、工作进程、部署资源、文档、社区代码库和 MCP 包。[QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue)维护桌面端，[QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile)维护移动 H5 与原生客户端。Compose 使用它们发布的镜像。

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

| 位置 | 用途 |
| --- | --- |
| `backend_api_python/app/` | HTTP 路由、业务服务、契约、数据适配器与工作进程入口 |
| `backend_api_python/migrations/` | 版本化数据库结构与种子数据 |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | 后端测试、维护和诊断工具 |
| `library/` | 社区指标与策略示例 |
| `mcp_server/` | MCP 包、工具契约和测试 |
| `docs/` | 产品、部署、API、交易与架构指南 |
| `deploy/`, `ops/` | 部署资源、监控面板与告警配置 |
| `scripts/` | 环境初始化、版本、编码与文档检查 |

详细包职责见[后端指南](backend_api_python/README.md)、[模块边界](docs/architecture/MODULE_BOUNDARIES.md)和[扩展指南](docs/architecture/EXTENSION_GUIDE.md)。

<a id="development"></a>

## 开发

使用 Python 3.12，按 [DEVELOPMENT.md](DEVELOPMENT.md)创建虚拟环境并安装开发依赖。从仓库根目录运行相关检查：

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

集成测试与发布检查见[测试政策](docs/getting-started/TESTING.md)。HTTP 变更应按 [API 约定](docs/architecture/API_CONVENTIONS.md)同步 OpenAPI 文档和契约测试。

</details>

<a id="contributing"></a>

## 参与贡献

阅读[贡献指南](CONTRIBUTING.md)和[公开路线图](ROADMAP.md)。保持改动聚焦，并提供验证结果。社区指标与策略放在 `library/` 中，附上图表预览或回测证据。参阅[代码库贡献要求](library/README.md#contributing)。

<a id="community-and-support"></a>

## 社区与支持

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

错误或功能建议请提交 [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues)。漏洞请按 [SECURITY.md](SECURITY.md)私下报告。商业许可、品牌授权和部署支持：[support@quantdinger.com](mailto:support@quantdinger.com)。

<a id="sponsors"></a>

## 赞助商

感谢 Atlas Cloud 提供 AI 推理支持，Amazon Web Services 提供云基础设施支持，OpenAI 提供开源开发工具支持。Open Byte Inc. 已加入 NVIDIA Inception。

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
      <sub>AI 推理</sub>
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
      <sub>云基础设施</sub>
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
      <sub>开源开发工具</sub>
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

<sub>OpenAI 及其标志是 OpenAI 的商标。此处用于致谢支持，不代表产品认证或背书。</sub>

<a id="license-and-responsible-use"></a>

## 许可证与使用责任

后端代码采用 [Apache License 2.0](LICENSE)。桌面端和手机端各有独立的源码可用许可证。QuantDinger 名称与品牌属于 Open Byte Inc.，商标使用遵循 [TRADEMARKS.md](TRADEMARKS.md)。第三方组件仍适用各自许可证，参阅[依赖政策](docs/security/DEPENDENCY_POLICY.md)。

Open Byte Inc. 为所定义的管理程序范围维护 [OpenChain 合规证据](docs/compliance/README.md)，不代表软件经过独立认证。QuantDinger 仅用于合法研究与合规交易。运营者负责遵守适用法律、行情数据条款和券商规则。本软件不提供投资、法律或税务建议，并按适用许可证条款提供。

> 实盘交易会提交真实订单。请先使用模拟交易，并阅读[交易安全指南](docs/trading/LIVE_TRADING_SAFETY_CN.md)。AI 输出、回测和示例均不能保证未来收益。

<details>
<summary>质量与安全</summary>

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

## 致谢

本项目基于以下开源项目及其社区构建。此列表并非完整依赖或许可证清单；再分发时应保留适用的版权、许可证及 NOTICE，并履行源码提供义务。

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

QuantDinger 的名称致敬[埃尔温·薛定谔](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger)。
