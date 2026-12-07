<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — منصة مفتوحة المصدر للأبحاث الكمية بالذكاء الاصطناعي</strong></p>
  <p>حوّل فكرة في السوق إلى استراتيجية يمكنك اختبارها وتشغيلها.</p>
  <p><em>بحث بالذكاء الاصطناعي → استراتيجية Python → اختبار تاريخي → تداول تجريبي → تداول فعلي</em></p>
  <p><sub>Open Byte Inc.</sub></p>

  <p>
  <a href="README.md">English</a> ·
  <a href="README_CN.md">简体中文</a> ·
  <a href="README_TW.md">繁體中文</a> ·
  <a href="README_JA.md">日本語</a> ·
  <a href="README_KO.md">한국어</a> ·
  <a href="README_DE.md">Deutsch</a> ·
  <a href="README_FR.md">Français</a> ·
  <a href="README_RU.md">Русский</a> ·
  <strong><a href="README_AR.md">العربية</a></strong> ·
  <a href="README_TH.md">ไทย</a> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">جرّب عبر الإنترنت</a> · <a href="https://youtu.be/y9EiCZSaIt0">شاهد العرض</a> · <a href="#quick-start">استضف بنفسك</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[نظرة عامة](#overview) · [عرض المنتج](#watch-quantdinger-in-action) · [البدء السريع](#quick-start) · [وكلاء الذكاء الاصطناعي وMCP](#ai-agents-and-mcp) · [التوثيق](#documentation) · [المجتمع والدعم](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## عرض المنتج

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="عرض المنتج" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">شاهد العرض على YouTube</a>
</p>

<a id="overview"></a>

## نظرة عامة

يجمع QuantDinger أبحاث الذكاء الاصطناعي والمؤشرات وStrategy API V2 والاختبارات التاريخية وعمليات التداول. يتحكم المشغّل في النشر وكود الاستراتيجيات واتصالات البيانات وبيانات اعتماد الوسطاء.

- **الأبحاث بالذكاء الاصطناعي:** تحليل السوق والأخبار والبيانات الأساسية والبحث الحواري مع إمكانية إعداد مزوّدي النماذج.
- **المؤشرات والاستراتيجيات:** تطوير Python واختبارات على الخادم ونتائج محفوظة و[مكتبة مجتمعية](library/) تضم [مؤشرات](library/indicators/) و[استراتيجيات](library/strategies/) جاهزة للنسخ.
- **Factor Lab:** بيانات مجموعة الأدوات كما كانت في كل تاريخ، ومقارنة العوامل، وعينات تحقق زمنية، وتشخيص خارج العينة، وتقييم يراعي التكاليف.
- **تطوير الاستراتيجيات:** بحث عشوائي وشبكي وTPE، وتحقق متقدم زمنياً، وعينة نهائية محجوبة، وتشخيص المتانة. يقارن استقرار المعلمات ولا يتنبأ بالعوائد.
- **التنفيذ:** تداول تجريبي وفعلي وتسوية سجلات الأوامر وضوابط مخاطر وإشعارات ومراقبة. الإتاحة تعتمد على الوسيط والأداة وصلاحيات الحساب وحقوق بيانات السوق.
- **حسابات افتراضية للإشارات فقط:** جرّب الاستراتيجيات بأوامر وتنفيذات ومراكز وأرباح وخسائر ومنحنيات رأس مال افتراضية دون إرسال أوامر إلى الوسيط.
- **الوصول:** ويب مكتبي وH5 للهاتف وWeb API وAgent Gateway وMCP. شيفرة العملاء في مستودعات مستقلة.

<a id="quick-start"></a>

## البدء السريع

### التثبيت بصور جاهزة

ثبّت Docker مع Compose v2 أولاً. لا يلزم Node.js أو Python محلي لهذه الطريقة. راجع [نظرة التثبيت العامة](docs/getting-started/INSTALLATION.md).

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

يطلب المثبّت بيانات اعتماد المسؤول ويولّد الأسرار ويشغّل الحاويات. افتح عميل الويب واتبع [دليل البدء في 30 دقيقة](docs/getting-started/QUICKSTART_30_MINUTES.md).

| الخدمة | العنوان المحلي |
| --- | --- |
| ويب مكتبي | <http://127.0.0.1:8888> |
| H5 للهاتف | <http://127.0.0.1:8889> |
| فحص صحة API | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace:** ينشر [خيار Marketplace](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari) بيئة بعقدة واحدة. البرنامج مجاني لكن تكاليف بنية AWS تنطبق. راجع [دليل AWS](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md).

<details>
<summary>النشر من المصدر</summary>

### النشر من المصدر

يلزم Python 3 لإعداد البيئة؛ تعمل الخدمات في Docker. في Windows استخدم `python` بدلاً من `python3`.

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

اضبط `ADMIN_USER` و`ADMIN_PASSWORD` و`ADMIN_EMAIL` الاختياري في `.env` قبل التشغيل. يولّد الإعداد أسراراً مستقلة لقاعدة البيانات والتوقيع وتشفير بيانات الاعتماد، ويحافظ على القيم الموجودة.

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## وكلاء الذكاء الاصطناعي وMCP

اربط مساعدك الذكي بسير العمل الكمي. استخدم Cursor أو Claude Code أو Codex عبر MCP لبحث الأسواق وتطوير الاستراتيجيات وإجراء الاختبارات ومقارنة النتائج. تبقى بيانات اعتماد الوسطاء على خادمك.

[خدمة MCP](mcp_server/README.md) · [إعداد MCP](docs/agent/MCP_SETUP.md) · [بدء Agent](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## التوثيق

يوفر [فهرس التوثيق](docs/README.md) أدلة بالإنجليزية والصينية للتثبيت والإعداد والتكامل والنسخ الاحتياطي وحل المشكلات والتطوير.

| المهمة | الدليل |
| --- | --- |
| التثبيت والإعداد | [التثبيت](docs/getting-started/INSTALLATION.md) · [الإعداد](docs/deployment/CONFIGURATION_REFERENCE.md) |
| كتابة المؤشرات والاستراتيجيات | [المؤشرات](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| استخدام API والوكلاء | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| التشغيل والاستعادة | [النسخ والاستعادة](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [الترقية والتراجع](docs/deployment/UPGRADE_ROLLBACK.md) |
| المساهمة بأمان | [البنية](docs/architecture/README.md) · [سياسة الأمن](SECURITY.md) |

<details>
<summary>للمطورين: البنية والمصدر والفحوص</summary>

<a id="architecture"></a>

## البنية

تتولى عمليات منفصلة HTTP والتحكم بالتداول وتقييم الشموع المغلقة والجدولة والمهام الخلفية المحدودة. يحتفظ PostgreSQL بحالة الأعمال الدائمة وينقل Kafka أحداث التشغيل. تختلف متطلبات موثوقية Redis للتخزين المؤقت عن Redis للمهام.

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

تملك العمليات الموثوقة بيانات الاعتماد وإرسال الأوامر. يعمل كود المؤشرات والاستراتيجيات غير الموثوق في عمليات معزولة بلا بيانات اعتماد؛ يُرفض التنفيذ إذا تعذّر العزل المطلوب في Linux. راجع [البنية](docs/architecture/README.md) و[أدوار العمليات](docs/architecture/PROCESS_ROLES_AND_TASKS.md) و[التوسّع](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md) و[الرسم القابل للتحرير](docs/screenshots/architecture-v5.svg).

<a id="repository-layout"></a>

## هيكل المستودع

يحتوي هذا المستودع على الخلفية والعمال وموارد النشر والتوثيق والمكتبة وحزمة MCP. يتولى [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue) عميل سطح المكتب و[QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile) عملاء H5 والتطبيقات الأصلية. يستخدم Compose صورهم المنشورة.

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

| الموقع | الغرض |
| --- | --- |
| `backend_api_python/app/` | مسارات HTTP وخدمات الأعمال والمخططات ومحولات البيانات ومداخل العمال |
| `backend_api_python/migrations/` | مخططات قاعدة البيانات وبيانات التهيئة ذات الإصدارات |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | اختبارات الخلفية والصيانة والتشخيص |
| `library/` | أمثلة المؤشرات والاستراتيجيات المجتمعية |
| `mcp_server/` | حزمة MCP وعقود الأدوات واختباراتها |
| `docs/` | أدلة المنتج والنشر وAPI والتداول والبنية |
| `deploy/`, `ops/` | موارد النشر ولوحات المراقبة والتنبيهات |
| `scripts/` | الإعداد وفحوص الإصدارات والترميز والتوثيق |

التفاصيل في [دليل الخلفية](backend_api_python/README.md) و[حدود الوحدات](docs/architecture/MODULE_BOUNDARIES.md) و[دليل التوسعة](docs/architecture/EXTENSION_GUIDE.md).

<a id="development"></a>

## التطوير

استخدم Python 3.12 واتبع [DEVELOPMENT.md](DEVELOPMENT.md) لإنشاء بيئة افتراضية وتثبيت اعتماديات التطوير. شغّل الفحوص المناسبة من جذر المستودع:

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

للتكامل والإصدارات راجع [سياسة الاختبار](docs/getting-started/TESTING.md). يجب تحديث OpenAPI واختبارات العقود عند تغيير HTTP وفق [اتفاقيات API](docs/architecture/API_CONVENTIONS.md).

</details>

<a id="contributing"></a>

## المساهمة

اقرأ [دليل المساهمة](CONTRIBUTING.md) و[خارطة الطريق](ROADMAP.md). اجعل التغييرات محددة وأرفق التحقق. ضع المؤشرات والاستراتيجيات في `library/` مع معاينة رسم أو دليل اختبار تاريخي. راجع [متطلبات المكتبة](library/README.md#contributing).

<a id="community-and-support"></a>

## المجتمع والدعم

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

الأخطاء والاقتراحات عبر [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues). أبلغ عن الثغرات سرياً وفق [SECURITY.md](SECURITY.md). التراخيص التجارية والعلامة ودعم النشر: [support@quantdinger.com](mailto:support@quantdinger.com).

<a id="sponsors"></a>

## الرعاة

شكراً لـ Atlas Cloud لدعم استدلال AI وAmazon Web Services للبنية السحابية وOpenAI لأدوات تطوير المصادر المفتوحة. انضمت Open Byte Inc. إلى NVIDIA Inception.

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
      <sub>استدلال AI</sub>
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
      <sub>البنية السحابية</sub>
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
      <sub>أدوات تطوير المصادر المفتوحة</sub>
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

<sub>OpenAI وشعارها علامتان تجاريتان لـ OpenAI. الإشارة تقدير للدعم وليست شهادة أو تزكية للمنتج.</sub>

<a id="license-and-responsible-use"></a>

## الترخيص والاستخدام المسؤول

الخلفية مرخصة بموجب [Apache License 2.0](LICENSE). للعملاء المكتبيين والمحمولين تراخيص مستقلة متاحة المصدر. الاسم والعلامة تابعان لـ Open Byte Inc. وتخضع العلامة لـ [TRADEMARKS.md](TRADEMARKS.md). تحتفظ مكونات الأطراف الثالثة بتراخيصها؛ راجع [سياسة الاعتماديات](docs/security/DEPENDENCY_POLICY.md).

تحافظ Open Byte Inc. على [أدلة توافق OpenChain](docs/compliance/README.md) ضمن نطاق برنامج الإدارة المحدد؛ ليست شهادة مستقلة للبرنامج. الاستخدام للبحث القانوني والتداول المتوافق فقط. يتحمل المشغّل مسؤولية القوانين وشروط البيانات وقواعد الوسطاء. لا يقدم البرنامج نصائح استثمارية أو قانونية أو ضريبية ويخضع لترخيصه.

> قد يرسل التداول الفعلي أوامر حقيقية. ابدأ بالتداول التجريبي واقرأ [دليل السلامة](docs/trading/LIVE_TRADING_SAFETY.md). لا تضمن مخرجات الذكاء الاصطناعي أو الاختبارات أو الأمثلة نتائج مستقبلية.

<details>
<summary>الجودة والأمن</summary>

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

## شكر وتقدير

بُني المشروع على المشاريع المفتوحة ومجتمعاتها أدناه. القائمة ليست حصراً كاملاً للاعتماديات أو التراخيص؛ احفظ حقوق النشر والتراخيص وNOTICE والتزامات إتاحة المصدر عند إعادة التوزيع.

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

اسم QuantDinger تحية إلى [إرفين شرودنغر](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger).
