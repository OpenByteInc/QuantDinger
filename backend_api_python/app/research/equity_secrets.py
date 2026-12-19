"""Provision independent, volume-scoped research credentials before first use."""

import os
from pathlib import Path
import secrets
import tempfile


ROOT = Path("/run/research")
_ROLES = {"RESEARCH_TOKEN": "token", "RESEARCH_READ_PASSWORD": "reader", "RESEARCH_DB_PASSWORD": "writer"}


def credential(name: str) -> str:
    supplied = os.getenv(name)
    if supplied:
        return supplied
    try:
        return (ROOT / _ROLES[name] / "key").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def initialize() -> None:
    for name, role in _ROLES.items():
        folder = ROOT / role
        key = folder / "key"
        if not key.exists():
            # Publish a complete file exactly once, including on concurrent starts.
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as output:
                temporary = Path(output.name)
                output.write((os.getenv(name) or secrets.token_hex(32)).encode("ascii"))
            try:
                if os.name != "nt":
                    temporary.chmod(0o444)
                try:
                    key.hardlink_to(temporary)
                except FileExistsError:
                    pass
            finally:
                temporary.unlink(missing_ok=True)
        if not key.read_bytes().strip():
            raise RuntimeError(f"Empty research credential for {role}")


if __name__ == "__main__":
    initialize()
