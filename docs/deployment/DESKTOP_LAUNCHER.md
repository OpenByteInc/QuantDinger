# QuantDinger desktop launcher

One download for a new Windows or macOS installation. Keep managing existing source and Compose deployments separately. The launcher does not take over services or import accounts.

[Start](#start) · [Verify download](#verify-download) · [Manage](#manage) · [Storage and recovery](#storage-and-recovery) · [Troubleshooting](#troubleshooting) · [简体中文](DESKTOP_LAUNCHER_CN.md)

## Start

1. **Install Docker Desktop**<br>
   [Get Docker Desktop](https://www.docker.com/products/docker-desktop/) · [Windows guide](https://docs.docker.com/desktop/setup/install/windows-install/) · [Mac guide](https://docs.docker.com/desktop/setup/install/mac-install/)<br>
   Use Linux containers and WSL 2 on Windows. Allow at least 8 GB RAM and 20 GB free disk space, plus room for data and backups.
2. **Download and extract the entire ZIP**<br>
   [Download launcher ZIP](https://quantdinger.com/assets/launcher/QuantDinger-Launcher.zip) · [SHA-256 file](https://quantdinger.com/assets/launcher/QuantDinger-Launcher.zip.sha256) · [How to verify](#verify-download)<br>
   Open the extracted `QuantDinger` folder. Keep all files together. Do not run from inside the ZIP or download individual scripts.
3. **Double-click the file for your system**<br>
   Keep the terminal open while the launcher starts Docker Desktop, chooses free local ports and downloads service images.
    - **Windows** `QuantDinger-Start.bat`
    - **macOS** `QuantDinger-Start.command`
4. **Sign in locally**<br>
   Once the web and API checks pass, type **Y** in a private terminal to see the initial password for `quantdinger`. Your browser opens automatically. Change the password in your profile and start in paper mode.<br>
   [Open localhost:8888](http://localhost:8888/) · If this port is busy, use the address shown in the terminal.

**Other installation methods** · [Windows PowerShell](https://quantdinger.com/doc/deployment/WINDOWS_INSTALLATION.html) · [Linux / macOS terminal](https://quantdinger.com/doc/deployment/LINUX_MACOS_INSTALLATION.html) · [Server setup](https://quantdinger.com/doc/getting-started/INSTALLATION.html) · [GitHub releases](https://github.com/OpenByteInc/QuantDinger/releases)

## Verify download

In the folder containing the ZIP, run the command for your system. Compare all 64 hex digits with the matching [SHA-256 file](https://quantdinger.com/assets/launcher/QuantDinger-Launcher.zip.sha256), ignoring case. If they differ, stop and download both files again.

**Windows · PowerShell**

```powershell
(Get-FileHash .\QuantDinger-Launcher.zip -Algorithm SHA256).Hash
```

**macOS · Terminal**

```bash
shasum -a 256 QuantDinger-Launcher.zip
```

## Manage

**Upgrading an older launcher installation?** Download and verify the latest ZIP, then extract it into a new folder. Pause live strategies, check open orders and wait for pending jobs. Run `QuantDinger-Update.bat` or `QuantDinger-Update.command` from the **new folder**, even if the backend version is unchanged. Keep the existing desktop data directory. Start reuses the installed configuration. Update applies the bundled Compose template, including chart streaming and research services. Use the new folder for future backups and updates.

Double-click these files in the extracted folder. Use the menu for diagnostics, backups and restores. The launcher follows the system language or accepts `QD_LAUNCHER_LANG=en` or `zh`.

| System | Menu | Update | Stop |
| --- | --- | --- | --- |
| Windows | `QuantDinger-Launcher.bat` | `QuantDinger-Update.bat` | `QuantDinger-Stop.bat` |
| macOS | `QuantDinger.app` or `QuantDinger-Launcher.command` | `QuantDinger-Update.command` | `QuantDinger-Stop.command` |

The first start resolves the latest stable backend and pins image digests. Subsequent starts reuse these images and ports. If you skipped the password prompt, open Start again. The private `.env` in the active folder also contains the initial password. Changing this file does not reset an existing account. Never share terminal screenshots, backups or local configuration.

| Action | Result |
| --- | --- |
| Start | Checks Docker and the web and API endpoints, then opens the local page. |
| Diagnostics | Checks web and mobile HTTP endpoints and their API routes, chart streaming, the research database and reader, and the collector process. Lists services missing from older templates. |
| Stop | Stops only the desktop Compose project. Keeps volumes and settings. |
| Backup | Stops services and saves the local volumes, configuration, encryption keys and image references. Current installations use nine volumes, including four for research. Older five-volume backups are supported. Services stay stopped. |
| Update | Displays the installed and stable backend versions. After confirmation, backs up and restores into new volumes, refreshes image pins including web and mobile, then starts the updated stack. |
| Restore | Select a trusted local backup by ID. Verifies checksums and restores into new volumes. Leaves the services stopped. |

**Before typing YES**, pause live strategies, reconcile orders with the broker and finish pending jobs. Stopping local services does not cancel exchange orders. Updates start the new deployment and can resume jobs. Review external account state before starting restored data. Never run both copies.

## Storage and recovery

Data belongs to the `quantdinger-desktop` project. The launcher keeps configuration under `~/.quantdinger/desktop` (`%USERPROFILE%\.quantdinger\desktop` on Windows). The `current` file identifies the active directory. Keep this directory private. The helper runs Python inside an isolated container with networking disabled and no Docker socket.

- `backups/<ID>/` contains an **unencrypted** cold backup, including credentials. Use encrypted storage and keep a second protected copy off the machine. Only restore your own trusted backups. Checksums detect damage, not authorship.
- Reserve room for the uncompressed backup and an additional copy of the data. Old volumes and failed staging directories are retained. Do not prune volumes during an upgrade. Custom host mounts and unrelated files are outside the backup.
- If an update fails, run Diagnostics. If a backup completed, use Restore and choose its ID. Start only after checking the state. A backup made with this launcher can also be placed under `backups/` on a clean desktop installation before choosing Restore.
- Update refreshes service images using the bundled Compose template. Download a new launcher package for launcher or topology changes.

## Troubleshooting

[Installation troubleshooting](https://quantdinger.com/doc/deployment/INSTALL_TROUBLESHOOTING.html) · [Windows setup](https://quantdinger.com/doc/deployment/WINDOWS_INSTALLATION.html) · [macOS setup](https://quantdinger.com/doc/deployment/LINUX_MACOS_INSTALLATION.html)

Use a recent Compose version supporting `config --lock-image-digests` and allow access to GitHub, Docker Hub and GHCR. No host Python, Node.js or Git installation is required.

If Docker cannot start, check Desktop's local Linux engine, Compose version and available disk space. If a saved port is busy, free it before restarting. If registry access fails, check your network and retry. Keep the official service names available. Manage any previous installation through its own commands.

The source launchers are unsigned. If the OS or your organization blocks them, verify the source and use the documented terminal installer instead of disabling system protections. For a trusted Mac checkout with lost file modes, run `bash QuantDinger-Start.command` from the extracted directory. If a Mac session was interrupted, verify no launcher is running before removing the empty `lock` directory under desktop storage.
