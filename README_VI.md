<!-- README source: sha256:131167c997b98dc5384c71e2accbc81df6e0df0fb525086aeb0763b36f59717c -->

<div align="center">
  <a href="https://github.com/OpenByteInc/QuantDinger">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/logo-dark.png">
      <img src="docs/screenshots/logo.png" alt="QuantDinger" width="420">
    </picture>
  </a>
  <p><strong>QuantDinger — Nền tảng nghiên cứu định lượng AI mã nguồn mở</strong></p>
  <p>Biến ý tưởng thị trường thành chiến lược có thể kiểm chứng và vận hành.</p>
  <p><em>Nghiên cứu AI → Chiến lược Python → Kiểm thử → Giao dịch mô phỏng → Giao dịch thực</em></p>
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
  <a href="README_TH.md">ไทย</a> ·
  <strong><a href="README_VI.md">Tiếng Việt</a></strong>
  </p>

  <p><strong><a href="https://ai.quantdinger.com">Trải nghiệm trực tuyến</a> · <a href="https://youtu.be/y9EiCZSaIt0">Xem demo</a> · <a href="#quick-start">Tự triển khai</a></strong></p>
  <p>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg?style=flat-square" alt="Apache 2.0"></a>
    <a href="https://github.com/OpenByteInc/QuantDinger/releases/latest"><img src="docs/badges/latest-release.svg" alt="Latest release"></a>
  </p>
</div>

[Tổng quan](#overview) · [Giới thiệu sản phẩm](#watch-quantdinger-in-action) · [Bắt đầu nhanh](#quick-start) · [AI Agent và MCP](#ai-agents-and-mcp) · [Tài liệu](#documentation) · [Cộng đồng và hỗ trợ](#community-and-support)

<a id="watch-quantdinger-in-action"></a>

## Giới thiệu sản phẩm

<p align="center">
  <a href="https://youtu.be/y9EiCZSaIt0"><img src="docs/screenshots/quantdinger-youtube-overview.png" alt="Giới thiệu sản phẩm" width="800"></a>
  <br>
  <a href="https://youtu.be/y9EiCZSaIt0">Xem giới thiệu trên YouTube</a>
</p>

<a id="overview"></a>

## Tổng quan

QuantDinger kết hợp nghiên cứu AI, chỉ báo, Strategy API V2, kiểm thử lịch sử và vận hành giao dịch. Người vận hành kiểm soát triển khai, mã chiến lược, kết nối dữ liệu và thông tin xác thực nhà môi giới.

- **Nghiên cứu AI:** thị trường, tin tức, dữ liệu cơ bản và nghiên cứu hội thoại với nhà cung cấp mô hình có thể cấu hình.
- **Chỉ báo và chiến lược:** Python, kiểm thử trên máy chủ, lưu kết quả và [thư viện cộng đồng](library/) gồm [chỉ báo](library/indicators/), [chiến lược](library/strategies/) có thể sao chép để dùng.
- **Factor Lab:** danh mục theo đúng thời điểm, so sánh nhân tố, tập kiểm định theo thời gian, chẩn đoán ngoài mẫu và đánh giá có xét chi phí.
- **Tiến hóa chiến lược:** tìm kiếm ngẫu nhiên, lưới và TPE; kiểm định cuốn chiếu, tập kiểm định mù cuối cùng và chẩn đoán độ bền vững. So sánh tính ổn định của tham số, không dự báo lợi nhuận.
- **Thực thi:** mô phỏng và giao dịch thực, đối soát lệnh, kiểm soát rủi ro, thông báo và giám sát. Khả năng phụ thuộc nhà môi giới, công cụ, quyền tài khoản và quyền dữ liệu thị trường.
- **Tài khoản ảo chỉ tín hiệu:** Thử chiến lược với lệnh, khớp lệnh, vị thế, lãi/lỗ và đường vốn ảo mà không gửi lệnh tới môi giới.
- **Truy cập:** web máy tính, H5 di động, Web API, Agent Gateway và MCP. Mã ứng dụng khách nằm trong các kho riêng.

<a id="quick-start"></a>

## Bắt đầu nhanh

### Cài đặt bằng ảnh dựng sẵn

Cài Docker với Compose v2 trước. Cách này không cần Node.js hay Python cục bộ. Xem [tổng quan cài đặt](docs/getting-started/INSTALLATION.md).

Linux / macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.ps1 | iex
```

Trình cài đặt yêu cầu thông tin quản trị viên, tạo bí mật và khởi động container. Mở giao diện web rồi làm theo [hướng dẫn 30 phút](docs/getting-started/QUICKSTART_30_MINUTES.md).

| Dịch vụ | Địa chỉ cục bộ |
| --- | --- |
| Web máy tính | <http://127.0.0.1:8888> |
| H5 di động | <http://127.0.0.1:8889> |
| Kiểm tra API | <http://127.0.0.1:5000/api/health> |

**AWS Marketplace:** [bản Marketplace](https://aws.amazon.com/marketplace/pp/prodview-ywy4zb5wnsari) triển khai một nút. Phần mềm miễn phí; hạ tầng AWS có tính phí. Xem [hướng dẫn AWS](docs/deployment/AWS_MARKETPLACE_DEPLOYMENT.md).

<details>
<summary>Triển khai từ mã nguồn</summary>

### Triển khai từ mã nguồn

Cần Python 3 để chuẩn bị môi trường; dịch vụ chạy trong Docker. Trên Windows dùng `python` thay cho `python3`.

```bash
git clone https://github.com/OpenByteInc/QuantDinger.git
cd QuantDinger
python3 scripts/bootstrap_env.py
```

Trước khi chạy, đặt `ADMIN_USER`, `ADMIN_PASSWORD` và `ADMIN_EMAIL` tùy chọn trong `.env`. Công cụ khởi tạo sinh bí mật riêng cho cơ sở dữ liệu, chữ ký và mã hóa thông tin xác thực, đồng thời giữ các giá trị sẵn có.

```bash
docker compose up -d --build
docker compose ps
```

</details>

<a id="ai-agents-and-mcp"></a>

## AI Agent và MCP

Đưa trợ lý AI vào quy trình định lượng. Kết nối Cursor, Claude Code hoặc Codex qua MCP để nghiên cứu thị trường, phát triển chiến lược, kiểm thử và so sánh kết quả. Thông tin xác thực môi giới vẫn ở trên máy chủ của bạn.

[máy chủ MCP](mcp_server/README.md) · [thiết lập MCP](docs/agent/MCP_SETUP.md) · [bắt đầu với Agent](docs/agent/AGENT_QUICKSTART.md)

<a id="documentation"></a>

## Tài liệu

[Mục lục tài liệu](docs/README.md) cung cấp hướng dẫn tiếng Anh và tiếng Trung về cài đặt, cấu hình, tích hợp, sao lưu, xử lý lỗi và phát triển.

| Nhiệm vụ | Hướng dẫn |
| --- | --- |
| Cài đặt và cấu hình | [Cài đặt](docs/getting-started/INSTALLATION.md) · [Cấu hình](docs/deployment/CONFIGURATION_REFERENCE.md) |
| Viết chỉ báo và chiến lược | [Chỉ báo](docs/trading/INDICATOR_DEV_GUIDE.md) · [Strategy API V2](docs/trading/STRATEGY_DEV_GUIDE.md) |
| Dùng API và Agent | [Web API](docs/api/README.md) · [Agent Gateway](docs/agent/README.md) |
| Vận hành và phục hồi | [Sao lưu và phục hồi](docs/deployment/BACKUP_RESTORE_MIGRATION.md) · [Nâng cấp và khôi phục phiên bản](docs/deployment/UPGRADE_ROLLBACK.md) |
| Đóng góp an toàn | [Kiến trúc](docs/architecture/README.md) · [Chính sách bảo mật](SECURITY.md) |

<details>
<summary>Dành cho nhà phát triển: kiến trúc, mã nguồn và kiểm tra</summary>

<a id="architecture"></a>

## Kiến trúc

HTTP, điều khiển giao dịch, đánh giá nến đóng, lập lịch và tác vụ nền hữu hạn do các tiến trình riêng phụ trách. PostgreSQL lưu trạng thái nghiệp vụ bền vững; Kafka truyền sự kiện. Redis bộ nhớ đệm và Redis tác vụ có yêu cầu độ tin cậy khác nhau.

<p align="center"><img src="docs/screenshots/architecture-v5.png" alt="QuantDinger architecture" width="960"></p>

Worker đáng tin cậy quản lý thông tin xác thực và gửi lệnh. Mã chỉ báo, chiến lược không đáng tin chạy trong tiến trình sandbox con không có bí mật; từ chối chạy nếu không kích hoạt được cách ly Linux bắt buộc. Xem [tổng quan](docs/architecture/README.md), [vai trò tiến trình](docs/architecture/PROCESS_ROLES_AND_TASKS.md), [mở rộng](docs/deployment/DISTRIBUTED_RUNTIME_SCALING.md) và [sơ đồ có thể sửa](docs/screenshots/architecture-v5.svg).

<a id="repository-layout"></a>

## Cấu trúc kho mã

Kho này chứa backend, worker, tài nguyên triển khai, tài liệu, thư viện và MCP. [QuantDinger-Vue](https://github.com/OpenByteInc/QuantDinger-Vue) quản lý ứng dụng máy tính; [QuantDinger-Mobile](https://github.com/OpenByteInc/QuantDinger-Mobile) quản lý H5 và ứng dụng di động gốc. Compose dùng ảnh đã phát hành của chúng.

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

| Vị trí | Mục đích |
| --- | --- |
| `backend_api_python/app/` | Tuyến HTTP, dịch vụ nghiệp vụ, lược đồ, bộ chuyển đổi dữ liệu và điểm vào worker |
| `backend_api_python/migrations/` | Lược đồ cơ sở dữ liệu và dữ liệu khởi tạo có phiên bản |
| `backend_api_python/tests/`, `backend_api_python/scripts/` | Kiểm thử backend, bảo trì và chẩn đoán |
| `library/` | Ví dụ chỉ báo và chiến lược cộng đồng |
| `mcp_server/` | Gói MCP, hợp đồng công cụ và kiểm thử |
| `docs/` | Hướng dẫn sản phẩm, triển khai, API, giao dịch và kiến trúc |
| `deploy/`, `ops/` | Triển khai, bảng giám sát và cấu hình cảnh báo |
| `scripts/` | Khởi tạo, kiểm tra phiên bản, mã hóa và tài liệu |

Chi tiết: [hướng dẫn backend](backend_api_python/README.md), [ranh giới mô-đun](docs/architecture/MODULE_BOUNDARIES.md) và [hướng dẫn mở rộng](docs/architecture/EXTENSION_GUIDE.md).

<a id="development"></a>

## Phát triển

Dùng Python 3.12 và [DEVELOPMENT.md](DEVELOPMENT.md) để tạo môi trường ảo, cài phụ thuộc phát triển. Chạy các kiểm tra phù hợp từ gốc kho mã:

```bash
python scripts/check_docs.py
python scripts/check_version.py
python scripts/check_mojibake.py
docker compose config --quiet
cd backend_api_python
python -m pytest -m "not integration and not stress" --ignore=tests/release_gate -q
ruff check app scripts tests
```

Kiểm thử tích hợp và phát hành: [chính sách kiểm thử](docs/getting-started/TESTING.md). Thay đổi HTTP phải cập nhật OpenAPI và kiểm thử hợp đồng theo [quy ước API](docs/architecture/API_CONVENTIONS.md).

</details>

<a id="contributing"></a>

## Đóng góp

Đọc [CONTRIBUTING.md](CONTRIBUTING.md) và [lộ trình công khai](ROADMAP.md). Giữ phạm vi thay đổi rõ ràng và cung cấp kết quả xác minh. Đặt chỉ báo, chiến lược vào `library/` kèm ảnh xem trước hoặc bằng chứng kiểm thử. Xem [yêu cầu đóng góp thư viện](library/README.md#contributing).

<a id="community-and-support"></a>

## Cộng đồng và hỗ trợ

<p>
  <a href="https://t.me/quantdinger"><img src="docs/badges/telegram-group.svg" alt="Telegram"></a>
  <a href="https://discord.com/invite/tyx5B6TChr"><img src="https://img.shields.io/badge/Discord-Server-5865F2?style=for-the-badge&logo=discord" alt="Discord"></a>
  <a href="https://youtube.com/@quantdinger"><img src="https://img.shields.io/badge/YouTube-Channel-FF0000?style=for-the-badge&logo=youtube" alt="YouTube"></a>
  <a href="https://x.com/QuantDinger_EN"><img src="docs/badges/x-quantdinger.svg" alt="X"></a>
</p>

Báo lỗi, đề xuất: [GitHub issue](https://github.com/OpenByteInc/QuantDinger/issues). Báo lỗ hổng riêng tư theo [SECURITY.md](SECURITY.md). Giấy phép thương mại, thương hiệu và hỗ trợ triển khai: [support@quantdinger.com](mailto:support@quantdinger.com).

<a id="sponsors"></a>

## Nhà tài trợ

Cảm ơn Atlas Cloud hỗ trợ suy luận AI, Amazon Web Services hỗ trợ hạ tầng đám mây và OpenAI hỗ trợ công cụ phát triển nguồn mở. Open Byte Inc. đã tham gia NVIDIA Inception.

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
      <sub>Suy luận AI</sub>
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
      <sub>Hạ tầng đám mây</sub>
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
      <sub>Công cụ phát triển nguồn mở</sub>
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

<sub>OpenAI và logo là nhãn hiệu của OpenAI. Việc hiển thị ghi nhận hỗ trợ, không hàm ý chứng nhận hay bảo chứng sản phẩm.</sub>

<a id="license-and-responsible-use"></a>

## Giấy phép và trách nhiệm sử dụng

Backend theo [Apache License 2.0](LICENSE). Ứng dụng máy tính và di động có giấy phép nguồn khả dụng riêng. Tên và thương hiệu thuộc Open Byte Inc.; tuân theo [TRADEMARKS.md](TRADEMARKS.md). Thành phần bên thứ ba giữ giấy phép riêng; xem [chính sách phụ thuộc](docs/security/DEPENDENCY_POLICY.md).

Open Byte Inc. duy trì [bằng chứng tuân thủ OpenChain](docs/compliance/README.md) cho phạm vi chương trình quản lý đã xác định; không phải chứng nhận độc lập của phần mềm. Chỉ dùng cho nghiên cứu hợp pháp và giao dịch tuân thủ. Người vận hành chịu trách nhiệm về luật, điều khoản dữ liệu và quy tắc môi giới. Không cung cấp tư vấn đầu tư, pháp lý hay thuế; áp dụng điều khoản giấy phép tương ứng.

> Giao dịch thực có thể gửi lệnh thật. Hãy bắt đầu bằng mô phỏng và đọc [hướng dẫn an toàn](docs/trading/LIVE_TRADING_SAFETY.md). AI, kiểm thử lịch sử và ví dụ không bảo đảm kết quả tương lai.

<details>
<summary>Chất lượng và bảo mật</summary>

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

## Lời cảm ơn

Được xây dựng trên các dự án nguồn mở và cộng đồng dưới đây. Danh sách không bao quát mọi phụ thuộc hoặc giấy phép; khi phân phối lại phải giữ bản quyền, giấy phép, NOTICE và nghĩa vụ cung cấp nguồn.

[Flask](https://flask.palletsprojects.com/) · [Gunicorn](https://gunicorn.org/) · [Celery](https://docs.celeryq.dev/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [LangChain Core](https://github.com/langchain-ai/langchain) · [LangSmith SDK](https://github.com/langchain-ai/langsmith-sdk) · [LiteLLM](https://github.com/BerriAI/litellm) · [orjson](https://github.com/ijl/orjson) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/) · [Pandas](https://pandas.pydata.org/) · [NumPy](https://numpy.org/) · [yfinance](https://github.com/ranaroussi/yfinance) · [AkShare](https://github.com/akfamily/akshare) · [Vue.js](https://vuejs.org/) · [Ant Design Vue](https://antdv.com/) · [KLineCharts](https://github.com/klinecharts/KLineChart) · [ECharts](https://echarts.apache.org/) · [PDF.js](https://github.com/mozilla/pdf.js) · [ExcelJS](https://github.com/exceljs/exceljs) · [Papa Parse](https://github.com/mholt/PapaParse) · [fast-xml-parser](https://github.com/NaturalIntelligence/fast-xml-parser) · [fflate](https://github.com/101arrowz/fflate) · [Capacitor](https://capacitorjs.com/) · [bip-utils](https://github.com/ebellocchia/bip_utils) · [Prometheus](https://prometheus.io/) · [Grafana](https://grafana.com/)

Tên QuantDinger tri ân [Erwin Schrödinger](https://en.wikipedia.org/wiki/Erwin_Schr%C3%B6dinger).
