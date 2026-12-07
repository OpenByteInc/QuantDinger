<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — 오픈 소스 AI 퀀트 리서치 플랫폼</strong></p>
  <p>시장의 아이디어를 검증하고 실행할 수 있는 전략으로 바꾸세요.</p>
  <p><em>AI 리서치 → Python 전략 → 백테스트 → 모의거래 → 실거래</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <a href="README_CN.md">简体中文</a> ·
  <a href="README_TW.md">繁體中文</a> ·
  <a href="README_JA.md">日本語</a> ·
  <strong><a href="README_KO.md">한국어</a></strong> ·
  <a href="README_DE.md">Deutsch</a> ·
  <a href="README_FR.md">Français</a> ·
  <a href="README_RU.md">Русский</a> ·
  <a href="README_AR.md">العربية</a> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">온라인 체험</a> · <a href="https://youtu.be/y9EiCZSaIt0">데모 보기</a> · <a href="#quick-start">직접 호스팅</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[개요](#overview) · [제품 데모](#watch-quantdinger-in-action) · [빠른 시작](#quick-start) · [AI 에이전트와 MCP](#ai-agents-and-mcp) · [문서](#documentation) · [커뮤니티와 지원](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## 제품 데모

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="제품 데모" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">YouTube에서 제품 데모 보기</a>
</p>

<a id="overview"></a>

## 개요

QuantDinger는 AI 리서치, 지표, Strategy API V2, 백테스트와 거래 운영을 통합합니다. 배포, 전략 코드, 데이터 연결 및 브로커 자격 증명은 운영자가 관리합니다.

- **AI 리서치:** 설정 가능한 모델 공급자를 통한 시장 분석, 뉴스, 펀더멘털 및 대화형 조사.
- **지표와 전략:** Python 개발, 서버 백테스트, 결과 저장. [커뮤니티 라이브러리](library/)에서 바로 복사할 수 있는 [지표](library/indicators/)와 [전략](library/strategies/)를 제공합니다.
- **Factor Lab:** 시점 기준 구성 종목 패널, 팩터 비교, 시간순 홀드아웃, 표본 외 진단 및 비용을 고려한 평가.
- **전략 진화:** 무작위·그리드·TPE 탐색, 워크포워드 검증, 최종 블라인드 홀드아웃 및 강건성 진단. 매개변수의 안정성을 비교하며 수익을 예측하지 않습니다.
- **거래 실행:** 모의·실거래, 주문 대사, 위험 통제, 알림과 모니터링. 지원 범위는 브로커, 상품, 계정 권한 및 시세 이용 권한에 따라 다릅니다.
- **신호 전용 가상 계정:** 브로커에 주문하지 않고 가상 주문, 체결, 포지션, 손익 및 자산 곡선으로 전략을 연습하세요.
- **접근:** 데스크톱 웹, 모바일 H5, Web API, Agent Gateway와 MCP. 클라이언트 소스는 별도 저장소에서 관리합니다.

<a id="quick-start"></a>

## 빠른 시작

### 사전 빌드 이미지 설치

Docker와 Compose v2를 먼저 설치하세요. Node.js나 로컬 Python은 필요하지 않습니다. 플랫폼 요건은 [설치 개요](docs/getting-started/INSTALLATION.md)를 참고하세요.

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

설치 프로그램이 관리자 자격 증명을 요청하고 비밀 값을 생성한 뒤 컨테이너를 시작합니다. 웹 화면을 열고 [30분 빠른 시작](docs/getting-started/QUICKSTART_30_MINUTES.md)을 따르세요.

| 서비스 | 로컬 주소 |
| --- | --- |
| 데스크톱 웹 | <http://127.0.0.1:8888> |
| 모바일 H5 | <http://127.0.0.1:8889> |
| API 상태 확인 | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace:** [Marketplace 배포](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari)는 단일 노드 구성을 제공합니다. 소프트웨어는 무료이며 AWS 인프라 비용은 발생합니다. [AWS 배포 가이드](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md)를 참고하세요.

<details>
<summary>소스에서 배포</summary>

### 소스에서 배포

환경 초기화에는 Python 3가 필요하며 서비스는 Docker에서 실행됩니다. Windows에서는 `python3` 대신 `python`을 사용하세요.

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

시작 전에 `.env`에서 `ADMIN_USER`, `ADMIN_PASSWORD` 및 선택 사항인 `ADMIN_EMAIL`을 설정하세요. 초기화 도구는 독립된 DB·서명·자격 증명 암호화 비밀 값을 생성하고 기존 값은 보존합니다.

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## AI 에이전트와 MCP

AI 어시스턴트를 퀀트 작업에 연결하세요. MCP로 Cursor, Claude Code 또는 Codex를 연결해 시장 조사, 전략 개발, 백테스트 및 결과 비교를 수행합니다. 브로커 자격 증명은 자신의 서버에 남습니다.

[MCP 서버](mcp_server/README.md) · [MCP 설정](docs/agent/MCP_SETUP.md) · [Agent 빠른 시작](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## 문서

[문서 색인](docs/README.md)에서 플랫폼별 설치, 설정, 연동, 백업, 문제 해결 및 개발에 관한 영어와 중국어 가이드를 찾을 수 있습니다.

| 작업 | 가이드 |
| --- | --- |
| 설치와 설정 | [설치](docs/getting-started/INSTALLATION.md) · [설정](docs/deployment/CONFIGURATION_REFERENCE.md) |
| 지표와 전략 작성 | [지표](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| API와 Agent 사용 | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| 운영과 복구 | [백업과 복구](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [업그레이드와 롤백](docs/deployment/UPGRADE_ROLLBACK.md) |
| 안전한 기여 | [아키텍처](docs/architecture/README.md) · [보안 정책](SECURITY.md) |

<details>
<summary>개발자 안내: 아키텍처, 소스 구조, 검사</summary>

<a id="architecture"></a>

## 아키텍처

HTTP, 거래 제어, 마감 봉 평가, 스케줄링 및 유한한 백그라운드 작업은 별도 프로세스가 담당합니다. PostgreSQL은 영구 업무 상태를, Kafka는 런타임 이벤트를 처리합니다. 캐시 Redis와 작업 Redis는 신뢰성 요건이 다릅니다.

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

신뢰된 워커가 자격 증명과 주문 제출을 담당합니다. 신뢰되지 않은 지표·전략 코드는 자격 증명이 없는 자식 샌드박스에서 실행하며, 필수 Linux 격리가 불가능하면 실행을 거부합니다. [아키텍처 개요](docs/architecture/README.md), [프로세스 역할](docs/architecture/PROCESS_ROLES_AND_TASKS.md), [확장 가이드](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md) 및 [편집 가능한 도식](docs/screenshots/architecture-v5.svg)을 참고하세요.

<a id="repository-layout"></a>

## 저장소 구조

이 저장소는 백엔드, 워커, 배포 자산, 문서, 커뮤니티 라이브러리와 MCP 패키지를 포함합니다. [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue)는 데스크톱을, [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile)은 모바일 H5 및 네이티브 클라이언트를 관리합니다. Compose는 게시된 이미지를 사용합니다.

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

| 위치 | 용도 |
| --- | --- |
| `backend_api_python/app/` | HTTP 라우트, 업무 서비스, 스키마, 데이터 어댑터 및 워커 진입점 |
| `backend_api_python/migrations/` | 버전 관리되는 DB 스키마와 시드 데이터 |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | 백엔드 테스트, 유지보수 및 진단 |
| `library/` | 커뮤니티 지표와 전략 예제 |
| `mcp_server/` | MCP 패키지, 도구 계약 및 테스트 |
| `docs/` | 제품, 배포, API, 거래 및 아키텍처 가이드 |
| `deploy/`, `ops/` | 배포 자산, 대시보드 및 알림 설정 |
| `scripts/` | 환경 초기화, 버전, 인코딩 및 문서 검사 |

자세한 책임 구분은 [백엔드 가이드](backend_api_python/README.md), [모듈 경계](docs/architecture/MODULE_BOUNDARIES.md), [확장 가이드](docs/architecture/EXTENSION_GUIDE.md)를 참고하세요.

<a id="development"></a>

## 개발

Python 3.12를 사용하고 [DEVELOPMENT.md](DEVELOPMENT.md)에 따라 가상 환경과 개발 의존성을 준비하세요. 저장소 루트에서 관련 검사를 실행합니다:

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

통합·릴리스 검사는 [테스트 정책](docs/getting-started/TESTING.md)을 참고하세요. HTTP 변경 시 [API 규약](docs/architecture/API_CONVENTIONS.md)에 따라 OpenAPI와 계약 테스트도 갱신해야 합니다.

</details>

<a id="contributing"></a>

## 기여

[기여 가이드](CONTRIBUTING.md)와 [공개 로드맵](ROADMAP.md)을 읽으세요. 변경 범위를 좁게 유지하고 검증 결과를 포함하세요. 지표와 전략은 `library/`에 두고 차트 미리보기나 백테스트 근거를 첨부합니다. [라이브러리 기여 요건](library/README.md#contributing)을 참고하세요.

<a id="community-and-support"></a>

## 커뮤니티와 지원

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

오류·기능 제안은 [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues)로 제출하세요. 취약점은 [SECURITY.md](SECURITY.md)에 따라 비공개로 신고하세요. 상업 라이선스, 브랜드 및 배포 지원: [support@quantdinger.com](mailto:support@quantdinger.com).

<a id="sponsors"></a>

## 후원사

AI 추론을 지원하는 Atlas Cloud, 클라우드 인프라를 지원하는 Amazon Web Services, 오픈 소스 개발 도구를 지원하는 OpenAI에 감사드립니다. Open Byte Inc.는 NVIDIA Inception에 참여합니다.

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
      <sub>AI 추론</sub>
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
      <sub>클라우드 인프라</sub>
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
      <sub>오픈 소스 개발 도구</sub>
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

<sub>OpenAI와 그 로고는 OpenAI의 상표입니다. 지원에 대한 감사 표시이며 제품 인증이나 보증을 의미하지 않습니다.</sub>

<a id="license-and-responsible-use"></a>

## 라이선스와 사용 책임

백엔드는 [Apache License 2.0](LICENSE)을 사용합니다. 데스크톱과 모바일은 각각 별도의 소스 공개형 라이선스를 적용합니다. QuantDinger 이름과 브랜드는 Open Byte Inc.에 속하며 [TRADEMARKS.md](TRADEMARKS.md)를 따릅니다. 제삼자 구성 요소는 각자의 라이선스를 유지합니다. [의존성 정책](docs/security/DEPENDENCY_POLICY.md)을 참고하세요.

Open Byte Inc.는 정의된 관리 프로그램 범위에서 [OpenChain 적합성 근거](docs/compliance/README.md)를 유지하며, 이는 소프트웨어의 독립 인증이 아닙니다. 합법적 연구와 규정을 준수하는 거래에만 사용하세요. 법률, 데이터 약관 및 브로커 규칙 준수는 운영자 책임입니다. 투자·법률·세무 조언을 제공하지 않으며 해당 라이선스 조건에 따라 제공됩니다.

> 실거래는 실제 주문을 제출합니다. 모의거래부터 시작하고 [거래 안전 가이드](docs/trading/LIVE_TRADING_SAFETY.md)를 확인하세요. AI 출력, 백테스트 및 예제는 미래 성과를 보장하지 않습니다.

<details>
<summary>품질과 보안</summary>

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

## 감사의 말

다음 오픈 소스 프로젝트와 커뮤니티를 기반으로 합니다. 전체 의존성·라이선스 목록은 아니며, 재배포 시 저작권, 라이선스, NOTICE 및 소스 제공 의무를 준수해야 합니다.

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

QuantDinger라는 이름은 [에르빈 슈뢰딩거](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger)에게 바치는 경의입니다.
