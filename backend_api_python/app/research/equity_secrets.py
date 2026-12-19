"""Provision independent, volume-scoped research credentials before first use."""

import os
from pathlib import Path
import secrets
import tempfile


ROOT = Path("/run/research")
_CREDENTIAL_FILES = {
    "RESEARCH_TOKEN": Path("token/key"),
    "RESEARCH_READ_PASSWORD": Path("reader/key"),
    "RESEARCH_DB_PASSWORD": Path("writer/key"),
}


def credential(name: str) -> str:
    supplied = os.getenv(name)
    if supplied:
        return supplied
    try:
        return (ROOT / _CREDENTIAL_FILES[name]).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def initialize() -> None:
    for name, relative_path in _CREDENTIAL_FILES.items():
        key = ROOT / relative_path
        if not key.exists():
            # Publish a complete file exactly once, including on concurrent starts.
            with tempfile.NamedTemporaryFile(dir=key.parent, delete=False) as output:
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
            raise RuntimeError(f"Empty research credential for {key.parent.name}")


if __name__ == "__main__":
    initialize()
