"""Run pip-audit on the production lock and surface the temporary Pillow review."""

import json
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REVIEW_EXPIRES = date(2027, 1, 15)
ADVISORY = "CVE-2026-137940"


def reviewed_pillow_only(dependencies: list[dict], today: date, app: Path) -> bool:
    # https://github.com/advisories/GHSA-rr9w-vmjp-9cg9
    # The reviewed QR and PDF paths do not use ImageMath. Recheck if either changes.
    versions = {dep["name"]: dep["version"] for dep in dependencies}
    findings = [
        (dep["name"], dep["version"], vuln["id"], vuln["fix_versions"])
        for dep in dependencies
        for vuln in dep["vulns"]
    ]
    return (
        findings == [("pillow", "13.0.0", ADVISORY, [])]
        and today < REVIEW_EXPIRES
        and versions.get("qrcode") == "8.2"
        and versions.get("reportlab") == "5.0.1"
        and app.is_dir()
        and not any(b"imagemath" in path.read_bytes().lower() for path in app.rglob("*.py"))
    )


def main() -> int:
    result = subprocess.run(
        [
            sys.executable, "-m", "pip_audit", "-r", "requirements.lock", "--no-deps",
            "--disable-pip", "--strict", "--progress-spinner", "off", "--format", "json",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 1 or not result.stdout.strip():
        return result.returncode

    dependencies = json.loads(result.stdout)["dependencies"]
    for dep in dependencies:
        for vuln in dep["vulns"]:
            print(dep["name"], dep["version"], vuln["id"], "Fix versions:", vuln["fix_versions"])
    if not reviewed_pillow_only(dependencies, datetime.now(UTC).date(), ROOT / "app"):
        return 1
    print(
        f"::warning::Pillow 13.0.0 {ADVISORY} remains unpatched. ImageMath unused. "
        f"Upgrade when a fix is available. Review expires {REVIEW_EXPIRES} UTC."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
