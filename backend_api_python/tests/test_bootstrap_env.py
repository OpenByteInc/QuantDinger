from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
import yaml


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bootstrap_env.py"
SPEC = importlib.util.spec_from_file_location("bootstrap_env", SCRIPT)
assert SPEC and SPEC.loader
bootstrap_env = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap_env)


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.ghcr.yml"])
def test_postgres_health_requires_tcp_before_migrations(filename: str) -> None:
    compose = yaml.safe_load((SCRIPT.parents[1] / filename).read_text(encoding="utf-8"))
    services = compose["services"]
    assert services["migration"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    # The temporary server used by initdb only accepts local socket connections.
    probe = " ".join(services["postgres"]["healthcheck"]["test"])
    assert "pg_isready -h 127.0.0.1" in probe


def test_first_start_only_populates_the_local_compose_url():
    from app import _configure_first_start_database
    from urllib.parse import unquote, urlsplit

    base = {"POSTGRES_USER": "custom", "POSTGRES_DB": "existing", "POSTGRES_PASSWORD": "x#/?@%"}
    placeholder = "postgresql://custom:@postgres:5432/existing"
    env = dict(base, DATABASE_URL=placeholder)
    _configure_first_start_database(env)
    assert env["DATABASE_URL"] == placeholder
    env["QD_COMPOSE_INLINE_DB"] = ""
    _configure_first_start_database(env)
    resolved = urlsplit(env["DATABASE_URL"])
    assert unquote(resolved.password) == base["POSTGRES_PASSWORD"]
    assert resolved.hostname == "postgres" and resolved.path == "/existing"
    for url in (resolved.geturl(), placeholder.replace("@postgres", "@remote"),
                placeholder + "?host=other", placeholder + "-other", ""):
        env["DATABASE_URL"] = url
        _configure_first_start_database(env)
        assert env["DATABASE_URL"] == url


def _template(path: Path) -> Path:
    path.write_text(
        "POSTGRES_PASSWORD=\nSECRET_KEY=\nCREDENTIAL_ENCRYPTION_KEY=\nDATABASE_URL=\n",
        encoding="utf-8",
    )
    return path


def test_bootstrap_generates_missing_credentials_without_printing_them(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    result = bootstrap_env.bootstrap_environment(
        env_file,
        _template(tmp_path / ".env.example"),
        tmp_path / "docker-compose.yml",
        probe_docker=False,
    )

    values = bootstrap_env._read_values(env_file)
    assert result == {"postgres_password_source": "generated", "created": "true"}
    assert re.fullmatch(r"[0-9a-f]{36}", values["POSTGRES_PASSWORD"])
    assert re.fullmatch(r"[0-9a-f]{64}", values["SECRET_KEY"])
    assert re.fullmatch(r"[0-9a-f]{64}", values["CREDENTIAL_ENCRYPTION_KEY"])


def test_bootstrap_preserves_existing_credentials(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "POSTGRES_PASSWORD=existing-db-secret\n"
        "SECRET_KEY=existing-session-secret\n"
        "CREDENTIAL_ENCRYPTION_KEY=existing-credential-secret\n",
        encoding="utf-8",
    )

    result = bootstrap_env.bootstrap_environment(
        env_file,
        _template(tmp_path / ".env.example"),
        tmp_path / "docker-compose.yml",
        probe_docker=False,
    )

    values = bootstrap_env._read_values(env_file)
    assert result["postgres_password_source"] == "configured"
    assert values["POSTGRES_PASSWORD"] == "existing-db-secret"
    assert values["SECRET_KEY"] == "existing-session-secret"
    assert values["CREDENTIAL_ENCRYPTION_KEY"] == "existing-credential-secret"


@pytest.mark.parametrize("password", ["", "123456", "chosen-password-with-symbols!"])
@pytest.mark.parametrize("existing", [False, True])
def test_bootstrap_admin_password_is_safe_and_stable(tmp_path, password, existing):
    template = _template(tmp_path / ".env.example")
    template.write_text(template.read_text() + f"ADMIN_PASSWORD={password}\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    if existing:
        env_file.write_text(f"POSTGRES_PASSWORD=existing-db-secret\nADMIN_PASSWORD={password}\n", encoding="utf-8")
    args = (env_file, template, tmp_path / "compose.yml")
    result = bootstrap_env.bootstrap_environment(*args, probe_docker=False)
    generated = bootstrap_env._read_values(env_file)["ADMIN_PASSWORD"]
    if password not in ("", "123456"):
        assert generated == password
    else:
        assert len(generated) >= 32 and generated != "123456"
    assert generated not in str(result)
    bootstrap_env.bootstrap_environment(*args, probe_docker=False)
    assert bootstrap_env._read_values(env_file)["ADMIN_PASSWORD"] == generated


def test_bootstrap_recovers_password_from_legacy_database_url(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "POSTGRES_PASSWORD=\n"
        "DATABASE_URL=postgresql://quantdinger:legacy%23password@postgres:5432/quantdinger\n"
        "SECRET_KEY=existing-session-secret\n"
        "CREDENTIAL_ENCRYPTION_KEY=existing-credential-secret\n",
        encoding="utf-8",
    )

    result = bootstrap_env.bootstrap_environment(
        env_file,
        _template(tmp_path / ".env.example"),
        tmp_path / "docker-compose.yml",
        probe_docker=False,
    )

    assert result["postgres_password_source"] == "database-url"
    assert bootstrap_env._read_values(env_file)["POSTGRES_PASSWORD"] == "legacy#password"


def test_bootstrap_refuses_unrecoverable_existing_volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=\nDATABASE_URL=\n", encoding="utf-8")
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(bootstrap_env, "_container_password", lambda _: "")
    monkeypatch.setattr(bootstrap_env, "_has_existing_database_volume", lambda _: True)

    with pytest.raises(bootstrap_env.BootstrapError, match="no recoverable PostgreSQL password"):
        bootstrap_env.bootstrap_environment(
            env_file,
            _template(tmp_path / ".env.example"),
            compose_file,
        )


def test_bootstrap_refuses_existing_env_when_docker_detection_misses(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=\nDATABASE_URL=\n", encoding="utf-8")

    with pytest.raises(bootstrap_env.BootstrapError, match="no recoverable PostgreSQL password"):
        bootstrap_env.bootstrap_environment(
            env_file,
            _template(tmp_path / ".env.example"),
            tmp_path / "docker-compose.yml",
            probe_docker=False,
        )


def test_bootstrap_allows_verified_new_database_with_existing_env(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_PASSWORD=\nDATABASE_URL=\n", encoding="utf-8")

    result = bootstrap_env.bootstrap_environment(
        env_file,
        _template(tmp_path / ".env.example"),
        tmp_path / "docker-compose.yml",
        probe_docker=False,
        allow_new_database=True,
    )

    assert result == {"postgres_password_source": "generated", "created": "false"}
    assert re.fullmatch(r"[0-9a-f]{36}", bootstrap_env._read_values(env_file)["POSTGRES_PASSWORD"])


def test_direct_compose_first_start_uses_one_password(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import first_start

    database = tmp_path / "db"
    handoff = tmp_path / "handoff"
    env = tmp_path / ".env"
    for folder in (database, handoff, env):
        folder.mkdir()
    _template(tmp_path / ".env.example")
    first_start.first_start(tmp_path, database, handoff)
    original = env.read_bytes()
    values = bootstrap_env._read_values(env)
    verifier = (handoff / "password").read_text()
    assert verifier.startswith("SCRAM-SHA-256$100000:")
    assert values["POSTGRES_PASSWORD"] not in verifier
    assert len(values["ADMIN_PASSWORD"]) >= 24
    with pytest.raises(first_start.BootstrapError):
        first_start.first_start(tmp_path, database, handoff)
    assert env.read_bytes() == original
    (database / "PG_VERSION").write_bytes(b"18")
    first_start.prepare(tmp_path, database, handoff)
    assert env.read_bytes() == original
    env.write_bytes(original.replace(values["POSTGRES_PASSWORD"].encode(), b"changed"))
    with pytest.raises(first_start.BootstrapError, match="mismatch"):
        first_start.prepare(tmp_path, database, handoff)
    assert (handoff / "password").read_text() == verifier


def test_first_start_converts_only_matching_legacy_handoff(tmp_path, monkeypatch):
    import secrets

    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import first_start

    path = tmp_path / "password"
    original = secrets.token_hex(18)
    path.write_text(original, encoding="ascii")
    with pytest.raises(first_start.BootstrapError, match="mismatch"):
        first_start.prepare_verifier(path, secrets.token_hex(18))
    assert path.read_text() == original
    first_start.prepare_verifier(path, original)
    verifier = path.read_text()
    assert verifier.startswith("SCRAM-SHA-256$100000:") and original not in verifier
    first_start.prepare_verifier(path, original)
    assert path.read_text() == verifier
    path.chmod(0o600)
    path.write_text(verifier.replace(":", ":!", 1))
    with pytest.raises(first_start.BootstrapError, match="mismatch"):
        first_start.prepare_verifier(path, original)
    assert path.read_text() == verifier.replace(":", ":!", 1)
    previous = first_start._scram_verifier(original, secrets.token_bytes(16), 4096)
    path.write_text(previous)
    first_start.prepare_verifier(path, original)
    assert path.read_text() == previous


@pytest.mark.parametrize("existing", ["db/PG_VERSION", "backend.env", "backend_api_python/.env", ".env"])
def test_direct_compose_cannot_replace_missing_legacy_password(tmp_path, monkeypatch, existing):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import first_start

    (tmp_path / "db").mkdir()
    marker = tmp_path / existing
    marker.parent.mkdir(exist_ok=True)
    marker.write_bytes(b"existing")
    _template(tmp_path / ".env.example")
    with pytest.raises(first_start.BootstrapError):
        first_start.first_start(tmp_path, tmp_path / "db", tmp_path)
    assert marker.read_bytes() == b"existing"
    assert not (tmp_path / "password").exists()
    assert (tmp_path / ".env").exists() == (existing == ".env")
