"""Prepare local deployments and cold backups inside an offline helper container."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tarfile
from pathlib import Path

from bootstrap_env import _read_values, _set_value, bootstrap_environment

ROOT = Path("/state")
KIT = Path("/kit")
VOLUMES = (
    "postgres_data",
    "backend_logs",
    "backend_data",
    "celery_redis_data",
    "kafka_data",
    "research_db",
    "research_token",
    "research_reader",
    "research_writer",
)
FILES = (".env", ".env.example", "compose.yml", "images.yml")
MOUNTS = Path("/volumes")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def slot(name):
    require(re.fullmatch(r"qd[a-f0-9]{16}", name), "Invalid deployment ID")
    path = ROOT / name
    require(not path.is_symlink(), "Unexpected link")
    return path


def write_storage(target):
    lines = ["volumes:"]
    for volume in VOLUMES:
        lines += [
            f"  {volume}:",
            "    external: true",
            f"    name: {target.name}_{volume}",
        ]
    (target / "storage.yml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def prepare(target, version, ports):
    require(re.fullmatch(r"\d+\.\d+\.\d+", version), "Invalid release")
    env = target / ".env"
    template = target / ".env.example"
    compose = target / "compose.yml"
    fresh = not target.exists()
    if fresh:
        require(
            len(ports) == len(set(ports)) == 6
            and all(1024 <= p <= 65535 for p in ports),
            "Invalid ports",
        )
        target.mkdir(mode=0o700)
    else:
        values = _read_values(env)
        for key in (
            "SECRET_KEY",
            "CREDENTIAL_ENCRYPTION_KEY",
            "POSTGRES_PASSWORD",
            "ADMIN_PASSWORD",
        ):
            require(values.get(key), "Missing existing credential: " + key)
        require(values["ADMIN_PASSWORD"] != "123456", "Insecure existing password")
        require(not ports, "Existing ports must be preserved")

    shutil.copyfile(KIT / ".env.example", template)
    text = (KIT / "docker-compose.ghcr.yml").read_text(encoding="utf-8")
    prefix, volumes = text.split("\nvolumes:\n")
    definitions, networks = volumes.split("\nnetworks:\n")
    expected = "".join(f"  {v}:\n    driver: local\n" for v in VOLUMES)
    require(definitions.strip() == expected.strip(), "Review desktop volume layout")
    # The desktop override declares external volumes. They cannot also specify a driver.
    compose.write_text(prefix + "\nnetworks:\n" + networks, encoding="utf-8")
    bootstrap_environment(env, template, compose, probe_docker=False)
    _set_value(env, "BACKEND_TAG", version)
    if fresh:
        web, mobile, api, db, cache, kafka = ports
        for key, value in {
            "FRONTEND_PORT": web,
            "MOBILE_PORT": mobile,
            "FRONTEND_URL": f"http://localhost:{web},http://localhost:{mobile}",
            "BACKEND_PORT": f"127.0.0.1:{api}",
            "DB_PORT": f"127.0.0.1:{db}",
            "REDIS_BIND": f"127.0.0.1:{cache}",
            "KAFKA_PORT": f"127.0.0.1:{kafka}",
            "REDIS_PASSWORD": secrets.token_hex(24),
            "CELERY_REDIS_PASSWORD": secrets.token_hex(24),
        }.items():
            _set_value(env, key, str(value))
        (target / "first-login").touch()
    write_storage(target)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(source, name):
    require(re.fullmatch(r"\d{8}-\d{6}-[a-f0-9]{6}", name), "Invalid backup ID")
    folder = ROOT / "backups" / name
    folder.mkdir(parents=True, mode=0o700)
    for item in FILES:
        shutil.copyfile(source / item, folder / item)
    with tarfile.open(folder / "data.tar", "w") as archive:
        for volume in VOLUMES:
            path = MOUNTS / volume
            require(path.is_dir(), "Missing volume")
            archive.add(
                path,
                arcname=volume,
                filter=lambda member: local_member(member, str(MOUNTS)),
            )
    hashes = {item: digest(folder / item) for item in (*FILES, "data.tar")}
    (folder / "complete.json").write_text(json.dumps(hashes), encoding="utf-8")


def restore(target, name):
    require(re.fullmatch(r"\d{8}-\d{6}-[a-f0-9]{6}", name), "Invalid backup ID")
    folder = ROOT / "backups" / name
    hashes = json.loads((folder / "complete.json").read_text(encoding="utf-8"))
    for item in (*FILES, "data.tar"):
        require(digest(folder / item) == hashes[item], "Damaged backup: " + item)
    for volume in VOLUMES:
        require(not any((MOUNTS / volume).iterdir()), "Restore requires empty volumes")
    target.mkdir(mode=0o700)
    for item in FILES:
        shutil.copyfile(folder / item, target / item)
    write_storage(target)
    with tarfile.open(folder / "data.tar", "r") as archive:
        archive.extractall(MOUNTS, filter=local_member, numeric_owner=True)


def local_member(member, destination):
    parts = Path(member.name).parts
    require(parts and parts[0] in VOLUMES and ".." not in parts, "Invalid volume path")
    require(member.isfile() or member.isdir(), "Unexpected backup entry")
    # Keep Linux UID/GID and restrictive database permissions across Docker Desktop hosts.
    return tarfile.tar_filter(member, destination)


def main(action, name, *args):
    os.umask(0o077)
    target = slot(name)
    if action == "init":
        require(not target.exists() and len(args) == 7, "Invalid installation")
        for volume in VOLUMES:
            require(not any((MOUNTS / volume).iterdir()), "New volumes required")
        prepare(target, args[0], list(map(int, args[1:])))
    elif action == "prepare":
        require(target.exists() and len(args) == 1, "Invalid update")
        prepare(target, args[0], list(map(int, args[1:])))
    elif action == "backup":
        snapshot(target, args[0])
    elif action == "restore":
        restore(target, args[0])
    elif action == "activate":
        require(
            all((target / item).is_file() for item in (*FILES, "storage.yml")),
            "Incomplete deployment",
        )
        tmp = ROOT / "current.new"
        tmp.write_text(name + "\n", encoding="ascii")
        tmp.replace(ROOT / "current")
    else:
        raise ValueError("Unknown action")


if __name__ == "__main__":
    main(*sys.argv[1:])
