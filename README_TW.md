<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — 開源 AI 量化投研平臺</strong></p>
  <p>把市場想法，變成可以驗證和執行的交易策略。</p>
  <p><em>AI 投研 → Python 策略 → 回測驗證 → 模擬交易 → 實盤執行</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <a href="README_CN.md">简体中文</a> ·
  <strong><a href="README_TW.md">繁體中文</a></strong> ·
  <a href="README_JA.md">日本語</a> ·
  <a href="README_KO.md">한국어</a> ·
  <a href="README_DE.md">Deutsch</a> ·
  <a href="README_FR.md">Français</a> ·
  <a href="README_RU.md">Русский</a> ·
  <a href="README_AR.md">العربية</a> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">線上體驗</a> · <a href="https://youtu.be/y9EiCZSaIt0">觀看演示</a> · <a href="#quick-start">自行部署</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[產品概覽](#overview) · [產品演示](#watch-quantdinger-in-action) · [快速開始](#quick-start) · [AI Agent 與 MCP](#ai-agents-and-mcp) · [文件](#documentation) · [社區與支持](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## 產品演示

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="產品演示" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">在 YouTube 觀看產品演示</a>
</p>

<a id="overview"></a>

## 產品概覽

QuantDinger 將 AI 投研、指標、Strategy API V2、回測與交易運維整合到一個工作空間。部署、策略程式碼、資料連接和券商憑證由運營者掌控。

- **AI 投研：**市場分析、新聞、基本面與對話式研究，可配置模型供應商。
- **指標與策略：**Python 開發、伺服器端回測、結果保存，以及提供即用型[指標](library/indicators/)和[策略](library/strategies/)的[社區程式碼庫](library/)。
- **因子實驗室：**點時成分股面板、因子比較、按時間劃分的留出集、樣本外診斷與考慮成本的評分。
- **策略進化：**隨機、網格和 TPE 參數搜索，滾動前推驗證、最終盲測集與穩健性診斷。結果用于比較參數穩定性，不預測收益。
- **交易執行：**模擬與實盤流程、訂單對賬、風控、通知及監控。可用能力取決于券商、標的、帳戶權限與行情授權。
- **僅通知虛擬帳戶：** 用虛擬訂單、成交、持倉、損益和淨值曲線驗證策略，無需向券商提交訂單。
- **訪問入口：**桌面網頁、移動 H5、Web API、Agent Gateway 和 MCP。桌面端與手機端源碼在獨立儲存庫維護。

<a id="quick-start"></a>

## 快速開始

### 預構建鏡像安裝

先安裝 Docker 和 Compose v2。此方式不需要 Node.js 或本地 Python 環境。各平臺要求見[安裝總覽](docs/getting-started/INSTALLATION_CN.md)。

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

安裝器會要求設置管理員憑證、生成密鑰并啟動容器。打開網頁端后，按[30 分鐘快速上手](docs/getting-started/QUICKSTART_30_MINUTES_CN.md)完成首次使用。

| 服務 | 本機位址 |
| --- | --- |
| 桌面網頁 | <http://127.0.0.1:8888> |
| 移動 H5 | <http://127.0.0.1:8889> |
| API 健康檢查 | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace：**[Marketplace 交付方式](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari)提供單節點部署。軟體免費，AWS 基礎設施收費。參閱[AWS 部署指南](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT_CN.md)。

<details>
<summary>從源碼部署</summary>

### 從源碼部署

環境初始化需要 Python 3；應用服務在 Docker 中運行。Windows 下請用 `python` 替代 `python3`。

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

啟動前在 `.env` 中設置 `ADMIN_USER`、`ADMIN_PASSWORD` 和可選的 `ADMIN_EMAIL`。初始化工具會生成獨立的資料庫、簽名與憑證加密密鑰，并保留已有配置。

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## AI Agent 與 MCP

讓你的 AI 助手加入量化工作流程。透過 MCP 連接 Cursor、Claude Code 或 Codex，研究市場、開發策略、執行回測並比較結果。券商憑證始終保留在你的伺服器上。

[MCP 服務](mcp_server/README.md) · [MCP 配置](docs/agent/MCP_SETUP_CN.md) · [Agent 快速上手](docs/agent/AGENT_QUICKSTART_CN.md)

<a id="documentation"></a>

## 文件

[文件索引](docs/README.md)提供中英文指南入口，涵蓋各平台安裝、設定、整合、備份、疑難排解與開發。

| 任務 | 指南 |
| --- | --- |
| 安裝與配置 | [安裝](docs/getting-started/INSTALLATION_CN.md) · [配置](docs/deployment/CONFIGURATION_REFERENCE_CN.md) |
| 開發指標與策略 | [指標](docs/trading/INDICATOR_DEV_GUIDE_CN.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE_CN.md) |
| 使用 API 與 Agent | [Web API](docs/api/README_CN.md) · [Agent Gateway](docs/agent/README_CN.md) |
| 運維與恢復 | [備份與恢復](docs/deployment/BACKUP_RESTORE_MIGRATION_CN.md) · [升級與回滾](docs/deployment/UPGRADE_ROLLBACK_CN.md) |
| 安全參與貢獻 | [架構](docs/architecture/README_CN.md) · [安全政策](SECURITY.md) |

<details>
<summary>開發者入口：架構、原始碼結構與檢查</summary>

<a id="architecture"></a>

## 系統架構

HTTP、交易控制、K 線收盤求值、調度和有限后臺任務分別由獨立進程負責。PostgreSQL 保存持久業務狀態，Kafka 傳遞運行時事件；緩存 Redis 與任務 Redis 承擔不同的可靠性職責。

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

可信工作進程管理憑證和訂單提交。不受信任的指標與策略程式碼在不含憑證的沙箱子進程中執行；無法啟用必要的 Linux 隔離時拒絕執行。參閱[架構總覽](docs/architecture/README_CN.md)、[進程職責](docs/architecture/PROCESS_ROLES_AND_TASKS.md)和[擴容指南](docs/deployment/DISTRIBUTED_RUNTIME_SCALING_CN.md)，并可使用[可編輯架構圖](docs/screenshots/architecture-v5.svg)。

<a id="repository-layout"></a>

## 儲存庫結構

本儲存庫包含后端、工作進程、部署資源、文件、社區程式碼庫和 MCP 包。[QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue)維護桌面端，[QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile)維護移動 H5 與原生客戶端。Compose 使用它們發布的鏡像。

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
| `backend_api_python/app/` | HTTP 路由、業務服務、契約、資料適配器與工作進程入口 |
| `backend_api_python/migrations/` | 版本化資料庫結構與種子資料 |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | 后端測試、維護和診斷工具 |
| `library/` | 社區指標與策略示例 |
| `mcp_server/` | MCP 包、工具契約和測試 |
| `docs/` | 產品、部署、API、交易與架構指南 |
| `deploy/`, `ops/` | 部署資源、監控面板與告警配置 |
| `scripts/` | 環境初始化、版本、編碼與文件檢查 |

詳細包職責見[后端指南](backend_api_python/README.md)、[模塊邊界](docs/architecture/MODULE_BOUNDARIES.md)和[擴展指南](docs/architecture/EXTENSION_GUIDE.md)。

<a id="development"></a>

## 開發

使用 Python 3.12，按 [DEVELOPMENT.md](DEVELOPMENT.md)創建虛擬環境并安裝開發依賴。從儲存庫根目錄運行相關檢查：

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

集成測試與發布檢查見[測試政策](docs/getting-started/TESTING.md)。HTTP 變更應按 [API 約定](docs/architecture/API_CONVENTIONS.md)同步 OpenAPI 文件和契約測試。

</details>

<a id="contributing"></a>

## 參與貢獻

閱讀[貢獻指南](CONTRIBUTING.md)和[公開路線圖](ROADMAP.md)。保持改動聚焦，并提供驗證結果。社區指標與策略放在 `library/` 中，附上圖表預覽或回測證據。參閱[程式碼庫貢獻要求](library/README.md#contributing)。

<a id="community-and-support"></a>

## 社區與支持

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

錯誤或功能建議請提交 [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues)。漏洞請按 [SECURITY.md](SECURITY.md)私下報告。商業許可、品牌授權和部署支持：[support@quantdinger.com](mailto:support@quantdinger.com)。

<a id="sponsors"></a>

## 贊助商

感謝 Atlas Cloud 提供 AI 推理支持，Amazon Web Services 提供云基礎設施支持，OpenAI 提供開源開發工具支持。Open Byte Inc. 已加入 NVIDIA Inception。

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
      <sub>云基礎設施</sub>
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
      <sub>開源開發工具</sub>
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

<sub>OpenAI 及其標志是 OpenAI 的商標。此處用于致謝支持，不代表產品認證或背書。</sub>

<a id="license-and-responsible-use"></a>

## 許可證與使用責任

后端程式碼采用 [Apache License 2.0](LICENSE)。桌面端和手機端各有獨立的源碼可用許可證。QuantDinger 名稱與品牌屬于 Open Byte Inc.，商標使用遵循 [TRADEMARKS.md](TRADEMARKS.md)。第三方組件仍適用各自許可證，參閱[依賴政策](docs/security/DEPENDENCY_POLICY.md)。

Open Byte Inc. 為所定義的管理程序范圍維護 [OpenChain 合規證據](docs/compliance/README.md)，不代表軟體經過獨立認證。QuantDinger 僅用于合法研究與合規交易。運營者負責遵守適用法律、行情資料條款和券商規則。本軟體不提供投資、法律或稅務建議，并按適用許可證條款提供。

> 實盤交易會提交真實訂單。請先使用模擬交易，并閱讀[交易安全指南](docs/trading/LIVE_TRADING_SAFETY_CN.md)。AI 輸出、回測和示例均不能保證未來收益。

<details>
<summary>品質與安全</summary>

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

## 致謝

本項目基于以下開源項目及其社區構建。此列表并非完整依賴或許可證清單；再分發時應保留適用的版權、許可證及 NOTICE，并履行源碼提供義務。

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

QuantDinger 的名稱致敬[埃爾溫·薛定諤](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger)。
