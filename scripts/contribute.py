"""Print a task guide or run its focused checks from a QuantDinger checkout."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend_api_python"
GUIDES = ROOT / "docs" / "llm-guides"
SUITES = {
    "broker": ("test_openapi_brokers", "test_broker_order_validation"),
    "data": ("test_data_source_base", "test_core_services"),
    "indicator": ("test_indicator_validation_contract", "test_indicator_code_quality"),
    "strategy": ("test_strategy_v2_contract",),
    "factor": ("test_factor_registry",),
    "mcp": ("test_ai_agent_contract_alignment",),
    "llm": ("test_llm_litellm_provider", "test_llm_request_timeout"),
    "i18n": (),
    "testing": ("test_broker_order_validation", "test_market_data_failure_contract"),
}
LIBRARIES = {"indicator": "indicators", "strategy": "strategies"}


def checks(topic: str):
    if SUITES[topic]:
        tests = [f"tests/{name}.py" for name in SUITES[topic]]
        yield BACKEND, ["-m", "pytest", *tests, "-q"]
    if topic == "mcp":
        yield ROOT, ["-m", "pytest", "mcp_server/tests", "-q"]
    if topic == "i18n":
        yield ROOT, ["scripts/check_docs.py"]


def library_path(topic: str, path: Path) -> Path:
    folder = ROOT / "library" / LIBRARIES[topic]
    if (
        path.is_symlink()
        or path.resolve().parent != folder
        or path.suffix != ".py"
        or not path.is_file()
    ):
        raise ValueError(
            f"Expected a .py file directly inside {folder.relative_to(ROOT)}"
        )
    return path.resolve()


def validate_entry(topic: str, path: Path) -> bool:
    sys.path.insert(0, str(BACKEND))
    source = path.read_text(encoding="utf-8-sig")
    if topic == "indicator":
        from app.services.indicator_validation import validate_indicator_code

        result = validate_indicator_code(source)
        if not result["success"]:
            print(result["msg"], file=sys.stderr)
            return False
        print(
            f"Mock data: {result['plots_count']} plot(s), {result['signals_count']} signal series."
        )
        for hint in result.get("hints", []):
            print(hint.get("code", ""))
    else:
        from app.services.strategy_v2 import (
            StrategyV2ContractError,
            inspect_strategy_v2,
        )

        try:
            manifest = inspect_strategy_v2(source).manifest
        except StrategyV2ContractError as exc:
            print(exc, file=sys.stderr)
            return False
        print(
            f"Strategy V{manifest.api_version}: {manifest.strategy_type}, "
            f"{manifest.warmup_bars} warm-up bars, handlers {', '.join(manifest.handlers)}."
        )
    print("File validation only. Chart preview and backtest evidence are separate.")
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topic", nargs="?", choices=SUITES)
    parser.add_argument("--zh", action="store_true", help="Read the Chinese task guide")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run the listed checks in a trusted checkout",
    )
    parser.add_argument(
        "--file",
        type=Path,
        help="Also validate a strategy or indicator source with --check",
    )
    args = parser.parse_args(argv)
    if args.file and (not args.check or args.topic not in LIBRARIES):
        parser.error("--file needs indicator or strategy and --check")
    if not args.topic:
        if args.check:
            parser.error("--check requires a topic")
        parser.print_help()
        print("\nExample: python scripts/contribute.py factor")
        return 0
    suffix = "_CN" if args.zh else ""
    guide = GUIDES / f"{args.topic}{suffix}.md"
    print(guide.relative_to(ROOT).as_posix(), flush=True)
    if not args.check:
        print(guide.read_text(encoding="utf-8"))
    else:
        if (
            args.topic in {"strategy", "indicator", "testing"}
            and sys.platform != "linux"
        ):
            print(
                "Sandbox checks require Linux with seccomp and Landlock. See docs/llm-guides/README.md.",
                file=sys.stderr,
            )
        os.environ.update(SKIP_STARTUP_HOOKS="1", CACHE_ENABLED="false")
        if args.file:
            try:
                path = library_path(args.topic, args.file)
                print(f"Validating {path.relative_to(ROOT).as_posix()}", flush=True)
                if not validate_entry(args.topic, path):
                    return 1
            except (ValueError, OSError, ImportError) as exc:
                parser.error(str(exc))

    for cwd, command in checks(args.topic):
        print(f"[{cwd.relative_to(ROOT)}] python {' '.join(command)}", flush=True)
        if args.check:
            result = subprocess.run([sys.executable, *command], cwd=cwd, check=False)
            if result.returncode:
                return result.returncode
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
