"""Build a small, allowlisted launcher archive without application or user data."""

import hashlib
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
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


def write_archive(zip_path):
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


def build(*, website=False):
    output = Path.cwd().resolve()
    if website:
        for part in ("assets", "launcher"):
            output = output / part
            if output.is_symlink() or output.resolve() != output:
                raise ValueError("Launcher output directory must not be redirected")
            output.mkdir(exist_ok=True)

    # Replace directory entries instead of writing through existing file links.
    with TemporaryDirectory(dir=output) as staging:
        archive = Path(staging) / "QuantDinger-Launcher.zip"
        write_archive(archive)
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest = archive.with_suffix(".zip.sha256")
        manifest.write_text(f"{checksum}  {archive.name}\n", encoding="ascii", newline="\n")
        destination = archive.replace(output / archive.name)
        manifest.replace(output / manifest.name)
        return destination


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["assets/launcher"]):
        sys.exit("Usage: python package.py [assets/launcher]")
    print(build(website=len(sys.argv) == 2))
