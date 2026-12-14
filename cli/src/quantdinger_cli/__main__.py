"""Console and python -m entry point."""
from __future__ import annotations

import json
import sys

from .actions import execute
from .commands import build_tree
from .gateway import Failure, sanitize


def render(value, compact):
    return json.dumps(sanitize(value), ensure_ascii=False, allow_nan=False,
                      indent=None if compact else 2, separators=(",", ":") if compact else None)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    compact = "--json" in argv
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        args = build_tree().root.parse_args([item for item in argv if item != "--json"])
        result = execute(args)
        print(result if args.command == "key" and not compact else render(result, compact))
        return 0
    except Failure as exc:
        if compact:
            print(render({"error": str(exc), **exc.details}, True), file=sys.stderr)
        else:
            print("qd:", render(str(exc), True), file=sys.stderr)
            if exc.details:
                print(render(exc.details, False), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print(render({"error": "Interrupted. Check state before retrying."}, True), file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 1


if __name__ == "__main__":
    sys.exit(main())
