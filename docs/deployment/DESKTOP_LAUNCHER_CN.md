# QuantDinger 本地启动器

在 Windows 或 macOS 上全新安装，共用一个启动包。已有源码或 Compose 部署请沿用原来的管理方式，启动器不会接管服务或导入账户。

[首次启动](#首次启动) · [校验下载](#校验下载) · [日常管理](#日常管理) · [存储与恢复](#存储与恢复) · [常见问题](#常见问题) · [English](DESKTOP_LAUNCHER.md)

## 首次启动

1. **安装 Docker Desktop**<br>
   [下载 Docker Desktop](https://www.docker.com/products/docker-desktop/) · [Windows 安装指南](https://docs.docker.com/desktop/setup/install/windows-install/) · [Mac 安装指南](https://docs.docker.com/desktop/setup/install/mac-install/)<br>
   选择 Linux 容器，Windows 建议使用 WSL 2。至少准备 8 GB 内存和 20 GB 可用磁盘，数据与备份另计。
2. **下载并完整解压**<br>
   [下载启动包 ZIP](https://quantdinger.com/assets/launcher/QuantDinger-Launcher.zip) · [SHA-256 文件](https://quantdinger.com/assets/launcher/QuantDinger-Launcher.zip.sha256) · [如何校验](#校验下载)<br>
   解压后打开 `QuantDinger` 文件夹。请保留全部文件，不要在压缩包内运行或单独下载脚本。
3. **双击对应系统的启动文件**<br>
   首次启动会打开 Docker Desktop、选择空闲端口并下载服务镜像。请保持终端窗口打开。
    - **Windows** `QuantDinger-Start.bat`
    - **macOS** `QuantDinger-Start.command`
4. **登录本地工作台**<br>
   网页和 API 就绪后，在私密环境中输入 **Y** 查看账户 `quantdinger` 的随机初始密码。浏览器会自动打开。登录后请在个人资料中修改密码，先使用模拟交易。<br>
   [打开 localhost:8888](http://localhost:8888/) · 如果端口被占用，请使用启动器显示的地址。

**其他安装方式** · [Windows PowerShell](https://quantdinger.com/doc/deployment/WINDOWS_INSTALLATION_CN.html) · [Linux / macOS 终端](https://quantdinger.com/doc/deployment/LINUX_MACOS_INSTALLATION_CN.html) · [服务器部署](https://quantdinger.com/doc/getting-started/INSTALLATION_CN.html) · [GitHub 发布页](https://github.com/OpenByteInc/QuantDinger/releases)

## 校验下载

在 ZIP 所在文件夹中运行对应命令，将输出的 64 位十六进制摘要与同次下载的 [SHA-256 文件](https://quantdinger.com/assets/launcher/QuantDinger-Launcher.zip.sha256) 逐位比对，忽略大小写。不一致时请勿运行，重新下载这两个文件。

**Windows · PowerShell**

```powershell
(Get-FileHash .\QuantDinger-Launcher.zip -Algorithm SHA256).Hash
```

**macOS · 终端**

```bash
shasum -a 256 QuantDinger-Launcher.zip
```

## 日常管理

**旧版启动器用户请先更新启动包。** 下载并校验最新 ZIP，解压到新目录。暂停实盘策略，核对挂单并等待未完成任务结束，再从**新目录**运行 `QuantDinger-Update.bat` 或 `QuantDinger-Update.command`。即使后端版本相同，也要执行一次更新。保留原有桌面数据目录。Start 沿用已安装的配置，Update 才会应用包内的新部署模板，补齐行情推送与投研服务。后续备份和更新请使用新目录中的启动器。

在解压目录中双击下列文件。诊断、备份和恢复请从管理菜单进入。界面跟随系统语言，可用 `QD_LAUNCHER_LANG=zh` 或 `en` 切换。

| 系统 | 管理菜单 | 更新 | 停止 |
| --- | --- | --- | --- |
| Windows | `QuantDinger-Launcher.bat` | `QuantDinger-Update.bat` | `QuantDinger-Stop.bat` |
| macOS | `QuantDinger.app` 或 `QuantDinger-Launcher.command` | `QuantDinger-Update.command` | `QuantDinger-Stop.command` |

首次启动会查询最新稳定后端版本并锁定镜像摘要。之后沿用保存的端口和镜像。跳过显示密码后可以再次双击启动。初始密码也保存在当前部署的私有 `.env` 文件中，修改它无法重置已有账户的密码。请勿分享终端截图、备份或本地配置。

| 操作 | 效果 |
| --- | --- |
| 启动 | 检查 Docker、网页和 API，打开本地页面。 |
| 诊断 | 检查网页、移动端及各自的 API 连通性、行情推送、投研数据库、投研接口和采集进程，并列出旧模板缺少的服务。 |
| 停止 | 仅停止启动器管理的服务，保留数据卷和配置。 |
| 备份 | 停机后备份本地卷、配置、加密密钥和镜像引用，完成后保持停止。当前版本共 9 个卷，其中 4 个用于投研，兼容旧版的 5 卷备份。 |
| 更新 | 展示当前与最新稳定后端版本。确认后先备份，再恢复到新卷，刷新包括网页与移动端在内的镜像并启动。 |
| 恢复 | 输入可信本地备份的编号，校验文件后恢复到新卷，完成后保持停止。 |

**输入 YES 前**，请暂停实盘策略、核对券商挂单并等待长任务结束。停止本地服务不会撤销交易所挂单。更新完成后会启动服务，可能恢复任务。恢复旧数据后，再次启动前请核对外部账户状态。请勿同时运行新旧两份数据。

## 存储与恢复

启动器使用 `quantdinger-desktop` 项目，配置目录为 `~/.quantdinger/desktop`，Windows 下为 `%USERPROFILE%\.quantdinger\desktop`。`current` 文件记录当前部署目录名。请限制目录访问权限。辅助程序在禁用网络的独立 Python 容器内执行，不挂载 Docker 控制套接字。

- `backups/<编号>/` 是包含凭据的**未加密冷备份**。请使用加密存储，并在其他安全位置保留副本。仅恢复自己可信的备份，校验和只能检测损坏，无法证明来源。
- 升级前为未压缩的备份及一份额外数据副本预留空间。旧卷和失败的临时部署会保留。升级期间不要清理 Docker 卷。自定义宿主机挂载及无关文件不在备份范围内。
- 更新失败时先运行诊断。若备份已完成，选择恢复并输入编号，核对状态后再启动。全新电脑也可以先将启动器生成的备份目录复制到 `backups/` 下，再选择恢复。
- 更新使用随包附带的 Compose 模板刷新服务镜像。启动器或服务架构有变化时请下载新版启动包。

## 常见问题

[安装故障排查](https://quantdinger.com/doc/deployment/INSTALL_TROUBLESHOOTING_CN.html) · [Windows 安装](https://quantdinger.com/doc/deployment/WINDOWS_INSTALLATION_CN.html) · [macOS 安装](https://quantdinger.com/doc/deployment/LINUX_MACOS_INSTALLATION_CN.html)

请使用支持 `config --lock-image-digests` 的新版 Docker Compose，并确保可以访问 GitHub、Docker Hub 和 GHCR。无需在电脑上另装 Python、Node.js 或 Git。

若 Docker 无法启动，请确认 Desktop 的本地 Linux 引擎、Compose 版本和磁盘空间。若已有配置的端口被占用，请释放端口后重试。拉取镜像失败时请检查网络。保持官方容器名可用，已有部署按原方式管理。

源码启动器未做操作系统签名。若系统或组织策略阻止执行，请核验来源，并选择官方命令行安装方案，保留系统安全设置。可信的 Mac 副本若丢失可执行权限，可在解压目录运行 `bash QuantDinger-Start.command`。若 Mac 启动器被意外中断，确认没有其他启动器进程后，才可移除桌面配置目录下的空 `lock` 目录。
