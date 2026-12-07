"""Prevent incomplete production installs when using a frozen --no-deps lock."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_default_base_image_is_digest_pinned_trixie():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"ARG BASE_IMAGE=python:3\.12-slim-trixie@sha256:[0-9a-f]{64}", dockerfile)


def test_image_checks_complete_dependency_graph():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.index("python -m pip check") > dockerfile.index("-r requirements.lock")
    assert dockerfile.index("python -m pip check") < dockerfile.index("COPY . .")
    assert "ARG OS_PATCH_LEVEL=" in dockerfile
    assert "apt-get upgrade -y --no-install-recommends" in dockerfile


def test_legacy_sdk_transitive_dependencies_do_not_overlap_docopt_modules():
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
    assert "babel==2.19.0" in lock
    assert "humanize==4.17.0" in lock
    assert "docopt-ng==0.9.0" in lock
    assert not any(line.startswith("docopt==") for line in lock)
    assert "litellm==1.112.2" in lock
    assert "filelock==4.3.0" in lock
