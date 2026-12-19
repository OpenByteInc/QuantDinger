"""Initialize only a pristine source checkout before PostgreSQL starts."""

import hashlib
import hmac
import os
import secrets
import sys
import tempfile
from base64 import b64decode, b64encode
from pathlib import Path

from bootstrap_env import BootstrapError, _read_values, bootstrap_environment

_ITERATIONS = 100_000
_PREFIX = "SCRAM-SHA-256$"


def _scram_verifier(password: str, salt: bytes, iterations: int = _ITERATIONS) -> str:
    """Produce the pg_authid verifier accepted by initdb before a libpq connection exists."""
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")
    encoded_salt, stored_key, server_key = (b64encode(part).decode("ascii") for part in (salt, stored, server))
    return f"{_PREFIX}{iterations}:{encoded_salt}${stored_key}:{server_key}"


def prepare_verifier(secret: Path, password: str) -> None:
    mismatch = "Database password mismatch. Restore the original .env and database volume."
    if secret.is_symlink() or not password or not password.isascii():
        raise BootstrapError(mismatch)
    if secret.exists():
        try:
            previous = secret.read_text(encoding="ascii")
            if previous.startswith(_PREFIX):
                count, encoded_salt = previous[len(_PREFIX):].split("$", 1)[0].split(":", 1)
                # Only verify the earlier PostgreSQL default in existing volumes.
                if count not in ("4096", str(_ITERATIONS)):
                    raise BootstrapError(mismatch)
                salt = b64decode(encoded_salt, validate=True)
                if len(salt) != 16 or not hmac.compare_digest(previous, _scram_verifier(password, salt, int(count))):
                    raise BootstrapError(mismatch)
                return
        except ValueError as exc:
            raise BootstrapError(mismatch) from exc
        # Replace a legacy handoff only when it matches the existing .env.
        if not hmac.compare_digest(previous, password):
            raise BootstrapError(mismatch)
    verifier = _scram_verifier(password, secrets.token_bytes(16))
    with tempfile.TemporaryDirectory(dir=secret.parent) as temp:
        candidate = Path(temp) / "verifier"
        candidate.write_text(verifier, encoding="ascii")
        if os.name != "nt":
            candidate.chmod(0o400)
        candidate.replace(secret)


def first_start(workspace: Path, database: Path, handoff: Path) -> None:
    env = workspace / ".env"
    legacy = (workspace / "backend.env", workspace / "backend_api_python" / ".env")
    if (any(database.iterdir()) or env.is_symlink() or env.is_file()
            or any(path.exists() for path in legacy)):
        raise BootstrapError(
            "Existing data or configuration detected. Restore POSTGRES_PASSWORD in .env "
            "or run scripts/bootstrap_env.py to recover it. No password was replaced."
        )
    # Compose can pre-create an empty directory for a missing file bind.
    if env.is_dir():
        env.rmdir()
    with tempfile.TemporaryDirectory(dir=workspace) as temp:
        candidate = Path(temp) / ".env"
        bootstrap_environment(candidate, workspace / ".env.example", workspace / "docker-compose.yml",
                              probe_docker=False)
        with candidate.open("a", encoding="utf-8") as stream:
            stream.write("\n# Keep file-based database authentication on subsequent Compose starts.\n"
                         "QD_COMPOSE_INLINE_DB=\n")
        if hasattr(os, "chown") and os.getuid() == 0:
            owner = (workspace / ".env.example").stat()
            if os.getenv("QD_FIRST_START_HARDENED") == "true":
                # The locked migration process reads the file before the API entrypoint runs.
                candidate.chmod(0o600)
                os.chown(candidate, 10001, 10001)
            elif owner.st_uid:
                os.chown(candidate, owner.st_uid, owner.st_gid)
        candidate.rename(env)
        prepare_verifier(handoff / "password", _read_values(env)["POSTGRES_PASSWORD"])


def prepare(workspace: Path, database: Path, handoff: Path) -> None:
    env = workspace / ".env"
    if not env.is_symlink() and env.is_file():
        values = _read_values(env)
        if values.get("QD_COMPOSE_INLINE_DB") == "" and values.get("POSTGRES_PASSWORD"):
            prepare_verifier(handoff / "password", values["POSTGRES_PASSWORD"])
            return
    first_start(workspace, database, handoff)


if __name__ == "__main__":
    os.umask(0o077)
    prepare(Path("/workspace"), Path("/existing-db"), Path("/first-start"))
    os.execv(sys.executable, [sys.executable, "-m", "app.commands.sync_env", "--workspace", "/workspace"])
