"""Validate registry metadata without accessing a publisher account."""
import json
from pathlib import Path
import re
from urllib.error import HTTPError

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_pypi_registry_contract():
    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    owner = manifest["repository"]["url"].split("/")[3]
    assert owner == "OpenByteInc"
    assert manifest["name"] == f"io.github.{owner}/quantdinger"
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


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    import registry_check

    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(registry_check.time, "sleep", lambda _: None)
    return registry_check, manifest


def test_release_requires_public_package_and_matching_owner(registry, monkeypatch):
    sync, manifest = registry
    url = f"https://pypi.org/pypi/quantdinger-mcp/{manifest['version']}/json"
    responses = {}
    monkeypatch.setattr(sync, "fetch", responses.get)
    assert sync.check(manifest) == "waiting-for-pypi"
    info = {"name": "quantdinger-mcp", "version": manifest["version"],
            "description": "<!-- mcp-name: io.github.other/quantdinger -->", "yanked": False}
    responses[url] = {"info": info, "urls": [{"yanked": False}]}
    with pytest.raises(ValueError):
        sync.check(manifest)
    info["description"] = f"<!-- mcp-name: {manifest['name']} -->"
    assert sync.check(manifest) == "ready"
    info["yanked"] = True
    with pytest.raises(ValueError):
        sync.check(manifest)
    with pytest.raises(RuntimeError):
        sync.check(manifest, verify=True)


def test_existing_release_and_delayed_visibility(registry, monkeypatch):
    sync, manifest = registry
    info = {"status": "active"}
    listing = {"server": manifest, "_meta": {"io.modelcontextprotocol.registry/official": info}}
    responses = iter([listing, None, listing, listing])

    def read(url):
        assert url.endswith(f"/io.github.OpenByteInc%2Fquantdinger/versions/{manifest['version']}")
        return next(responses)

    monkeypatch.setattr(sync, "fetch", read)
    assert sync.check(manifest) == "published"
    assert sync.check(manifest, verify=True) == "published"
    info["status"] = "deleted"
    with pytest.raises(ValueError):
        sync.check(manifest)


def test_registry_outage_is_not_a_missing_version(registry, monkeypatch):
    sync, manifest = registry

    def unavailable(url, timeout):
        raise HTTPError(url, 503, "Unavailable", {}, None)

    monkeypatch.setattr(sync, "urlopen", unavailable)
    with pytest.raises(HTTPError):
        sync.check(manifest)
