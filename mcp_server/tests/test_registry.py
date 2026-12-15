"""Validate registry metadata without accessing a publisher account."""
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_pypi_registry_contract():
    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    package, = manifest["packages"]
    version = manifest["version"]
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    module = (ROOT / "src/quantdinger_mcp/__init__.py").read_text(encoding="utf-8")
    assert re.search(r'^version = "' + re.escape(version) + r'"$', project, re.M)
    assert f'__version__ = "{version}"' in module
    assert package["version"] == version
    assert package["registryType"] == "pypi"
    assert package["identifier"] == "quantdinger-mcp"
    assert package["transport"]["type"] == "stdio"
    assert len(manifest["description"]) <= 100
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f'<!-- mcp-name: {manifest["name"]} -->' in readme
    variables = {item["name"]: item for item in package["environmentVariables"]}
    assert set(variables) == {"QUANTDINGER_BASE_URL", "QUANTDINGER_AGENT_TOKEN"}
    assert all(item["isRequired"] and "value" not in item and "default" not in item
               for item in variables.values())
    assert variables["QUANTDINGER_AGENT_TOKEN"]["isSecret"] is True
