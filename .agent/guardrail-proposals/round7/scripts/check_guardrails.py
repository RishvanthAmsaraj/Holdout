#!/usr/bin/env python3
"""CI check: the guardrail files match the SHA-256 hashes a human recorded in ``.claude/guardrails.sha256``.

The hooks are a tripwire, not a boundary (a static check of shell commands can always be outrun). The files they
guard are the safety setup itself: every file under ``.claude/`` (``settings.local.json`` included: it can set
``disableAllHooks``), ``tests/_netguard.py`` and ``tests/__init__.py`` (which installs it), and the ``qr_netguard``
pytest plugin. Bytecode next to them is a problem in itself: Python runs an unchecked-hash ``.pyc`` without
reading its source, so any ``.pyc`` under ``.claude/`` or the plugin, or for the guard in ``tests/__pycache__``,
fails the check (a fresh checkout has none), and so do the lock script and this check themselves (a human runs
them). ``qr-lock-guardrails lock`` (a reviewed, root-owned copy of ``scripts/lock_guardrails.sh``) records their
hashes in
``.claude/guardrails.sha256`` (inside ``.claude/``, which the agent may not write) and makes them immutable on the
developer's machine. This check makes CI fail when a change to any of them reaches the repository without the
human-recorded manifest changing with it: a missing, changed or unlisted file is reported.

A stand-in next to the guard's sources fails the check too: any ``tests/__init__.*`` or ``tests/_netguard.*``
other than the ``.py`` file (a native extension ``tests/__init__.cpython-312-x86_64-linux-gnu.so`` is imported in
place of the source, Phase 1 review R6-01). Only ``.claude/worktrees/`` is skipped (a checkout of its own, R6-06);
a ``.git`` anywhere else below the guardrails, ``scripts/`` included, fails the check (R7-06, R8-03).

Run by a human, this check is how the lock is verified: copy the manifest ``qr-lock-guardrails lock`` wrote into a
clone you own, at the reviewed commit, and run your copy of this file there with ``python3 -I``. OK means every
locked file is the reviewed commit's, byte for byte, and nothing else is locked (Phase 1 review R8-01, R8-09).

In CI this check, the workflow and the manifest are the change's own copies, so a pull request's own run proves
nothing about a change to them, and CI is a boundary only for what lands, with branch protection: required status
checks, and required code-owner review of everything but the ordinary code (``.github/CODEOWNERS``; R8-10, R9-02).
SECURITY.md, "CI", says what each check promises.

Before a human has created the manifest it only warns. Once one exists, a change that deletes it must fail:
``--require-manifest`` makes a missing manifest an error (turn it on in CI in the commit that adds the first
manifest), and ``--base-ref REF`` fails when ``REF`` (the target branch) has a manifest that this tree lacks
(Phase 1 review R7-04). Standard library only, run with ``python3 -I``; it reads files and writes nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path(".claude") / "guardrails.sha256"
GUARDED = (
    ".claude",
    "tests/_netguard.py",
    "tests/__init__.py",
    "tools/pytest-qr-netguard",
    "scripts/lock_guardrails.sh",
    "scripts/check_guardrails.py",
)
SKIP_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
GUARD_BYTECODE = ("tests/__pycache__/_netguard.", "tests/__pycache__/__init__.")


def _walk(base: Path) -> list[Path]:
    """Every path below ``base``, skipping tool caches and ``.claude/worktrees/`` only (R6-06, R7-06)."""
    out: list[Path] = []
    stack = [base]
    while stack:
        directory = stack.pop()
        for f in sorted(directory.iterdir()):
            if f.is_dir() and not f.is_symlink():
                if f.name in SKIP_PARTS - {"__pycache__"} or (f.name == "worktrees" and f.parent.name == ".claude"):
                    continue
                stack.append(f)
            out.append(f)
    return out


def planted_git(root: Path) -> list[str]:
    """A ``.git`` below the guardrail trees (but in ``.claude/worktrees/``): it would take a subtree out of the lock.
    ``scripts/`` counts too: it holds the lock script and this check (Phase 1 review R8-03)."""
    out: list[str] = []
    for entry in (".claude", "tools/pytest-qr-netguard", "tests", "scripts"):
        base = root / entry
        if base.is_dir():
            out += [f.relative_to(root).as_posix() for f in _walk(base) if f.name == ".git"]
    return sorted(out)


def guarded_files(root: Path) -> list[str]:
    """Relative paths of every guardrail file present under ``root`` (bytecode, caches and the manifest excluded)."""
    out: list[str] = []
    for entry in GUARDED:
        path = root / entry
        if path.is_file():
            out.append(entry)
        elif path.is_dir():
            for f in _walk(path):
                rel = f.relative_to(root)
                listed = (f.is_file() or f.is_symlink()) and not SKIP_PARTS & set(rel.parts) and f.suffix != ".pyc"
                if listed and rel != MANIFEST:
                    out.append(rel.as_posix())
    return sorted(out)


def planted_bytecode(root: Path) -> list[str]:
    """Bytecode where it could run in place of a guardrail's source."""
    out: list[str] = []
    for entry in (".claude", "tools/pytest-qr-netguard"):
        base = root / entry
        if base.is_dir():
            out += [f.relative_to(root).as_posix() for f in _walk(base) if f.suffix == ".pyc"]
    tests = root / "tests"
    if tests.is_dir():  # a native extension or another loader's file next to the guard's sources (R6-01)
        out += [
            f.relative_to(root).as_posix()
            for f in tests.iterdir()
            if f.name.startswith(("__init__.", "_netguard.")) and f.name not in ("__init__.py", "_netguard.py")
        ]
    cache = root / "tests" / "__pycache__"
    if cache.is_dir():
        out += [
            f.relative_to(root).as_posix()
            for f in cache.iterdir()
            if f.relative_to(root).as_posix().startswith(GUARD_BYTECODE)
        ]
    return sorted(out)


def digest(path: Path) -> str:
    if path.is_symlink():  # a link where a guardrail file belongs is a change in itself
        return "symlink:" + str(path.readlink())
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_manifest(path: Path) -> dict[str, str]:
    """``sha256sum`` format: ``<hex>  <relative path>`` (a ``*`` before the path marks binary mode)."""
    recorded: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        hexdigest, _, name = line.partition(" ")
        recorded[name.strip().lstrip("*")] = hexdigest.strip()
    return recorded


def check(root: Path) -> list[str] | None:
    """Problems found (empty when everything matches), or None when there is no manifest yet."""
    manifest = root / MANIFEST
    if not manifest.is_file():
        return None
    recorded = read_manifest(manifest)
    current = guarded_files(root)
    problems = []
    for rel in current:
        if rel not in recorded:
            problems.append(f"{rel}: a guardrail file the manifest does not list")
        elif digest(root / rel) != recorded[rel]:
            problems.append(f"{rel}: changed since a human recorded it")
    problems += [f"{rel}: listed in the manifest but missing" for rel in sorted(set(recorded) - set(current))]
    problems += [
        f"{rel}: bytecode or an extension next to a guardrail could run in place of its source"
        for rel in planted_bytecode(root)
    ]
    problems += [f"{rel}: a .git below the guardrails would take them out of the lock" for rel in planted_git(root)]
    return problems


def manifest_at(root: Path, ref: str) -> bool | None:
    """Does ``ref`` (a commit, a branch) have the manifest? None when git cannot tell."""
    try:
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{ref}:{MANIFEST.as_posix()}"],
            cwd=root,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return True
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=root,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return False if probe.returncode == 0 else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    parser.add_argument("--require-manifest", action="store_true", help="a missing manifest is an error")
    parser.add_argument(
        "--base-ref", help="fail when this ref (the target branch) has a manifest and the tree lacks it"
    )
    args = parser.parse_args(argv)
    problems = check(args.root)
    if problems is None:
        if args.require_manifest:
            print(f"::error::{MANIFEST} is missing: the guardrails were pinned, and a change may not unpin them")
            return 1
        if args.base_ref:
            had = manifest_at(args.root, args.base_ref)
            if had is None:
                print(f"::error::cannot tell whether {args.base_ref} has {MANIFEST} (fetch it, or drop --base-ref)")
                return 1
            if had:
                print(f"::error::{MANIFEST} exists on {args.base_ref} and this change deletes it")
                return 1
        print(f"::warning::{MANIFEST} does not exist yet: guardrail files are not pinned (see SECURITY.md)")
        return 0
    for problem in problems:
        print(f"::error::{problem}")
    print(f"guardrail files: {'OK' if not problems else f'{len(problems)} problem(s)'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
