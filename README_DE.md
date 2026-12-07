<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — Open-Source-Plattform für KI-gestütztes Quant-Research</strong></p>
  <p>Von der Marktidee zur Strategie, die Sie testen und ausführen können.</p>
  <p><em>KI-Research → Python-Strategie → Backtest → Papierhandel → Live-Handel</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <a href="README_CN.md">简体中文</a> ·
  <a href="README_TW.md">繁體中文</a> ·
  <a href="README_JA.md">日本語</a> ·
  <a href="README_KO.md">한국어</a> ·
  <strong><a href="README_DE.md">Deutsch</a></strong> ·
  <a href="README_FR.md">Français</a> ·
  <a href="README_RU.md">Русский</a> ·
  <a href="README_AR.md">العربية</a> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">Online ausprobieren</a> · <a href="https://youtu.be/y9EiCZSaIt0">Demo ansehen</a> · <a href="#quick-start">Selbst hosten</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[Überblick](#overview) · [Produktdemo](#watch-quantdinger-in-action) · [Schnellstart](#quick-start) · [KI-Agenten und MCP](#ai-agents-and-mcp) · [Dokumentation](#documentation) · [Community und Support](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## Produktdemo

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="Produktdemo" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">Produktdemo auf YouTube ansehen</a>
</p>

<a id="overview"></a>

## Überblick

QuantDinger verbindet KI-Research, Indikatoren, Strategy API V2, Backtests und Handelsbetrieb. Betreiber behalten die Kontrolle über Bereitstellung, Strategiecode, Datenverbindungen und Broker-Zugangsdaten.

- **KI-Research:** Marktanalysen, Nachrichten, Fundamentaldaten und dialogbasierte Recherche mit konfigurierbaren Modellanbietern.
- **Indikatoren und Strategien:** Python-Entwicklung, serverseitige Backtests, gespeicherte Ergebnisse und eine [Community-Bibliothek](library/) mit kopierbaren [Indikatoren](library/indicators/) und [Strategien](library/strategies/).
- **Factor Lab:** zeitpunktgerechte Universumsdaten, Faktorvergleich, zeitlich getrennte Holdouts, Out-of-Sample-Diagnosen und kostenbezogene Bewertung.
- **Strategieoptimierung:** Zufalls-, Raster- und TPE-Suche, Walk-forward-Validierung, abschließender blinder Holdout und Robustheitsdiagnosen. Verglichen wird die Parameterstabilität; Renditen werden nicht vorhergesagt.
- **Ausführung:** Papier- und Live-Handel, Orderabgleich, Risikokontrollen, Benachrichtigungen und Monitoring. Verfügbarkeit hängt von Broker, Instrument, Kontorechten und Marktdatenberechtigungen ab.
- **Virtuelle Signalkonten:** Erproben Sie Strategien mit virtuellen Orders, Ausführungen, Positionen, Gewinn/Verlust und Kapitalkurven, ohne Orders an einen Broker zu senden.
- **Zugriff:** Desktop-Web, Mobile H5, Web API, Agent Gateway und MCP. Client-Quellcode liegt in separaten Repositories.

<a id="quick-start"></a>

## Schnellstart

### Installation mit fertigen Images

Docker mit Compose v2 vorausgesetzt. Node.js und eine lokale Python-Umgebung sind hierfür nicht nötig. Plattformanforderungen stehen in der [Installationsübersicht](docs/getting-started/INSTALLATION.md).

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

Der Installer fragt Administrator-Zugangsdaten ab, erzeugt Geheimnisse und startet die Container. Öffnen Sie den Webclient und folgen Sie dem [30-Minuten-Schnellstart](docs/getting-started/QUICKSTART_30_MINUTES.md).

| Dienst | Lokale Adresse |
| --- | --- |
| Desktop-Web | <http://127.0.0.1:8888> |
| Mobile H5 | <http://127.0.0.1:8889> |
| API-Zustand | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace:** die [Marketplace-Bereitstellung](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari) richtet einen Einzelknoten ein. Die Software ist kostenlos; AWS-Infrastrukturkosten fallen an. Siehe [AWS-Anleitung](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md).

<details>
<summary>Bereitstellung aus dem Quellcode</summary>

### Bereitstellung aus dem Quellcode

Die Umgebungseinrichtung benötigt Python 3; die Dienste laufen in Docker. Unter Windows verwenden Sie `python` statt `python3`.

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

Setzen Sie vor dem Start `ADMIN_USER`, `ADMIN_PASSWORD` und optional `ADMIN_EMAIL` in `.env`. Bootstrap erzeugt unabhängige Datenbank-, Signatur- und Verschlüsselungsgeheimnisse und bewahrt bestehende Werte.

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## KI-Agenten und MCP

Verbinden Sie Ihren KI-Assistenten mit Ihrem Quant-Workflow. Über MCP nutzen Cursor, Claude Code oder Codex Marktrecherche, Strategieentwicklung, Backtests und Ergebnisvergleiche. Broker-Zugangsdaten bleiben auf Ihrem Server.

[MCP-Server](mcp_server/README.md) · [MCP-Einrichtung](docs/agent/MCP_SETUP.md) · [Agent-Schnellstart](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## Dokumentation

Der [Dokumentationsindex](docs/README.md) enthält englische und chinesische Leitfäden für Installation, Konfiguration, Integrationen, Backup, Fehlerbehebung und Entwicklung.

| Aufgabe | Leitfaden |
| --- | --- |
| Installieren und konfigurieren | [Installation](docs/getting-started/INSTALLATION.md) · [Konfiguration](docs/deployment/CONFIGURATION_REFERENCE.md) |
| Indikatoren und Strategien entwickeln | [Indikatoren](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| APIs und Agenten verwenden | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| Betrieb und Wiederherstellung | [Backup und Wiederherstellung](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [Upgrade und Rollback](docs/deployment/UPGRADE_ROLLBACK.md) |
| Sicher beitragen | [Architektur](docs/architecture/README.md) · [Sicherheitsrichtlinie](SECURITY.md) |

<details>
<summary>Für Entwickler: Architektur, Quellstruktur und Prüfungen</summary>

<a id="architecture"></a>

## Architektur

HTTP, Handelssteuerung, Auswertung geschlossener Kerzen, Zeitplanung und endliche Hintergrundaufgaben haben getrennte Prozessverantwortliche. PostgreSQL hält dauerhaften Geschäftszustand, Kafka transportiert Laufzeitereignisse. Cache-Redis und Job-Redis erfüllen unterschiedliche Zuverlässigkeitsanforderungen.

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

Vertrauenswürdige Worker verwalten Zugangsdaten und Orderversand. Nicht vertrauenswürdiger Indikator- und Strategiecode läuft in Sandbox-Kindprozessen ohne Zugangsdaten; ohne erforderliche Linux-Isolation wird die Ausführung verweigert. Siehe [Architekturübersicht](docs/architecture/README.md), [Prozessrollen](docs/architecture/PROCESS_ROLES_AND_TASKS.md), [Skalierung](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md) und [editierbares Diagramm](docs/screenshots/architecture-v5.svg).

<a id="repository-layout"></a>

## Repository-Struktur

Dieses Repository enthält Backend, Worker, Bereitstellungsdateien, Dokumentation, Bibliothek und MCP. [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue) enthält den Desktopclient, [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile) die H5- und nativen Mobilclients. Compose nutzt deren veröffentlichte Images.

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

| Pfad | Zweck |
| --- | --- |
| `backend_api_python/app/` | HTTP-Routen, Fachlogik, Schemas, Datenadapter und Worker-Einstiegspunkte |
| `backend_api_python/migrations/` | Versionierte Datenbankschemas und Startdaten |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | Backendtests, Wartung und Diagnose |
| `library/` | Community-Indikatoren und Strategiebeispiele |
| `mcp_server/` | MCP-Paket, Toolverträge und Tests |
| `docs/` | Produkt-, Betriebs-, API-, Handels- und Architekturleitfäden |
| `deploy/`, `ops/` | Bereitstellungsdateien, Dashboards und Alarmkonfiguration |
| `scripts/` | Einrichtung sowie Versions-, Encoding- und Dokumentationsprüfungen |

Details: [Backendleitfaden](backend_api_python/README.md), [Modulgrenzen](docs/architecture/MODULE_BOUNDARIES.md) und [Erweiterungsleitfaden](docs/architecture/EXTENSION_GUIDE.md).

<a id="development"></a>

## Entwicklung

Verwenden Sie Python 3.12 und richten Sie nach [DEVELOPMENT.md](DEVELOPMENT.md) eine virtuelle Umgebung mit Entwicklungsabhängigkeiten ein. Relevante Prüfungen aus dem Repository-Stamm:

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

Integrations- und Releaseprüfungen: [Testregeln](docs/getting-started/TESTING.md). HTTP-Änderungen müssen OpenAPI und Vertragstests gemäß den [API-Konventionen](docs/architecture/API_CONVENTIONS.md) aktualisieren.

</details>

<a id="contributing"></a>

## Mitwirken

Lesen Sie [CONTRIBUTING.md](CONTRIBUTING.md) und die [öffentliche Roadmap](ROADMAP.md). Änderungen sollen fokussiert und geprüft sein. Community-Indikatoren und Strategien gehören mit Chartvorschau oder Backtestnachweis nach `library/`. Siehe [Bibliotheksanforderungen](library/README.md#contributing).

<a id="community-and-support"></a>

## Community und Support

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

Fehler und Wünsche: [GitHub Issue](https://github.com/OpenByteInc/QuantDinger/issues). Schwachstellen vertraulich nach [SECURITY.md](SECURITY.md) melden. Kommerzielle Lizenzen, Markenrechte und Bereitstellungshilfe: [support@quantdinger.com](mailto:support@quantdinger.com).

<a id="sponsors"></a>

## Sponsoren

Danke an Atlas Cloud für KI-Inferenz, Amazon Web Services für Cloud-Infrastruktur und OpenAI für Open-Source-Entwicklungswerkzeuge. Open Byte Inc. ist Mitglied von NVIDIA Inception.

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
      <sub>KI-Inferenz</sub>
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
      <sub>Cloud-Infrastruktur</sub>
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
      <sub>Open-Source-Entwicklungswerkzeuge</sub>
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

<sub>OpenAI und sein Logo sind Marken von OpenAI. Die Nennung würdigt Unterstützung und bedeutet keine Produktzertifizierung oder Empfehlung.</sub>

<a id="license-and-responsible-use"></a>

## Lizenz und verantwortliche Nutzung

Das Backend steht unter [Apache License 2.0](LICENSE). Desktop- und Mobilrepositories haben eigene Source-available-Lizenzen. Name und Marke gehören Open Byte Inc.; es gilt [TRADEMARKS.md](TRADEMARKS.md). Drittkomponenten behalten ihre Lizenzen; siehe [Abhängigkeitsrichtlinie](docs/security/DEPENDENCY_POLICY.md).

Open Byte Inc. pflegt [OpenChain-Konformitätsnachweise](docs/compliance/README.md) für den definierten Managementprogrammbereich; dies ist keine unabhängige Softwarezertifizierung. Nur für rechtmäßige Forschung und regelkonformen Handel verwenden. Betreiber verantworten Gesetze, Marktdatenbedingungen und Brokerregeln. Keine Anlage-, Rechts- oder Steuerberatung; Bereitstellung nach den geltenden Lizenzbedingungen.

> Live-Handel kann echte Orders auslösen. Beginnen Sie mit Papierhandel und lesen Sie den [Sicherheitsleitfaden](docs/trading/LIVE_TRADING_SAFETY.md). KI-Ausgaben, Backtests und Beispiele garantieren keine künftigen Ergebnisse.

<details>
<summary>Qualität und Sicherheit</summary>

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

## Danksagung

Aufgebaut auf den folgenden Open-Source-Projekten und Communities. Keine vollständige Abhängigkeits- oder Lizenzliste; bei Weitergabe gelten Urheberrechts-, Lizenz-, NOTICE- und Quellcodebereitstellungspflichten.

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

Der Name QuantDinger würdigt [Erwin Schrödinger](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger).
