#!/usr/bin/env python3
"""Offline validator for the Hermes bundle: SKILL.md against the agentskills.io rules, and the
config snippet against the documented Hermes ``mcp_servers`` keys. Exit 1 with reasons on failure.

Usage: python integrations/hermes/validate.py [bundle_dir]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import yaml

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
FRONTMATTER_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
SERVER_KEYS = {"command", "args", "env", "url", "headers", "timeout", "tools"}
TOOLS_KEYS = {"include"}
RADAR_TOOLS = {
    "radar_query_signals",
    "radar_get_asset_dossier",
    "radar_manage_watchlist",
    "radar_get_market_regime",
    "radar_get_alerts",
}


def frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        raise ValueError("SKILL.md must start with a YAML frontmatter block (---)")
    end = text.find("\n---", 4)
    if end < 0:
        raise ValueError("SKILL.md frontmatter is not closed with ---")
    data = yaml.safe_load(text[4:end]) or {}
    if not isinstance(data, dict):
        raise ValueError("SKILL.md frontmatter must be a mapping")
    return data, text[end + 4 :]


def validate_skill(skill_dir: Path) -> list[str]:
    errors: list[str] = []
    path = skill_dir / "SKILL.md"
    if not path.is_file():
        return [f"{path} is missing"]
    try:
        meta, body = frontmatter(path.read_text(encoding="utf-8"))
    except (ValueError, yaml.YAMLError) as exc:
        return [str(exc)]
    unknown = set(meta) - FRONTMATTER_KEYS
    if unknown:
        errors.append(f"unknown frontmatter keys: {sorted(unknown)}")
    name = meta.get("name")
    if not isinstance(name, str) or not 1 <= len(name) <= 64 or not NAME_RE.match(name):
        errors.append(
            "name must be 1-64 characters of lowercase letters, digits and single hyphens, "
            "with no leading or trailing hyphen"
        )
    elif name != skill_dir.name:
        errors.append(f"name {name!r} must match the directory name {skill_dir.name!r}")
    desc = meta.get("description")
    if not isinstance(desc, str) or not 1 <= len(desc.strip()) <= 1024:
        errors.append("description must be 1-1024 characters")
    compat = meta.get("compatibility")
    if compat is not None and (not isinstance(compat, str) or not 1 <= len(compat) <= 500):
        errors.append("compatibility must be 1-500 characters")
    md = meta.get("metadata")
    if md is not None and (
        not isinstance(md, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in md.items())
    ):
        errors.append("metadata must map strings to strings")
    if not body.strip():
        errors.append("SKILL.md needs instructions after the frontmatter")
    return errors


def validate_snippet(path: Path) -> list[str]:
    errors: list[str] = []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [f"{path.name} does not parse: {exc}"]
    if not isinstance(data, dict) or set(data) != {"mcp_servers"}:
        return ["the snippet must contain exactly one top-level key: mcp_servers"]
    servers = data["mcp_servers"]
    if not isinstance(servers, dict) or not servers:
        return ["mcp_servers must map server names to settings"]
    for name, cfg in servers.items():
        where = f"mcp_servers.{name}"
        if not isinstance(cfg, dict):
            errors.append(f"{where} must be a mapping")
            continue
        unknown = set(cfg) - SERVER_KEYS
        if unknown:
            errors.append(f"{where}: undocumented keys {sorted(unknown)}")
        if ("command" in cfg) == ("url" in cfg):
            errors.append(f"{where}: set exactly one of command (stdio) or url (HTTP)")
        if "args" in cfg and not (isinstance(cfg["args"], list) and all(isinstance(a, str) for a in cfg["args"])):
            errors.append(f"{where}.args must be a list of strings")
        for key in ("env", "headers"):
            if key in cfg and not (isinstance(cfg[key], dict) and all(isinstance(v, str) for v in cfg[key].values())):
                errors.append(f"{where}.{key} must map names to strings")
        if "timeout" in cfg and not (isinstance(cfg["timeout"], int | float) and cfg["timeout"] > 0):
            errors.append(f"{where}.timeout must be a positive number")
        tools = cfg.get("tools")
        if tools is not None:
            if not isinstance(tools, dict) or set(tools) - TOOLS_KEYS:
                errors.append(f"{where}.tools may only contain: include")
            elif not set(tools.get("include", [])) <= RADAR_TOOLS:
                errors.append(f"{where}.tools.include names unknown tools")
    return errors


def validate_bundle(bundle: Path) -> list[str]:
    errors = []
    for skill in sorted((bundle / "skills").iterdir()):
        if skill.is_dir():
            errors += [f"{skill.name}: {e}" for e in validate_skill(skill)]
    errors += validate_snippet(bundle / "config.snippet.yaml")
    if not (bundle / "MIGRATION.md").is_file():
        errors.append("MIGRATION.md is missing")
    return errors


def main(argv: list[str]) -> int:
    bundle = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent
    errors = validate_bundle(bundle)
    for e in errors:
        print(f"error: {e}", file=sys.stderr)
    if not errors:
        print("hermes bundle: ok")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
