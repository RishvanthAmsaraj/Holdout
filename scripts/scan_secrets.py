#!/usr/bin/env python3
"""Scan repository files for credential-like strings. Exit 1 if anything is found.

Usage: python scripts/scan_secrets.py --all        # every file not ignored below
       python scripts/scan_secrets.py FILE [FILE...]

A deliberate fake credential in a test fixture is exempted by ending its line with the comment
``pragma: allowlist secret`` (the detect-secrets convention). The exemption covers that one line, only in
files under ``tests/`` and ``.agent/reviews/`` (review reports quote probe strings), and is visible in
review. The write hook (.claude/hooks/guard_write.py) does not honour it.
"""

import importlib.util
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_patterns(path=ROOT / ".claude" / "hooks" / "_patterns.py"):
    """The shared patterns module (the installed hooks' copy by default; tests pass a staged proposal's)."""
    spec = importlib.util.spec_from_file_location("_patterns", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_patterns = load_patterns()

SKIP_DIRS = {
    ".git",
    ".venv",
    "data",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".hypothesis",
    "node_modules",
    "dist",
    "build",
    "htmlcov",
}
ALLOW_MARKER = "pragma: allowlist secret"


def _allowlist_applies(path: Path) -> bool:
    """The marker is honoured only in test fixtures and review reports (which quote probe strings): nothing
    else may hide from the scan, and even there only the marked line is skipped."""
    try:
        rel = path.resolve().relative_to(ROOT)
    except ValueError:
        return False
    return rel.parts[:1] == ("tests",) or rel.parts[:2] == (".agent", "reviews")


SKIP_SUFFIXES = {".parquet", ".db", ".zip", ".png", ".jpg", ".ico", ".lock", ".pyc", ".woff2"}


def candidate_files():
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if path.is_dir() or any(part in SKIP_DIRS for part in rel.parts) or path.suffix in SKIP_SUFFIXES:
            continue
        yield path


def scan(paths, patterns=None):
    patterns = patterns or _patterns
    takes_path = "path" in inspect.signature(patterns.find_credentials).parameters  # config files: literal values
    hits = []
    for path in paths:
        rel = Path(path).resolve().relative_to(ROOT)
        if patterns.SECRET_PATH.search(rel.as_posix()):
            hits.append((rel, "secret file present"))
            continue
        try:
            # never skip a file for its encoding: one stray latin-1 byte must not hide the rest of it
            text = Path(path).read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            hits.append((rel, f"unreadable ({exc.__class__.__name__})"))
            continue
        if _allowlist_applies(path):
            text = "\n".join("" if ALLOW_MARKER in line else line for line in text.splitlines())
        found = patterns.find_credentials(text, path=rel.as_posix()) if takes_path else patterns.find_credentials(text)
        hits.extend((rel, name) for name in found)
    return hits


def main(argv):
    paths = list(candidate_files()) if (not argv or argv == ["--all"]) else [Path(a) for a in argv]
    hits = scan(paths)
    for rel, name in hits:
        print(f"{rel}: {name}")
    print(f"scanned {len(paths)} files: {'clean' if not hits else f'{len(hits)} finding(s)'}")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
