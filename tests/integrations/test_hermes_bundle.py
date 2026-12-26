"""P2-15: the integrations/hermes bundle validates offline."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = ROOT / "integrations" / "hermes"


@pytest.fixture(scope="module")
def validator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hermes_validate", BUNDLE / "validate.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bundle_is_valid(validator: ModuleType) -> None:
    assert validator.validate_bundle(BUNDLE) == []
    result = subprocess.run([sys.executable, str(BUNDLE / "validate.py")], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and "ok" in result.stdout


def test_skill_frontmatter_rules(validator: ModuleType, tmp_path: Path) -> None:
    meta, _ = validator.frontmatter((BUNDLE / "skills" / "quantradar-radar" / "SKILL.md").read_text())
    assert meta["name"] == "quantradar-radar" and len(meta["description"]) <= 1024 and len(meta["compatibility"]) <= 500
    cases = {
        "Bad-Name": "lowercase",
        "-lead": "leading",
        "trail-": "trailing",
        "dou--ble": "single hyphens",
        "x" * 65: "1-64",
    }
    for name in cases:
        d = tmp_path / name
        d.mkdir()
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody\n")
        assert validator.validate_skill(d), name
    d = tmp_path / "other-dir"
    d.mkdir()
    (d / "SKILL.md").write_text("---\nname: some-name\ndescription: d\n---\nbody\n")
    assert any("directory" in e for e in validator.validate_skill(d))
    (d / "SKILL.md").write_text(
        f"---\nname: other-dir\ndescription: {'d' * 1025}\ncompatibility: {'c' * 501}\n---\nb\n"
    )
    errors = validator.validate_skill(d)
    assert any("1-1024" in e for e in errors) and any("1-500" in e for e in errors)


def test_snippet_uses_only_documented_keys(validator: ModuleType, tmp_path: Path) -> None:
    data = yaml.safe_load((BUNDLE / "config.snippet.yaml").read_text())
    server = data["mcp_servers"]["quantradar"]
    assert set(server) <= {"command", "args", "env", "url", "headers", "timeout", "tools"}
    assert server["args"] == ["mcp", "serve", "--transport", "stdio", "--read-only"]
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "mcp_servers:\n  q:\n    command: x\n    url: http://y\n    cwd: /tmp\n    tools:\n      exclude: []\n"
    )
    errors = validator.validate_snippet(bad)
    assert any("undocumented" in e for e in errors) and any("exactly one" in e for e in errors)
    assert any("include" in e for e in errors)


def test_migration_guide_covers_the_queue_to_mcp_steps() -> None:
    text = (BUNDLE / "MIGRATION.md").read_text()
    for needle in (
        "alerts_queue.txt",
        "radar_get_alerts",
        "consumer_id",
        "quantradar radar migrate",
        "quantradar radar drain-queue",
        "JSONL_COMPAT",
    ):
        assert needle in text, needle


def test_bundle_validator_rejects_a_broken_copy(validator: ModuleType, tmp_path: Path) -> None:
    copy = tmp_path / "hermes"
    shutil.copytree(BUNDLE, copy)
    (copy / "MIGRATION.md").unlink()
    assert "MIGRATION.md is missing" in validator.validate_bundle(copy)
