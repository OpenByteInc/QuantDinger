from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from scripts import audit_locked_dependencies as audit


@pytest.mark.parametrize("status", [0, 1, 2])
def test_audit_propagates_status_without_exemptions(monkeypatch, status):
    run = Mock(return_value=CompletedProcess([], status))
    monkeypatch.setattr(audit.subprocess, "run", run)

    assert audit.main() == status
    run.assert_called_once()
    args = run.call_args.args[0]
    assert args[:5] == [audit.sys.executable, "-m", "pip_audit", "-r", "requirements.lock"]
    assert "--strict" in args
    assert "--ignore-vuln" not in args
    assert run.call_args.kwargs["cwd"] == audit.ROOT
