from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import yaml

from app.services import ai_skill_registry
from app.services.ai_skill_registry import (
    _validate_skill_payload,
    install_prompt_skill,
    list_skills,
    render_prompt_template,
)
from app.services.ai_tool_registry import MCP_AGENT_TOOLS, TOOLS
from app.services.billing_config import DEFAULT_BILLING_CONFIG, FEATURE_NAMES
from app.routes.settings import CONFIG_SCHEMA


BACKEND_ROOT = Path(__file__).resolve().parents[2]


def _local_markdown_targets(document: Path) -> set[Path]:
    text = document.read_text(encoding="utf-8")
    targets: set[Path] = set()
    for raw_target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", text):
        target = raw_target.split("#", 1)[0].strip()
        if target and "://" not in target:
            targets.add((document.parent / target).resolve())
    for raw_target in re.findall(r"(?m)^@([^\s]+)$", text):
        targets.add((document.parent / raw_target.strip()).resolve())
    return targets


def test_repository_agent_instruction_references_exist():
    documents = (BACKEND_ROOT / "AGENTS.md", BACKEND_ROOT / "CLAUDE.md")
    for document in documents:
        assert document.is_file(), document
        for target in _local_markdown_targets(document):
            assert target.exists(), f"{document.relative_to(BACKEND_ROOT)} references missing {target}"


def _mcp_tool_names() -> set[str]:
    server_path = BACKEND_ROOT / "mcp_server" / "src" / "quantdinger_mcp" / "server.py"
    tree = ast.parse(server_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == "MCP_TOOL_NAMES" for target in node.targets):
                return set(ast.literal_eval(node.value))
    raise AssertionError("MCP_TOOL_NAMES is missing")


def _normalize_path(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{param}", path)


def _agent_route_operations() -> set[tuple[str, str]]:
    routes_root = BACKEND_ROOT / "backend_api_python" / "app" / "routes" / "agent_v1"
    operations: set[tuple[str, str]] = set()
    for route_file in routes_root.glob("*.py"):
        if route_file.name == "me_tokens.py":
            continue
        tree = ast.parse(route_file.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "route"
                    and decorator.args
                    and isinstance(decorator.args[0], ast.Constant)
                ):
                    continue
                suffix = str(decorator.args[0].value)
                suffix = re.sub(r"<(?:[^:>]+:)?([^>]+)>", r"{\1}", suffix)
                methods = {"GET"}
                for keyword in decorator.keywords:
                    if keyword.arg == "methods":
                        methods = {str(value).upper() for value in ast.literal_eval(keyword.value)}
                operations.update((method, f"/api/agent/v1{suffix}") for method in methods)
    return operations


def test_agent_openapi_matches_registered_route_source():
    agent_paths = json.loads(
        (BACKEND_ROOT / "docs" / "agent" / "agent-openapi.json").read_text(encoding="utf-8")
    )["paths"]
    documented = {
        (method.upper(), path)
        for path, item in agent_paths.items()
        for method in item
        if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    }
    assert _agent_route_operations() == documented


def test_watchlist_contract_supports_asset_ids_and_legacy_symbol_clients():
    paths = json.loads(
        (BACKEND_ROOT / "docs" / "agent" / "agent-openapi.json").read_text(encoding="utf-8")
    )["paths"]
    for method in ("post", "delete"):
        schema = paths["/api/agent/v1/research/watchlist"][method]["requestBody"]["content"]["application/json"]["schema"]
        assert schema["properties"]["asset_id"]["type"] == "integer"
        assert {tuple(branch["required"]) for branch in schema["anyOf"]} == {
            ("asset_id",), ("market", "symbol"),
        }


def _agent_route_scopes() -> dict[tuple[str, str], str | None]:
    """Map (method, path) to the scope letter declared by @agent_required(SCOPE_X)."""
    routes_root = BACKEND_ROOT / "backend_api_python" / "app" / "routes" / "agent_v1"
    scopes: dict[tuple[str, str], str | None] = {}
    for route_file in routes_root.glob("*.py"):
        if route_file.name == "me_tokens.py":
            continue
        tree = ast.parse(route_file.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            path: str | None = None
            methods = {"GET"}
            scope: str | None = None
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                func = decorator.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "route"
                    and decorator.args
                    and isinstance(decorator.args[0], ast.Constant)
                ):
                    suffix = re.sub(r"<(?:[^:>]+:)?([^>]+)>", r"{\1}", str(decorator.args[0].value))
                    path = f"/api/agent/v1{suffix}"
                    for keyword in decorator.keywords:
                        if keyword.arg == "methods":
                            methods = {str(value).upper() for value in ast.literal_eval(keyword.value)}
                elif isinstance(func, ast.Name) and func.id == "agent_required" and decorator.args:
                    arg = decorator.args[0]
                    name = arg.id if isinstance(arg, ast.Name) else getattr(arg, "attr", "")
                    scope = name.removeprefix("SCOPE_") or None
            if path is not None:
                for method in methods:
                    scopes[(method, path)] = scope
    return scopes


def test_agent_openapi_scope_classes_match_route_decorators():
    agent_paths = json.loads(
        (BACKEND_ROOT / "docs" / "agent" / "agent-openapi.json").read_text(encoding="utf-8")
    )["paths"]
    documented = {
        (method.upper(), path): item[method].get("x-scope-class")
        for path, item in agent_paths.items()
        for method in item
        if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    }
    actual = _agent_route_scopes()
    assert set(actual) == set(documented)
    mismatches = {
        key: (actual[key], scope)
        for key, scope in documented.items()
        if actual[key] != scope
    }
    assert not mismatches, f"route scope != documented x-scope-class: {mismatches}"


def test_mcp_metadata_matches_exported_tools_and_documented_routes():
    metadata_names = {tool.id.removeprefix("mcp.") for tool in MCP_AGENT_TOOLS}
    assert metadata_names == _mcp_tool_names()

    agent_paths = json.loads(
        (BACKEND_ROOT / "docs" / "agent" / "agent-openapi.json").read_text(encoding="utf-8")
    )["paths"]
    human_paths = yaml.safe_load(
        (BACKEND_ROOT / "docs" / "api" / "openapi.yaml").read_text(encoding="utf-8")
    )["paths"]
    documented = {_normalize_path(path) for path in (*agent_paths, *human_paths)}
    for tool in (*TOOLS, *MCP_AGENT_TOOLS):
        if tool.route and tool.route.startswith("/api/"):
            assert _normalize_path(tool.route) in documented, tool.id


def test_mcp_readme_inventories_match_tools_and_gateway_scopes():
    server = BACKEND_ROOT / "mcp_server" / "src" / "quantdinger_mcp" / "server.py"
    functions = {node.name: node for node in ast.parse(server.read_text(encoding="utf-8")).body
                 if isinstance(node, ast.FunctionDef)}
    scopes = {(method, _normalize_path(path)): scope or "Public"
              for (method, path), scope in _agent_route_scopes().items()}
    methods = {"_get": "GET", "_post": "POST", "_patch": "PATCH",
               "_patch_with_headers": "PATCH", "_delete": "DELETE"}
    metadata = {tool.id.removeprefix("mcp."): tool for tool in MCP_AGENT_TOOLS}
    expected = _mcp_tool_names()
    for filename in ("README.md", "README_CN.md"):
        document = BACKEND_ROOT / "mcp_server" / filename
        entries = {}
        for line in document.read_text(encoding="utf-8").splitlines():
            cells = [cell.strip() for cell in line.split("|")]
            if len(cells) != 5 or cells[2] not in {"Public", "R", "W", "B", "N", "T", "R+T"}:
                continue
            for name in re.findall(r"`([a-z_]+)`", cells[3]):
                assert name not in entries, f"{filename}: duplicate {name}"
                entries[name] = cells[2]
        assert set(entries) == expected, filename
        for name, documented_scope in entries.items():
            operations = set()
            for node in ast.walk(functions[name]):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id in methods):
                    continue
                argument = node.args[0]
                if isinstance(argument, ast.Constant):
                    path = str(argument.value)
                else:
                    assert isinstance(argument, ast.JoinedStr), name
                    path = "".join(str(part.value) if isinstance(part, ast.Constant) else "{param}"
                                   for part in argument.values)
                operations.add((methods[node.func.id], _normalize_path(path)))
            if not operations:
                operations.add(("GET", _normalize_path(metadata[name].route)))
            actual_scopes = {scopes[(method, path)] for method, path in operations}
            assert actual_scopes == set(documented_scope.split("+")), (filename, name, actual_scopes)
        for target in _local_markdown_targets(document):
            assert target.exists(), f"{filename}: missing {target}"


def test_builtin_skill_registry_does_not_advertise_retired_experiments():
    skills = list_skills("en-US")
    by_id = {item["id"]: item for item in skills}
    assert "parameter_tuning" not in by_id
    assert "regime_detection" not in by_id
    assert by_id["news_research"]["requires"] == ["web_search"]
    assert "experiment" not in by_id["job_monitor"]["description"].lower()
    assert "symbol" not in by_id["backtest_runner"]["requires"]
    assert "timeframe" not in by_id["backtest_runner"]["requires"]


def test_retired_parameter_tuning_is_not_exposed_or_billable(app):
    assert "/api/backtest/tune" not in {rule.rule for rule in app.url_map.iter_rules()}
    assert "cost_ai_tuning" not in DEFAULT_BILLING_CONFIG
    assert "ai_tuning" not in FEATURE_NAMES

    human_paths = yaml.safe_load(
        (BACKEND_ROOT / "docs" / "api" / "openapi.yaml").read_text(encoding="utf-8")
    )["paths"]
    assert "/api/backtest/tune" not in human_paths


def test_billing_settings_only_expose_costs_with_real_charge_paths():
    billing_keys = {
        item["key"]
        for item in CONFIG_SCHEMA["billing"]["items"]
        if item["key"].startswith("BILLING_COST_")
    }
    assert billing_keys == {"BILLING_COST_BACKTEST"}
    assert set(DEFAULT_BILLING_CONFIG) == {"enabled", "cost_backtest"}
    assert "ai_indicator_to_strategy" not in FEATURE_NAMES
    assert "ai_copilot_radar" not in FEATURE_NAMES
    source = (BACKEND_ROOT / "backend_api_python/app/utils/agent_jobs.py").read_text(encoding="utf-8")
    assert re.search(r"(?:get_feature_cost|consume_in_transaction)\([\s\S]{0,160}?['\"]backtest['\"]", source)


def test_prompt_skill_manifest_rejects_executable_or_action_fields():
    base = {
        "id": "safe_prompt",
        "kind": "prompt",
        "label": {"en": "Safe"},
        "prompt_template": "Review {symbol_label}",
    }
    assert _validate_skill_payload(base)[0] is True

    workflow = {**base, "action_type": "workflow"}
    assert _validate_skill_payload(workflow) == (
        False,
        "installed skills must use action_type=prompt",
    )

    nested_command = {**base, "ui": {"command": "do-something"}}
    assert _validate_skill_payload(nested_command)[0] is False

    unknown_placeholder = {**base, "prompt_template": "Review {account_id}"}
    assert _validate_skill_payload(unknown_placeholder)[0] is False

    external_route = {**base, "route": "https://example.com"}
    assert _validate_skill_payload(external_route)[0] is False


def test_installed_prompt_skill_is_always_non_executable(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_skill_registry, "USER_SKILLS_DIR", tmp_path)
    payload = {
        "id": "safe_prompt",
        "kind": "prompt",
        "label": {"en": "Safe"},
        "prompt_template": "Review {symbol_label}",
        "priority": 50,
    }
    install_prompt_skill(payload)
    installed = next(item for item in list_skills("en-US") if item["id"] == "safe_prompt")
    assert installed["action_type"] == "prompt"
    assert render_prompt_template(ai_skill_registry.get_skill("safe_prompt"), "en-US", {"symbol": "SPY"}) == "Review SPY"


def test_agent_start_and_log_scopes():
    paths = json.loads((BACKEND_ROOT / "docs/agent/agent-openapi.json").read_text(encoding="utf-8"))["paths"]
    prefix = "/api/agent/v1/strategies/{strategy_id}/"
    start = paths[prefix + "start"]["post"]
    assert start["x-scope-class"] == "T"
    assert any(p["name"] == "Idempotency-Key" and p["required"] for p in start["parameters"])
    assert paths[prefix + "logs"]["get"]["x-scope-class"] == "R"
