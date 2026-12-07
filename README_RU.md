<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — Открытая платформа количественных исследований с ИИ</strong></p>
  <p>Превратите рыночную идею в стратегию, которую можно проверить и запустить.</p>
  <p><em>ИИ-исследование → Python-стратегия → Бэктест → Учебная торговля → Реальная торговля</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <a href="README_CN.md">简体中文</a> ·
  <a href="README_TW.md">繁體中文</a> ·
  <a href="README_JA.md">日本語</a> ·
  <a href="README_KO.md">한국어</a> ·
  <a href="README_DE.md">Deutsch</a> ·
  <a href="README_FR.md">Français</a> ·
  <strong><a href="README_RU.md">Русский</a></strong> ·
  <a href="README_AR.md">العربية</a> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">Попробовать онлайн</a> · <a href="https://youtu.be/y9EiCZSaIt0">Смотреть демо</a> · <a href="#quick-start">Развернуть у себя</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[Обзор](#overview) · [Демонстрация](#watch-quantdinger-in-action) · [Быстрый старт](#quick-start) · [ИИ-агенты и MCP](#ai-agents-and-mcp) · [Документация](#documentation) · [Сообщество и поддержка](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## Демонстрация

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="Демонстрация" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">Смотреть обзор на YouTube</a>
</p>

<a id="overview"></a>

## Обзор

QuantDinger объединяет ИИ-исследования, индикаторы, Strategy API V2, бэктесты и торговые операции. Оператор контролирует развёртывание, код стратегий, подключения данных и учётные данные брокеров.

- **ИИ-исследования:** анализ рынков, новостей и фундаментальных данных, диалоговые исследования с настраиваемыми поставщиками моделей.
- **Индикаторы и стратегии:** Python, серверные бэктесты, сохранённые результаты и [библиотека сообщества](library/) с готовыми для копирования [индикаторами](library/indicators/) и [стратегиями](library/strategies/).
- **Factor Lab:** состав инструментов на соответствующую дату, сравнение факторов, хронологические контрольные выборки, вневыборочная диагностика и оценка с учётом затрат.
- **Эволюция стратегий:** случайный, сеточный и TPE-поиск, walk-forward-проверка, финальная слепая выборка и диагностика устойчивости. Сравнивает стабильность параметров, а не прогнозирует доходность.
- **Исполнение:** учебная и реальная торговля, сверка заявок, контроль риска, уведомления и мониторинг. Доступность зависит от брокера, инструмента, прав счёта и доступа к котировкам.
- **Виртуальные сигнальные счета:** Проверяйте стратегию на виртуальных заявках, исполнениях, позициях, прибыли/убытке и кривой капитала без отправки заявок брокеру.
- **Доступ:** настольный веб-клиент, мобильный H5, Web API, Agent Gateway и MCP. Исходники клиентов находятся в отдельных репозиториях.

<a id="quick-start"></a>

## Быстрый старт

### Установка готовых образов

Нужны Docker и Compose v2. Node.js и локальный Python для этого способа не требуются. См. [обзор установки](docs/getting-started/INSTALLATION.md).

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

Установщик запросит данные администратора, создаст секреты и запустит контейнеры. Откройте веб-клиент и следуйте [30-минутному руководству](docs/getting-started/QUICKSTART_30_MINUTES.md).

| Сервис | Локальный адрес |
| --- | --- |
| Настольный веб-клиент | <http://127.0.0.1:8888> |
| Мобильный H5 | <http://127.0.0.1:8889> |
| Проверка API | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace:** [вариант Marketplace](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari) разворачивает один узел. ПО бесплатно, инфраструктура AWS оплачивается. См. [руководство AWS](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md).

<details>
<summary>Развёртывание из исходников</summary>

### Развёртывание из исходников

Для подготовки среды нужен Python 3; сервисы работают в Docker. В Windows используйте `python` вместо `python3`.

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

До запуска задайте `ADMIN_USER`, `ADMIN_PASSWORD` и необязательный `ADMIN_EMAIL` в `.env`. Инициализация создаёт независимые секреты базы данных, подписи и шифрования учётных данных, сохраняя существующие значения.

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## ИИ-агенты и MCP

Подключите ИИ-помощника к количественным исследованиям. Cursor, Claude Code и Codex через MCP помогают изучать рынки, создавать стратегии, проводить бэктесты и сравнивать результаты. Учётные данные брокеров остаются на вашем сервере.

[MCP-сервер](mcp_server/README.md) · [настройку MCP](docs/agent/MCP_SETUP.md) · [быстрый старт Agent](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## Документация

[Указатель документации](docs/README.md) содержит английские и китайские руководства по установке, настройке, интеграциям, резервному копированию, диагностике и разработке.

| Задача | Руководство |
| --- | --- |
| Установка и настройка | [Установка](docs/getting-started/INSTALLATION.md) · [Настройка](docs/deployment/CONFIGURATION_REFERENCE.md) |
| Разработка индикаторов и стратегий | [Индикаторы](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| API и агенты | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| Эксплуатация и восстановление | [Копирование и восстановление](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [Обновление и откат](docs/deployment/UPGRADE_ROLLBACK.md) |
| Безопасное участие | [Архитектура](docs/architecture/README.md) · [Политика безопасности](SECURITY.md) |

<details>
<summary>Разработчикам: архитектура, исходники и проверки</summary>

<a id="architecture"></a>

## Архитектура

HTTP, управление торговлей, оценка закрытых свечей, планирование и конечные фоновые задачи разделены между процессами. PostgreSQL хранит постоянное бизнес-состояние, Kafka передаёт события. Redis для кеша и Redis для заданий имеют разные требования к надёжности.

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

Доверенные воркеры управляют секретами и отправкой заявок. Недоверенный код индикаторов и стратегий работает в дочерних песочницах без секретов; при отсутствии необходимой изоляции Linux запуск запрещён. См. [обзор](docs/architecture/README.md), [роли процессов](docs/architecture/PROCESS_ROLES_AND_TASKS.md), [масштабирование](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md) и [редактируемую схему](docs/screenshots/architecture-v5.svg).

<a id="repository-layout"></a>

## Структура репозитория

Здесь находятся backend, воркеры, развёртывание, документация, библиотека и MCP. [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue) содержит настольный клиент, [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile) — H5 и нативные приложения. Compose использует их опубликованные образы.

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

| Путь | Назначение |
| --- | --- |
| `backend_api_python/app/` | HTTP-маршруты, бизнес-сервисы, схемы, адаптеры данных и точки входа воркеров |
| `backend_api_python/migrations/` | Версионированные схемы БД и начальные данные |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | Тесты backend, обслуживание и диагностика |
| `library/` | Индикаторы и стратегии сообщества |
| `mcp_server/` | Пакет MCP, контракты инструментов и тесты |
| `docs/` | Руководства по продукту, развёртыванию, API, торговле и архитектуре |
| `deploy/`, `ops/` | Ресурсы развёртывания, панели и оповещения |
| `scripts/` | Настройка, проверки версий, кодировки и документации |

Подробнее: [backend](backend_api_python/README.md), [границы модулей](docs/architecture/MODULE_BOUNDARIES.md) и [расширения](docs/architecture/EXTENSION_GUIDE.md).

<a id="development"></a>

## Разработка

Используйте Python 3.12 и [DEVELOPMENT.md](DEVELOPMENT.md) для создания виртуальной среды и установки зависимостей разработки. Нужные проверки из корня репозитория:

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

Интеграционные и релизные проверки описаны в [политике тестирования](docs/getting-started/TESTING.md). HTTP-изменения должны обновлять OpenAPI и контрактные тесты согласно [правилам API](docs/architecture/API_CONVENTIONS.md).

</details>

<a id="contributing"></a>

## Участие

Прочитайте [CONTRIBUTING.md](CONTRIBUTING.md) и [публичный план](ROADMAP.md). Ограничивайте объём изменений и прикладывайте проверки. Индикаторы и стратегии размещайте в `library/` с графическим примером или результатом бэктеста. См. [требования библиотеки](library/README.md#contributing).

<a id="community-and-support"></a>

## Сообщество и поддержка

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

Ошибки и предложения: [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues). Уязвимости сообщайте приватно по [SECURITY.md](SECURITY.md). Коммерческие лицензии, бренд и помощь с развёртыванием: [support@quantdinger.com](mailto:support@quantdinger.com).

<a id="sponsors"></a>

## Спонсоры

Спасибо Atlas Cloud за ИИ-инференс, Amazon Web Services за облачную инфраструктуру и OpenAI за инструменты открытой разработки. Open Byte Inc. участвует в NVIDIA Inception.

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
      <sub>ИИ-инференс</sub>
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
      <sub>Облачная инфраструктура</sub>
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
      <sub>Инструменты открытой разработки</sub>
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

<sub>OpenAI и его логотип — товарные знаки OpenAI. Упоминание отмечает поддержку, а не сертификацию или одобрение продукта.</sub>

<a id="license-and-responsible-use"></a>

## Лицензия и ответственность

Backend распространяется по [Apache License 2.0](LICENSE). Клиенты имеют собственные лицензии с доступным исходным кодом. Имя и бренд принадлежат Open Byte Inc.; действует [TRADEMARKS.md](TRADEMARKS.md). Сторонние компоненты сохраняют свои лицензии; см. [политику зависимостей](docs/security/DEPENDENCY_POLICY.md).

Open Byte Inc. поддерживает [доказательства соответствия OpenChain](docs/compliance/README.md) в определённых рамках программы управления; это не независимая сертификация ПО. Только для законных исследований и торговли. За законы, условия данных и правила брокеров отвечает оператор. Инвестиционные, юридические и налоговые советы не предоставляются; действуют условия применимой лицензии.

> Реальная торговля может отправлять настоящие заявки. Начните с учебной торговли и изучите [руководство по безопасности](docs/trading/LIVE_TRADING_SAFETY.md). ИИ, бэктесты и примеры не гарантируют будущих результатов.

<details>
<summary>Качество и безопасность</summary>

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

## Благодарности

Создано на базе следующих открытых проектов и сообществ. Список не исчерпывает зависимости и лицензии; при распространении соблюдайте требования авторства, лицензий, NOTICE и предоставления исходников.

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

Название QuantDinger — дань уважения [Эрвину Шрёдингеру](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger).
