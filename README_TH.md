<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — แพลตฟอร์มวิจัยเชิงปริมาณด้วย AI แบบโอเพนซอร์ส</strong></p>
  <p>เปลี่ยนไอเดียตลาดให้เป็นกลยุทธ์ที่ทดสอบและใช้งานได้</p>
  <p><em>วิจัยด้วย AI → กลยุทธ์ Python → ทดสอบย้อนหลัง → ซื้อขายจำลอง → ซื้อขายจริง</em></p>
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
  <a href="README_AR.md">العربية</a> ·
  <strong><a href="README_TH.md">ไทย</a></strong> ·
  <a href="README_VI.md">Tiếng Việt</a>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">ลองใช้ออนไลน์</a> · <a href="https://youtu.be/y9EiCZSaIt0">ดูการสาธิต</a> · <a href="#quick-start">โฮสต์เอง</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[ภาพรวม](#overview) · [สาธิตผลิตภัณฑ์](#watch-quantdinger-in-action) · [เริ่มต้น](#quick-start) · [AI Agent และ MCP](#ai-agents-and-mcp) · [เอกสาร](#documentation) · [ชุมชนและการสนับสนุน](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## สาธิตผลิตภัณฑ์

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="สาธิตผลิตภัณฑ์" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">ดูการสาธิตบน YouTube</a>
</p>

<a id="overview"></a>

## ภาพรวม

QuantDinger รวมงานวิจัย AI อินดิเคเตอร์ Strategy API V2 การทดสอบย้อนหลัง และงานปฏิบัติการซื้อขาย ผู้ดูแลควบคุมการติดตั้ง โค้ดกลยุทธ์ การเชื่อมต่อข้อมูล และข้อมูลรับรองโบรกเกอร์

- **วิจัย AI:** วิเคราะห์ตลาด ข่าว ปัจจัยพื้นฐาน และวิจัยผ่านบทสนทนา โดยตั้งค่าผู้ให้บริการโมเดลได้
- **อินดิเคเตอร์และกลยุทธ์:** พัฒนา Python ทดสอบบนเซิร์ฟเวอร์ บันทึกผล และใช้[คลังชุมชน](library/)ที่มี[อินดิเคเตอร์](library/indicators/)และ[กลยุทธ์](library/strategies/)พร้อมคัดลอก
- **Factor Lab:** ชุดหลักทรัพย์ตามข้อมูล ณ เวลานั้น เปรียบเทียบปัจจัย ชุดทดสอบตามลำดับเวลา การวิเคราะห์นอกกลุ่มตัวอย่าง และคะแนนที่รวมต้นทุน
- **วิวัฒนาการกลยุทธ์:** ค้นหาแบบสุ่ม กริด และ TPE ตรวจสอบ walk-forward ชุดทดสอบสุดท้ายที่กันไว้ และวิเคราะห์ความทนทาน ใช้เปรียบเทียบเสถียรภาพพารามิเตอร์ ไม่ได้ทำนายผลตอบแทน
- **ส่งคำสั่ง:** ซื้อขายจำลองและจริง กระทบยอดคำสั่ง ควบคุมความเสี่ยง แจ้งเตือนและติดตาม ความพร้อมขึ้นกับโบรกเกอร์ สินทรัพย์ สิทธิ์บัญชี และสิทธิ์ข้อมูลตลาด
- **บัญชีเสมือนสำหรับสัญญาณ:** ลองกลยุทธ์ด้วยคำสั่ง การจับคู่ สถานะ กำไรขาดทุน และเส้นทุนเสมือน โดยไม่ส่งคำสั่งให้โบรกเกอร์
- **ช่องทาง:** เว็บเดสก์ท็อป มือถือ H5, Web API, Agent Gateway และ MCP ซอร์สไคลเอนต์แยกคลังกัน

<a id="quick-start"></a>

## เริ่มต้น

### ติดตั้งด้วยอิมเมจสำเร็จรูป

ติดตั้ง Docker พร้อม Compose v2 ก่อน วิธีนี้ไม่ต้องใช้ Node.js หรือ Python ในเครื่อง ดู[ภาพรวมการติดตั้ง](docs/getting-started/INSTALLATION.md)

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

ตัวติดตั้งจะขอข้อมูลผู้ดูแล สร้างค่าลับและเริ่มคอนเทนเนอร์ เปิดเว็บแล้วทำตาม[คู่มือเริ่มต้น 30 นาที](docs/getting-started/QUICKSTART_30_MINUTES.md)

| บริการ | ที่อยู่ในเครื่อง |
| --- | --- |
| เว็บเดสก์ท็อป | <http://127.0.0.1:8888> |
| มือถือ H5 | <http://127.0.0.1:8889> |
| ตรวจสุขภาพ API | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace:** [รูปแบบ Marketplace](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari)ติดตั้งแบบโหนดเดียว ซอฟต์แวร์ไม่มีค่าใช้จ่ายแต่มีค่าบริการโครงสร้างพื้นฐาน AWS ดู[คู่มือ AWS](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md)

<details>
<summary>ติดตั้งจากซอร์ส</summary>

### ติดตั้งจากซอร์ส

ต้องใช้ Python 3 สำหรับตั้งค่าสภาพแวดล้อม ส่วนบริการทำงานใน Docker บน Windows ใช้ `python` แทน `python3`

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

ก่อนเริ่ม กำหนด `ADMIN_USER`, `ADMIN_PASSWORD` และ `ADMIN_EMAIL` ถ้าต้องการใน `.env` เครื่องมือตั้งค่าจะสร้างค่าลับแยกสำหรับฐานข้อมูล ลายเซ็น และการเข้ารหัสข้อมูลรับรอง พร้อมเก็บค่าเดิมไว้

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## AI Agent และ MCP

นำผู้ช่วย AI มาใช้ในงานวิจัยเชิงปริมาณ เชื่อม Cursor, Claude Code หรือ Codex ผ่าน MCP เพื่อวิจัยตลาด พัฒนากลยุทธ์ ทดสอบย้อนหลัง และเปรียบเทียบผล ข้อมูลรับรองโบรกเกอร์ยังอยู่บนเซิร์ฟเวอร์ของคุณ

[เซิร์ฟเวอร์ MCP](mcp_server/README.md) · [ตั้งค่า MCP](docs/agent/MCP_SETUP.md) · [เริ่มต้น Agent](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## เอกสาร

[ดัชนีเอกสาร](docs/README.md)รวมคู่มือภาษาอังกฤษและจีนสำหรับการติดตั้ง ตั้งค่า เชื่อมต่อ สำรองข้อมูล แก้ปัญหาและพัฒนา

| งาน | คู่มือ |
| --- | --- |
| ติดตั้งและตั้งค่า | [ติดตั้ง](docs/getting-started/INSTALLATION.md) · [ตั้งค่า](docs/deployment/CONFIGURATION_REFERENCE.md) |
| เขียนอินดิเคเตอร์และกลยุทธ์ | [อินดิเคเตอร์](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| ใช้ API และ Agent | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| ดูแลและกู้คืน | [สำรองและกู้คืน](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [อัปเกรดและย้อนกลับ](docs/deployment/UPGRADE_ROLLBACK.md) |
| ร่วมพัฒนาอย่างปลอดภัย | [สถาปัตยกรรม](docs/architecture/README.md) · [นโยบายความปลอดภัย](SECURITY.md) |

<details>
<summary>สำหรับนักพัฒนา: สถาปัตยกรรม โครงสร้างซอร์ส และการตรวจสอบ</summary>

<a id="architecture"></a>

## สถาปัตยกรรม

HTTP การควบคุมซื้อขาย การประเมินแท่งปิด การจัดตาราง และงานเบื้องหลังที่มีจุดสิ้นสุด แยกผู้รับผิดชอบตามโพรเซส PostgreSQL เก็บสถานะธุรกิจถาวร Kafka ส่งเหตุการณ์ Redis สำหรับแคชและงานมีข้อกำหนดความทนทานต่างกัน

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

worker ที่เชื่อถือได้จัดการข้อมูลรับรองและการส่งคำสั่ง โค้ดอินดิเคเตอร์กับกลยุทธ์ที่ไม่เชื่อถือทำงานในโพรเซส sandbox ลูกที่ไม่มีข้อมูลรับรอง หากเปิดการแยก Linux ที่จำเป็นไม่ได้จะปฏิเสธการรัน ดู[ภาพรวม](docs/architecture/README.md) [บทบาทโพรเซส](docs/architecture/PROCESS_ROLES_AND_TASKS.md) [การขยายระบบ](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md) และ[แผนภาพแก้ไขได้](docs/screenshots/architecture-v5.svg)

<a id="repository-layout"></a>

## โครงสร้างคลังโค้ด

คลังนี้มี backend, worker, ทรัพยากรติดตั้ง เอกสาร คลังชุมชนและ MCP ส่วน [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue)ดูแลเดสก์ท็อป และ [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile)ดูแล H5 กับแอปมือถือ Compose ใช้อิมเมจที่เผยแพร่แล้ว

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

| ตำแหน่ง | หน้าที่ |
| --- | --- |
| `backend_api_python/app/` | เส้นทาง HTTP บริการธุรกิจ สคีมา ตัวเชื่อมข้อมูลและจุดเริ่ม worker |
| `backend_api_python/migrations/` | สคีมาฐานข้อมูลและข้อมูลเริ่มต้นที่มีเวอร์ชัน |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | ทดสอบ backend บำรุงรักษาและวิเคราะห์ปัญหา |
| `library/` | ตัวอย่างอินดิเคเตอร์และกลยุทธ์ชุมชน |
| `mcp_server/` | แพ็กเกจ MCP ข้อตกลงเครื่องมือและการทดสอบ |
| `docs/` | คู่มือผลิตภัณฑ์ การติดตั้ง API ซื้อขายและสถาปัตยกรรม |
| `deploy/`, `ops/` | ทรัพยากรติดตั้ง แดชบอร์ดและการแจ้งเตือน |
| `scripts/` | ตั้งค่า ตรวจเวอร์ชัน การเข้ารหัสอักขระและเอกสาร |

รายละเอียดดู[คู่มือ backend](backend_api_python/README.md) [ขอบเขตโมดูล](docs/architecture/MODULE_BOUNDARIES.md) และ[คู่มือส่วนขยาย](docs/architecture/EXTENSION_GUIDE.md)

<a id="development"></a>

## การพัฒนา

ใช้ Python 3.12 และทำตาม [DEVELOPMENT.md](DEVELOPMENT.md) เพื่อสร้างสภาพแวดล้อมเสมือนและติดตั้งส่วนพึ่งพาสำหรับพัฒนา รันการตรวจที่เกี่ยวข้องจากรากคลัง:

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

การทดสอบบูรณาการและรีลีสดู[นโยบายทดสอบ](docs/getting-started/TESTING.md) เมื่อเปลี่ยน HTTP ต้องอัปเดต OpenAPI และการทดสอบสัญญาตาม[ข้อตกลง API](docs/architecture/API_CONVENTIONS.md)

</details>

<a id="contributing"></a>

## ร่วมพัฒนา

อ่าน[คู่มือร่วมพัฒนา](CONTRIBUTING.md)และ[แผนงานสาธารณะ](ROADMAP.md) จำกัดขอบเขตการแก้ไขและแนบผลตรวจสอบ ใส่อินดิเคเตอร์กับกลยุทธ์ใน `library/` พร้อมภาพกราฟหรือผล backtest ดู[ข้อกำหนดคลังชุมชน](library/README.md#contributing)

<a id="community-and-support"></a>

## ชุมชนและการสนับสนุน

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

รายงานข้อผิดพลาดหรือเสนอฟีเจอร์ผ่าน [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues) รายงานช่องโหว่เป็นการส่วนตัวตาม [SECURITY.md](SECURITY.md) ติดต่อเรื่องสิทธิ์เชิงพาณิชย์ แบรนด์และการติดตั้งที่ [support@quantdinger.com](mailto:support@quantdinger.com)

<a id="sponsors"></a>

## ผู้สนับสนุน

ขอบคุณ Atlas Cloud สำหรับ AI inference, Amazon Web Services สำหรับโครงสร้างพื้นฐานคลาวด์ และ OpenAI สำหรับเครื่องมือพัฒนาโอเพนซอร์ส Open Byte Inc. เข้าร่วม NVIDIA Inception แล้ว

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
      <sub>โครงสร้างพื้นฐานคลาวด์</sub>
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
      <sub>เครื่องมือพัฒนาโอเพนซอร์ส</sub>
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

<sub>OpenAI และโลโก้เป็นเครื่องหมายการค้าของ OpenAI การแสดงเป็นการขอบคุณการสนับสนุน ไม่ใช่การรับรองหรือแนะนำผลิตภัณฑ์</sub>

<a id="license-and-responsible-use"></a>

## สัญญาอนุญาตและความรับผิดชอบ

backend ใช้ [Apache License 2.0](LICENSE) เดสก์ท็อปและมือถือมีสัญญาอนุญาตแบบเปิดให้เข้าถึงซอร์สของตนเอง ชื่อและแบรนด์เป็นของ Open Byte Inc. ตาม [TRADEMARKS.md](TRADEMARKS.md) ส่วนประกอบภายนอกยังใช้สัญญาอนุญาตของตน ดู[นโยบายส่วนพึ่งพา](docs/security/DEPENDENCY_POLICY.md)

Open Byte Inc. ดูแล[หลักฐานความสอดคล้อง OpenChain](docs/compliance/README.md)ในขอบเขตโปรแกรมบริหารที่กำหนด ไม่ใช่ใบรับรองซอฟต์แวร์จากภายนอก ใช้เพื่อวิจัยและซื้อขายที่ถูกกฎหมายเท่านั้น ผู้ดูแลรับผิดชอบกฎหมาย ข้อกำหนดข้อมูลและกฎโบรกเกอร์ ซอฟต์แวร์ไม่ให้คำแนะนำการลงทุน กฎหมายหรือภาษี และอยู่ภายใต้สัญญาอนุญาตที่ใช้บังคับ

> การซื้อขายจริงอาจส่งคำสั่งจริง เริ่มจากการจำลองและอ่าน[คู่มือความปลอดภัย](docs/trading/LIVE_TRADING_SAFETY.md) ผล AI การทดสอบย้อนหลังและตัวอย่างไม่รับประกันผลในอนาคต

<details>
<summary>คุณภาพและความปลอดภัย</summary>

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

## คำขอบคุณ

สร้างบนโครงการโอเพนซอร์สและชุมชนด้านล่าง รายการนี้ไม่ใช่บัญชีส่วนพึ่งพาหรือสัญญาอนุญาตทั้งหมด เมื่อเผยแพร่ต่อให้รักษาลิขสิทธิ์ สัญญาอนุญาต NOTICE และข้อผูกพันเรื่องซอร์ส

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

ชื่อ QuantDinger ตั้งขึ้นเพื่อคารวะ [Erwin Schrödinger](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger)
