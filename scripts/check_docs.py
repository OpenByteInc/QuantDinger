#!/usr/bin/env python3
"""Validate repository documentation structure and local references."""

from __future__ import annotations

import re
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
ALLOWED_DOCS_ROOT_FILES = {"README.md", "README_CN.md"}
IGNORED_DOCS_ROOT_FILES = {".DS_Store"}
IGNORED_DIRECTORIES = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".test_deps",
    ".venv",
    "__pycache__",
    "data",
    "logs",
    "node_modules",
}

MARKDOWN_LINK_RE = re.compile(r"(!?)\[[^\]]*\]\(([^)]+)\)")
HTML_LINK_RE = re.compile(
    r"<(a|img|script|link|source)\b[^>]*?\b(?:href|src|srcset)\s*=\s*([\"'])(.*?)\2",
    re.IGNORECASE | re.DOTALL,
)
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")
README_LOCALES = ("CN", "TW", "JA", "KO", "DE", "FR", "RU", "AR", "TH", "VI")


def iter_document_files() -> list[Path]:
    files: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".md", ".html"}:
            continue
        if any(part in IGNORED_DIRECTORIES for part in path.relative_to(ROOT).parts):
            continue
        files.append(path)
    return sorted(files)


def strip_fenced_blocks(text: str) -> str:
    output: list[str] = []
    active_marker: str | None = None
    active_length = 0

    for line in text.splitlines():
        match = FENCE_RE.match(line)
        if match:
            fence = match.group(1)
            marker = fence[0]
            if active_marker is None:
                active_marker = marker
                active_length = len(fence)
            elif marker == active_marker and len(fence) >= active_length:
                active_marker = None
                active_length = 0
            continue
        if active_marker is None:
            output.append(line)

    return "\n".join(output)


def has_balanced_fences(text: str) -> bool:
    active_marker: str | None = None
    active_length = 0

    for line in text.splitlines():
        match = FENCE_RE.match(line)
        if not match:
            continue
        fence = match.group(1)
        marker = fence[0]
        if active_marker is None:
            active_marker = marker
            active_length = len(fence)
        elif marker == active_marker and len(fence) >= active_length:
            active_marker = None
            active_length = 0

    return active_marker is None


def clean_markdown_target(raw_target: str) -> str:
    target = raw_target.strip()
    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")]
    return target.split(maxsplit=1)[0]


def resolve_local_target(source: Path, raw_target: str) -> Path | None:
    target = clean_markdown_target(raw_target)
    if not target or target.startswith(("#", "/", "\\")):
        return None
    if WINDOWS_ABSOLUTE_RE.match(target):
        return None

    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc:
        return None

    path_text = unquote(parsed.path)
    if not path_text:
        return None
    return (source.parent / path_text).resolve()


def canonical_readme_target(target: str) -> str:
    path, separator, fragment = target.partition("#")
    if path.startswith("docs/") and path.endswith("_CN.md"):
        stem = path[:-6]
        for suffix in (".md", "_EN.md"):
            candidate = stem + suffix
            if (ROOT / candidate).is_file():
                return candidate + separator + fragment
    return target


def readme_structure(text: str) -> dict[str, object]:
    prose = strip_fenced_blocks(text)
    targets = [match.group(2) for match in MARKDOWN_LINK_RE.finditer(prose)]
    targets.extend(match.group(3) for match in HTML_LINK_RE.finditer(prose))
    targets.extend(re.findall(r"<(https?://[^<>\s]+)>", prose))
    return {
        "code blocks": re.findall(r"^```[^\n]*\n[\s\S]*?^```", text, re.MULTILINE),
        "heading levels": re.findall(r"^(#{1,6})\s+", prose, re.MULTILINE),
        "section anchors": re.findall(r'<a id="([^"]+)"></a>', prose),
        "link and image targets": Counter(
            canonical_readme_target(item) for item in targets
        ),
    }


def validate_readme_translations() -> list[str]:
    source = (ROOT / "README.md").read_text(encoding="utf-8")
    marker = (
        f"<!-- README source: sha256:{sha256(source.encode('utf-8')).hexdigest()} -->"
    )
    expected = readme_structure(source)
    errors: list[str] = []
    for locale in README_LOCALES:
        path = ROOT / f"README_{locale}.md"
        if not path.is_file():
            errors.append(f"{path.name}: missing README translation")
            continue
        translated = path.read_text(encoding="utf-8")
        if not translated.startswith(marker + "\n"):
            errors.append(
                f"{path.name}: translation has not been reviewed against the current README.md"
            )
        actual = readme_structure(translated)
        for name, value in expected.items():
            if actual[name] != value:
                errors.append(f"{path.name}: {name} differ from README.md")
    return errors


def validate() -> list[str]:
    errors: list[str] = []
    referenced_assets: set[Path] = set()

    unexpected_root_files = sorted(
        path.name
        for path in DOCS.iterdir()
        if path.is_file()
        and path.name not in ALLOWED_DOCS_ROOT_FILES
        and path.name not in IGNORED_DOCS_ROOT_FILES
    )
    if unexpected_root_files:
        errors.append(
            "docs/ root contains uncategorized files: "
            + ", ".join(unexpected_root_files)
        )

    for source in iter_document_files():
        relative_source = source.relative_to(ROOT)
        try:
            text = source.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            errors.append(f"{relative_source}: invalid UTF-8 ({exc})")
            continue

        if source.suffix.lower() == ".md" and not has_balanced_fences(text):
            errors.append(f"{relative_source}: unbalanced fenced code block")

        searchable_text = (
            strip_fenced_blocks(text) if source.suffix.lower() == ".md" else text
        )
        references: list[tuple[str, bool]] = []
        references.extend(
            (match.group(2), bool(match.group(1)))
            for match in MARKDOWN_LINK_RE.finditer(searchable_text)
        )
        references.extend(
            (match.group(3), match.group(1).lower() == "img")
            for match in HTML_LINK_RE.finditer(searchable_text)
        )

        for raw_target, is_asset in references:
            resolved = resolve_local_target(source, raw_target)
            if resolved is None:
                continue
            if not resolved.exists():
                errors.append(f"{relative_source}: missing local target {raw_target}")
                continue
            if is_asset or (DOCS / "screenshots").resolve() in resolved.parents:
                referenced_assets.add(resolved)

    screenshots = DOCS / "screenshots"
    if screenshots.exists():
        for asset in sorted(
            path.resolve() for path in screenshots.rglob("*") if path.is_file()
        ):
            if asset not in referenced_assets:
                errors.append(
                    f"{asset.relative_to(ROOT)}: screenshot asset is not referenced"
                )

    errors.extend(validate_readme_translations())
    return errors


def main() -> int:
    errors = validate()
    if errors:
        print("Documentation validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1

    print("Documentation structure, links, code fences, and assets are valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
