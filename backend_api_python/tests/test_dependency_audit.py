from datetime import date
from subprocess import CompletedProcess

import pytest

from scripts import audit_locked_dependencies as audit


@pytest.fixture
def dependencies():
    finding = {"id": "CVE-2026-137940", "fix_versions": []}
    return [
        {"name": "pillow", "version": "13.0.0", "vulns": [finding]},
        {"name": "qrcode", "version": "8.2", "vulns": []},
        {"name": "reportlab", "version": "5.0.1", "vulns": []},
    ]


def test_review_is_time_limited_and_excludes_imagemath(dependencies, tmp_path):
    today = date(2026, 12, 25)
    assert audit.reviewed_pillow_only(dependencies, today, tmp_path)
    assert not audit.reviewed_pillow_only(dependencies, date(2027, 1, 15), tmp_path)
    (tmp_path / "service.py").write_text("from PIL import ImageMath", encoding="utf-8")
    assert not audit.reviewed_pillow_only(dependencies, today, tmp_path)


@pytest.mark.parametrize("index", [0, 1, 2])
def test_changed_version_or_additional_finding_blocks_review(dependencies, tmp_path, index):
    today = date(2026, 12, 25)
    dep = dependencies[index]
    dep["vulns"].append({"id": "other", "fix_versions": []})
    assert not audit.reviewed_pillow_only(dependencies, today, tmp_path)
    dep["vulns"].pop()
    dep["version"] = "other"
    assert not audit.reviewed_pillow_only(dependencies, today, tmp_path)


def test_available_fix_blocks_review(dependencies, tmp_path):
    dependencies[0]["vulns"][0]["fix_versions"] = ["13.1.0"]
    assert not audit.reviewed_pillow_only(dependencies, date(2026, 12, 25), tmp_path)


@pytest.mark.parametrize("status", [0, 1, 2])
def test_no_report_preserves_auditor_status(monkeypatch, status):
    monkeypatch.setattr(audit.subprocess, "run", lambda *a, **kw: CompletedProcess([], status, stdout=""))
    assert audit.main() == status
