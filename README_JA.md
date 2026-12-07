<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — オープンソース AI クオンツリサーチ基盤</strong></p>
  <p>市場のアイデアを、検証して動かせる戦略へ。</p>
  <p><em>AI リサーチ → Python 戦略 → バックテスト → ペーパー取引 → 実取引</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <a href="README_CN.md">简体中文</a> ·
  <a href="README_TW.md">繁體中文</a> ·
  <strong><a href="README_JA.md">日本語</a></strong> ·
  <a href="README_KO.md">한국어</a> ·
  <a href="README_DE.md">Deutsch</a> ·
  <a href="README_FR.md">Français</a> ·
  <a href="README_RU.md">Русский</a> ·
  <a href="README_AR.md">العربية</a> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">オンラインで試す</a> · <a href="https://youtu.be/y9EiCZSaIt0">デモを見る</a> · <a href="#quick-start">セルフホスト</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[概要](#overview) · [製品デモ](#watch-quantdinger-in-action) · [クイックスタート](#quick-start) · [AI エージェントと MCP](#ai-agents-and-mcp) · [ドキュメント](#documentation) · [コミュニティとサポート](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## 製品デモ

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="製品デモ" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">YouTube で製品デモを見る</a>
</p>

<a id="overview"></a>

## 概要

QuantDinger は AI リサーチ、指標、Strategy API V2、バックテスト、取引運用を一つの環境に統合します。デプロイ、戦略コード、データ接続、ブローカー認証情報は運用者が管理します。

- **AI リサーチ：**市場分析、ニュース、ファンダメンタルズ、対話型調査。モデルプロバイダーを設定できます。
- **指標と戦略：**Python 開発、サーバー側バックテスト、結果保存。[コミュニティライブラリ](library/)にはコピーして使える[指標](library/indicators/)と[戦略](library/strategies/)があります。
- **Factor Lab：**時点整合性のある構成銘柄パネル、因子比較、時系列ホールドアウト、サンプル外診断、コストを考慮した評価。
- **戦略進化：**ランダム・グリッド・TPE 探索、ウォークフォワード検証、最終ブラインドホールドアウト、頑健性診断。パラメータの安定性を比較するもので、収益を予測しません。
- **取引執行：**ペーパー・実取引、注文照合、リスク管理、通知、監視。利用可否はブローカー、銘柄、口座権限、相場データ契約に依存します。
- **シグナル専用仮想口座：** ブローカーへ注文せず、仮想注文・約定・建玉・損益・資産曲線で戦略を試せます。
- **アクセス：**デスクトップ Web、モバイル H5、Web API、Agent Gateway、MCP。クライアントのソースは別リポジトリで管理します。

<a id="quick-start"></a>

## クイックスタート

### ビルド済みイメージでインストール

Docker と Compose v2 を先に用意してください。Node.js やローカル Python は不要です。要件は[インストール概要](docs/getting-started/INSTALLATION.md)を参照してください。

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

インストーラーが管理者認証情報の設定、秘密鍵の生成、コンテナ起動を行います。Web 画面を開き、[30 分クイックスタート](docs/getting-started/QUICKSTART_30_MINUTES.md)へ進んでください。

| サービス | ローカルアドレス |
| --- | --- |
| デスクトップ Web | <http://127.0.0.1:8888> |
| モバイル H5 | <http://127.0.0.1:8889> |
| API ヘルスチェック | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace：**[Marketplace 版](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari)は単一ノード構成です。ソフトウェアは無料ですが AWS インフラ費用が発生します。[AWS 導入ガイド](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md)を参照。

<details>
<summary>ソースからデプロイ</summary>

### ソースからデプロイ

環境初期化には Python 3 が必要です。サービスは Docker 内で動きます。Windows では `python3` の代わりに `python` を使用します。

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

起動前に `.env` の `ADMIN_USER`、`ADMIN_PASSWORD`、任意の `ADMIN_EMAIL` を設定してください。初期化ツールは独立した DB・署名・認証情報暗号化の秘密値を生成し、既存値を保持します。

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## AI エージェントと MCP

AI アシスタントをクオンツの作業環境へ。MCP で Cursor、Claude Code、Codex を接続し、市場調査、戦略開発、バックテスト、結果比較を行えます。ブローカー認証情報は自分のサーバーに留まります。

[MCP サーバー](mcp_server/README.md) · [MCP 設定](docs/agent/MCP_SETUP.md) · [Agent 入門](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## ドキュメント

[ドキュメント索引](docs/README.md)から、各プラットフォームの導入・設定・連携・バックアップ・問題解決・開発に関する英語と中国語のガイドへ進めます。

| 作業 | ガイド |
| --- | --- |
| 導入と設定 | [インストール](docs/getting-started/INSTALLATION.md) · [設定](docs/deployment/CONFIGURATION_REFERENCE.md) |
| 指標と戦略の開発 | [指標](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| API と Agent | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| 運用と復旧 | [バックアップと復旧](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [更新とロールバック](docs/deployment/UPGRADE_ROLLBACK.md) |
| 安全な貢献 | [設計](docs/architecture/README.md) · [セキュリティ方針](SECURITY.md) |

<details>
<summary>開発者向け：設計・ソース構成・検証</summary>

<a id="architecture"></a>

## アーキテクチャ

HTTP、取引制御、確定足の評価、スケジュール、有限のバックグラウンド処理は別プロセスが担当します。PostgreSQL は永続業務状態、Kafka は実行時イベントを扱います。キャッシュ Redis とジョブ Redis は異なる信頼性要件を持ちます。

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

信頼されたワーカーが認証情報と注文送信を管理します。信頼されていない指標・戦略コードは認証情報のない子サンドボックスで動作し、必要な Linux 隔離が使えなければ実行を拒否します。[概要](docs/architecture/README.md)、[プロセスの役割](docs/architecture/PROCESS_ROLES_AND_TASKS.md)、[スケーリング](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md)、[編集可能な図](docs/screenshots/architecture-v5.svg)を参照してください。

<a id="repository-layout"></a>

## リポジトリ構成

このリポジトリはバックエンド、ワーカー、デプロイ資産、ドキュメント、ライブラリ、MCP を含みます。デスクトップは [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue)、モバイル H5・ネイティブは [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile)で管理します。Compose は公開済みイメージを使用します。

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

| 場所 | 用途 |
| --- | --- |
| `backend_api_python/app/` | HTTP ルート、業務サービス、スキーマ、データアダプター、ワーカー入口 |
| `backend_api_python/migrations/` | DB スキーマとシードデータのバージョン管理 |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | バックエンドのテスト・保守・診断 |
| `library/` | コミュニティ指標と戦略の例 |
| `mcp_server/` | MCP パッケージ、ツール契約、テスト |
| `docs/` | 製品・デプロイ・API・取引・設計ガイド |
| `deploy/`, `ops/` | デプロイ資産、ダッシュボード、アラート |
| `scripts/` | 環境初期化、バージョン、文字コード、文書の検証 |

詳細は[バックエンドガイド](backend_api_python/README.md)、[モジュール境界](docs/architecture/MODULE_BOUNDARIES.md)、[拡張ガイド](docs/architecture/EXTENSION_GUIDE.md)を参照。

<a id="development"></a>

## 開発

Python 3.12 を使用し、[DEVELOPMENT.md](DEVELOPMENT.md)に従って仮想環境と開発依存関係を準備します。リポジトリのルートから必要な検証を実行してください：

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

統合・リリース検証は[テスト方針](docs/getting-started/TESTING.md)を参照。HTTP 変更時は [API 規約](docs/architecture/API_CONVENTIONS.md)に従い OpenAPI と契約テストを更新します。

</details>

<a id="contributing"></a>

## 貢献

[貢献ガイド](CONTRIBUTING.md)と[公開ロードマップ](ROADMAP.md)を確認してください。変更範囲を絞り、検証結果を添付します。指標・戦略は `library/` に配置し、チャート表示またはバックテストの証拠を添えます。[ライブラリの貢献要件](library/README.md#contributing)を参照。

<a id="community-and-support"></a>

## コミュニティとサポート

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

不具合・提案は [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues)へ。脆弱性は [SECURITY.md](SECURITY.md)に従って非公開で報告してください。商用ライセンス・ブランド・導入支援：[support@quantdinger.com](mailto:support@quantdinger.com)。

<a id="sponsors"></a>

## スポンサー

AI 推論を支援する Atlas Cloud、クラウド基盤を支援する Amazon Web Services、開発ツールを支援する OpenAI に感謝します。Open Byte Inc. は NVIDIA Inception に参加しています。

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
      <sub>AI 推論</sub>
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
      <sub>クラウド基盤</sub>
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
      <sub>オープンソース開発ツール</sub>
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

<sub>OpenAI とそのロゴは OpenAI の商標です。支援への謝辞であり、製品の認証や推奨を意味しません。</sub>

<a id="license-and-responsible-use"></a>

## ライセンスと利用責任

バックエンドは [Apache License 2.0](LICENSE)です。デスクトップとモバイルにはそれぞれソース公開型の独自ライセンスがあります。名称とブランドは Open Byte Inc. に帰属し、[TRADEMARKS.md](TRADEMARKS.md)に従います。第三者コンポーネントは各自のライセンスを維持します。[依存関係方針](docs/security/DEPENDENCY_POLICY.md)を参照。

Open Byte Inc. は定義された管理プログラムの範囲で [OpenChain 適合証拠](docs/compliance/README.md)を維持しており、ソフトウェアの独立認証ではありません。合法的な研究と適法な取引にのみ使用してください。法律、データ契約、ブローカー規則の遵守は運用者の責任です。投資・法律・税務助言は提供せず、適用ライセンス条件に基づき提供されます。

> 実取引では実際の注文が送信されます。まずペーパー取引を使い、[取引安全ガイド](docs/trading/LIVE_TRADING_SAFETY.md)を確認してください。AI 出力、バックテスト、例は将来の成果を保証しません。

<details>
<summary>品質とセキュリティ</summary>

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

## 謝辞

以下のオープンソースプロジェクトとコミュニティに支えられています。完全な依存関係・ライセンス一覧ではありません。再配布時は著作権・ライセンス・NOTICE・ソース提供義務を守ってください。

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

QuantDinger の名前は[エルヴィン・シュレーディンガー](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger)への敬意を表しています。
