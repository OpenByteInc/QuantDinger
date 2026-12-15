"""Check the public MCP listing and PyPI release without publisher credentials."""
import argparse
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen


NAME = "io.github.OpenByteInc/quantdinger"
PACKAGE = "quantdinger-mcp"
REGISTRY = "https://registry.modelcontextprotocol.io/v0.1/servers"


def fetch(url):
    try:
        with urlopen(url, timeout=15) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def check(manifest, *, verify=False):
    version = manifest["version"]
    package, = manifest["packages"]
    if (manifest["name"] != NAME or package["identifier"] != PACKAGE
            or package["registryType"] != "pypi" or package["version"] != version
            or package["transport"]["type"] != "stdio" or manifest.get("remotes")
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)):
        raise ValueError("Unexpected QuantDinger MCP release manifest")

    url = f"{REGISTRY}/{quote(NAME, safe='')}/versions/{version}"
    listing = fetch(url)
    if verify:
        for delay in (2, 4, 8, 16, 32):
            if listing is not None:
                break
            time.sleep(delay)
            listing = fetch(url)
        if listing is None:
            raise RuntimeError(f"Publication not yet visible at {url}")
    if listing is not None:
        public = listing["server"]
        info = listing["_meta"]["io.modelcontextprotocol.registry/official"]
        published, = public["packages"]
        if (info["status"] != "active" or public["name"] != NAME or public["version"] != version
                or any(published[key] != package[key] for key in
                       ("registryType", "identifier", "version", "transport", "runtimeHint"))):
            raise ValueError(f"Inactive or mismatched release at {url}")
        return "published"

    release = fetch(f"https://pypi.org/pypi/{PACKAGE}/{version}/json")
    if release is None:
        return "waiting-for-pypi"
    info = release["info"]
    if (info["name"] != PACKAGE or info["version"] != version or info["yanked"]
            or f"<!-- mcp-name: {NAME} -->" not in info["description"]
            or not any(not file["yanked"] for file in release["urls"])):
        raise ValueError("PyPI release is unavailable or lacks the matching ownership marker")
    return "ready"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="Require an active public listing")
    args = parser.parse_args()
    path = Path(__file__).with_name("server.json")
    print(check(json.loads(path.read_text(encoding="utf-8")), verify=args.verify))
