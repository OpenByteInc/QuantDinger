<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — Plateforme open source de recherche quantitative avec IA</strong></p>
  <p>Transformez une idée de marché en stratégie à tester et à exécuter.</p>
  <p><em>Recherche IA → Stratégie Python → Backtest → Simulation → Trading réel</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <a href="README_CN.md">简体中文</a> ·
  <a href="README_TW.md">繁體中文</a> ·
  <a href="README_JA.md">日本語</a> ·
  <a href="README_KO.md">한국어</a> ·
  <a href="README_DE.md">Deutsch</a> ·
  <strong><a href="README_FR.md">Français</a></strong> ·
  <a href="README_RU.md">Русский</a> ·
  <a href="README_AR.md">العربية</a> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">Essayer en ligne</a> · <a href="https://youtu.be/y9EiCZSaIt0">Voir la démo</a> · <a href="#quick-start">Auto-héberger</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[Présentation](#overview) · [Démonstration](#watch-quantdinger-in-action) · [Démarrage rapide](#quick-start) · [Agents IA et MCP](#ai-agents-and-mcp) · [Documentation](#documentation) · [Communauté et assistance](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## Démonstration

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="Démonstration" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">Voir la présentation sur YouTube</a>
</p>

<a id="overview"></a>

## Présentation

QuantDinger réunit recherche IA, indicateurs, Strategy API V2, backtests et opérations de trading. Le déploiement, le code, les connexions de données et les identifiants des courtiers restent sous le contrôle de l’opérateur.

- **Recherche IA :** marchés, actualités, fondamentaux et recherche conversationnelle avec fournisseurs de modèles configurables.
- **Indicateurs et stratégies :** développement Python, backtests côté serveur, résultats enregistrés et [bibliothèque communautaire](library/) d’[indicateurs](library/indicators/) et de [stratégies](library/strategies/) prêts à copier.
- **Factor Lab :** univers cohérents à chaque date, comparaison de facteurs, échantillons de validation chronologiques, diagnostics hors échantillon et notation intégrant les coûts.
- **Évolution des stratégies :** recherche aléatoire, par grille et TPE, validation walk-forward, échantillon final aveugle et diagnostics de robustesse. Compare la stabilité des paramètres sans prédire les rendements.
- **Exécution :** simulation et trading réel, rapprochement des ordres, contrôles de risque, notifications et suivi. Disponibilité selon courtier, instrument, droits du compte et accès aux données.
- **Comptes virtuels de signaux :** Testez avec des ordres, exécutions, positions, résultats et courbes de capital virtuels, sans transmettre d’ordres au courtier.
- **Accès :** web de bureau, mobile H5, Web API, Agent Gateway et MCP. Les clients sont maintenus dans des dépôts distincts.

<a id="quick-start"></a>

## Démarrage rapide

### Installation avec images précompilées

Installez Docker avec Compose v2. Node.js et Python local ne sont pas nécessaires pour cette méthode. Voir les [prérequis d’installation](docs/getting-started/INSTALLATION.md).

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

L’installateur demande les identifiants administrateur, génère les secrets et lance les conteneurs. Ouvrez le client web et suivez le [guide de démarrage en 30 minutes](docs/getting-started/QUICKSTART_30_MINUTES.md).

| Service | Adresse locale |
| --- | --- |
| Web de bureau | <http://127.0.0.1:8888> |
| Mobile H5 | <http://127.0.0.1:8889> |
| Santé de l’API | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace :** l’[offre Marketplace](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari) déploie un seul nœud. Le logiciel est gratuit ; l’infrastructure AWS est facturée. Voir le [guide AWS](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md).

<details>
<summary>Déploiement depuis les sources</summary>

### Déploiement depuis les sources

Python 3 sert à initialiser l’environnement ; les services tournent dans Docker. Sous Windows, utilisez `python` au lieu de `python3`.

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

Avant de démarrer, définissez `ADMIN_USER`, `ADMIN_PASSWORD` et éventuellement `ADMIN_EMAIL` dans `.env`. L’initialisation génère des secrets indépendants pour la base, la signature et le chiffrement des identifiants, tout en conservant les valeurs existantes.

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## Agents IA et MCP

Intégrez votre assistant IA à votre recherche quantitative. Connectez Cursor, Claude Code ou Codex via MCP pour étudier les marchés, développer des stratégies, lancer des backtests et comparer les résultats. Les identifiants des courtiers restent sur votre serveur.

[serveur MCP](mcp_server/README.md) · [configuration MCP](docs/agent/MCP_SETUP.md) · [démarrage Agent](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## Documentation

L’[index documentaire](docs/README.md) donne accès aux guides anglais et chinois d’installation, configuration, intégration, sauvegarde, dépannage et développement.

| Tâche | Guide |
| --- | --- |
| Installer et configurer | [Installation](docs/getting-started/INSTALLATION.md) · [Configuration](docs/deployment/CONFIGURATION_REFERENCE.md) |
| Créer indicateurs et stratégies | [Indicateurs](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| Utiliser API et agents | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| Exploiter et restaurer | [Sauvegarde et restauration](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [Mise à jour et retour arrière](docs/deployment/UPGRADE_ROLLBACK.md) |
| Contribuer en sécurité | [Architecture](docs/architecture/README.md) · [Politique de sécurité](SECURITY.md) |

<details>
<summary>Pour les développeurs : architecture, sources et vérifications</summary>

<a id="architecture"></a>

## Architecture

HTTP, contrôle du trading, évaluation des bougies clôturées, planification et tâches de fond finies ont des processus responsables distincts. PostgreSQL conserve l’état métier durable ; Kafka transporte les événements. Redis cache et Redis jobs ont des exigences de fiabilité différentes.

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

Les workers de confiance gèrent les identifiants et les ordres. Le code non fiable des indicateurs et stratégies s’exécute dans des processus sandbox sans identifiants ; l’exécution est refusée si l’isolation Linux requise manque. Voir la [présentation](docs/architecture/README.md), les [rôles](docs/architecture/PROCESS_ROLES_AND_TASKS.md), le [dimensionnement](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md) et le [schéma modifiable](docs/screenshots/architecture-v5.svg).

<a id="repository-layout"></a>

## Structure du dépôt

Ce dépôt contient backend, workers, déploiement, documentation, bibliothèque et MCP. [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue) gère le client de bureau ; [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile) les clients H5 et natifs. Compose utilise leurs images publiées.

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

| Emplacement | Rôle |
| --- | --- |
| `backend_api_python/app/` | Routes HTTP, services métier, schémas, adaptateurs de données et entrées des workers |
| `backend_api_python/migrations/` | Schémas versionnés et données initiales |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | Tests backend, maintenance et diagnostics |
| `library/` | Exemples communautaires d’indicateurs et de stratégies |
| `mcp_server/` | Paquet MCP, contrats des outils et tests |
| `docs/` | Guides produit, déploiement, API, trading et architecture |
| `deploy/`, `ops/` | Déploiement, tableaux de bord et alertes |
| `scripts/` | Initialisation, versions, encodage et vérification documentaire |

Détails : [guide backend](backend_api_python/README.md), [limites des modules](docs/architecture/MODULE_BOUNDARIES.md) et [guide d’extension](docs/architecture/EXTENSION_GUIDE.md).

<a id="development"></a>

## Développement

Utilisez Python 3.12 et suivez [DEVELOPMENT.md](DEVELOPMENT.md) pour préparer un environnement virtuel et les dépendances de développement. Depuis la racine, lancez les vérifications pertinentes :

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

Pour l’intégration et les versions, voir la [politique de tests](docs/getting-started/TESTING.md). Toute modification HTTP doit actualiser OpenAPI et les tests de contrat selon les [conventions API](docs/architecture/API_CONVENTIONS.md).

</details>

<a id="contributing"></a>

## Contribuer

Lisez [CONTRIBUTING.md](CONTRIBUTING.md) et la [feuille de route](ROADMAP.md). Limitez chaque changement et joignez sa validation. Placez les indicateurs et stratégies dans `library/`, avec aperçu graphique ou preuve de backtest. Voir les [conditions de contribution](library/README.md#contributing).

<a id="community-and-support"></a>

## Communauté et assistance

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

Bugs et suggestions : [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues). Signalez les vulnérabilités en privé selon [SECURITY.md](SECURITY.md). Licences commerciales, marque et assistance au déploiement : [support@quantdinger.com](mailto:support@quantdinger.com).

<a id="sponsors"></a>

## Sponsors

Merci à Atlas Cloud pour l’inférence IA, Amazon Web Services pour l’infrastructure cloud et OpenAI pour les outils de développement open source. Open Byte Inc. a rejoint NVIDIA Inception.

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
      <sub>Inférence IA</sub>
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
      <sub>Infrastructure cloud</sub>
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
      <sub>Outils de développement open source</sub>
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

<sub>OpenAI et son logo sont des marques d’OpenAI. Leur présence remercie le soutien reçu, sans certification ni approbation du produit.</sub>

<a id="license-and-responsible-use"></a>

## Licence et responsabilité

Le backend est sous [Apache License 2.0](LICENSE). Les clients de bureau et mobiles ont leurs propres licences à source disponible. Le nom et la marque appartiennent à Open Byte Inc. et relèvent de [TRADEMARKS.md](TRADEMARKS.md). Les composants tiers conservent leurs licences ; voir la [politique des dépendances](docs/security/DEPENDENCY_POLICY.md).

Open Byte Inc. maintient des [preuves de conformité OpenChain](docs/compliance/README.md) pour le périmètre défini de son programme de gestion ; ce n’est pas une certification indépendante du logiciel. Usage réservé à la recherche légale et au trading conforme. L’opérateur répond du respect des lois, contrats de données et règles des courtiers. Aucun conseil financier, juridique ou fiscal ; fourniture selon la licence applicable.

> Le trading réel peut transmettre de vrais ordres. Commencez en simulation et consultez le [guide de sécurité](docs/trading/LIVE_TRADING_SAFETY.md). Les sorties IA, backtests et exemples ne garantissent aucun résultat futur.

<details>
<summary>Qualité et sécurité</summary>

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

## Remerciements

Construit avec les projets open source et communautés ci-dessous. Cette liste n’est pas un inventaire complet ; préservez droits d’auteur, licences, NOTICE et obligations de fourniture du code lors de la redistribution.

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

Le nom QuantDinger rend hommage à [Erwin Schrödinger](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger).
