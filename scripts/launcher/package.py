"""Build a small, allowlisted launcher archive without application or user data."""

import hashlib
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[2]
FILES = (
    "LICENSE",
    ".env.example",
    "docker-compose.ghcr.yml",
    "scripts/bootstrap_env.py",
    "scripts/launcher/desktop.ps1",
    "scripts/launcher/desktop.sh",
    "scripts/launcher/state.py",
    "scripts/launcher/messages.tsv",
    "QuantDinger.app/Contents/MacOS/QuantDinger",
    "QuantDinger.app/Contents/Info.plist",
    "docs/deployment/DESKTOP_LAUNCHER.md",
    "docs/deployment/DESKTOP_LAUNCHER_CN.md",
    *(
        f"QuantDinger-{action}.{ext}"
        for action in ("Start", "Stop", "Update", "Launcher")
        for ext in ("bat", "command")
    ),
)


def build(output):
    output.mkdir(parents=True, exist_ok=True)
    zip_path = output / "QuantDinger-Launcher.zip"
    with ZipFile(zip_path, "w") as archive:
        for name in FILES:
            source = ROOT / name
            if not source.is_file() or source.is_symlink():
                raise ValueError(f"Missing or unexpected launcher file: {name}")
            data = source.read_bytes().replace(b"\r\n", b"\n")
            if name.endswith(".bat"):
                data = data.replace(b"\n", b"\r\n")
            info = ZipInfo(f"QuantDinger/{name}")
            info.create_system = 3
            executable = name.endswith((".command", ".sh", "/MacOS/QuantDinger"))
            info.external_attr = (0o100755 if executable else 0o100644) << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED)
    checksum = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    zip_path.with_suffix(".zip.sha256").write_text(
        f"{checksum}  {zip_path.name}\n", encoding="ascii"
    )
    return zip_path


if __name__ == "__main__":
    print(build(Path(sys.argv[1])))
