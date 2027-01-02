"""Audit the production lock and propagate every finding and audit failure."""

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    result = subprocess.run(
        [
            sys.executable, "-m", "pip_audit", "-r", "requirements.lock", "--no-deps",
            "--disable-pip", "--strict", "--progress-spinner", "off",
        ],
        cwd=ROOT,
        check=False,
    )
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
