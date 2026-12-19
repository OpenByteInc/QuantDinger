"""Initialize only a pristine source checkout before PostgreSQL starts."""

import os
from pathlib import Path
import sys
import tempfile

from bootstrap_env import BootstrapError, _read_values, bootstrap_environment


def write_password(secret: Path, password: str) -> None:
    if secret.is_file():
        if secret.read_text(encoding="ascii") != password:
            raise BootstrapError("Database password mismatch. Restore the original .env and database volume.")
        return
    with secret.open("x", encoding="ascii") as output:
        output.write(password)
    if os.name != "nt":
        secret.chmod(0o444)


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
        write_password(handoff / "password", _read_values(env)["POSTGRES_PASSWORD"])


def prepare(workspace: Path, database: Path, handoff: Path) -> None:
    env = workspace / ".env"
    if not env.is_symlink() and env.is_file():
        values = _read_values(env)
        if values.get("QD_COMPOSE_INLINE_DB") == "" and values.get("POSTGRES_PASSWORD"):
            write_password(handoff / "password", values["POSTGRES_PASSWORD"])
            return
    first_start(workspace, database, handoff)


if __name__ == "__main__":
    os.umask(0o077)
    prepare(Path("/workspace"), Path("/existing-db"), Path("/first-start"))
    os.execv(sys.executable, [sys.executable, "-m", "app.commands.sync_env", "--workspace", "/workspace"])
