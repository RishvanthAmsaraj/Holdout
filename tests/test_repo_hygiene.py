"""Repository hygiene: CLAUDE.md shape, .gitignore coverage, env template completeness, no legacy coupling,
and a clean secret scan."""

import importlib.util
import re
from fnmatch import fnmatch
from pathlib import Path
from types import ModuleType

from pydantic import BaseModel, SecretStr

from quantradar.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def test_claude_md() -> None:
    text = (ROOT / "CLAUDE.md").read_text()
    assert len(text.splitlines()) < 150
    for heading in (
        "## Commands",
        "## Layout and ownership",
        "## Conventions that matter",
        "## Ledger rules",
        "## Safety",
    ):
        assert heading in text
    for cmd in ("uv sync", "uv run pytest", "uv run mypy src", "uv run lint-imports", "validate_ledger.py"):
        assert cmd in text


def test_gitignore_covers_secrets_and_runtime_data() -> None:
    lines = set((ROOT / ".gitignore").read_text().split())
    for pattern in (".env", ".env.*", "secrets/", "data/", "*.db", "*.db-wal", "*.db-shm", "alerts_queue*", "results/"):
        assert pattern in lines, pattern


def _secret_env_names(model: type[BaseModel], prefix: str = "QR_") -> list[str]:
    names = []
    for name, field in model.model_fields.items():
        ann = field.annotation
        sub = next(
            (a for a in getattr(ann, "__args__", (ann,)) if isinstance(a, type) and issubclass(a, BaseModel)), None
        )
        if sub is not None:
            names += _secret_env_names(sub, f"{prefix}{name.upper()}__")
        elif SecretStr in getattr(ann, "__args__", (ann,)):
            names.append(f"{prefix}{name.upper()}")
    return names


def test_env_example_lists_every_secret_with_empty_values() -> None:
    lines = [ln for ln in (ROOT / "config" / "env.example").read_text().splitlines() if ln and not ln.startswith("#")]
    entries = dict(ln.split("=", 1) for ln in lines)
    assert all(value == "" for value in entries.values()), "env.example must not carry values"
    expected = set(_secret_env_names(Settings)) | {"ALLOW_LIVE_TRADING"}
    missing = expected - set(entries)
    assert not missing, f"env.example lacks {sorted(missing)}"


LEGACY_IMPORT = re.compile(r"^\s*(?:from|import)\s+(?:radar|engine|collectors)(?:[.\s]|$)", re.MULTILINE)


def test_the_legacy_snapshots_are_gone_and_nothing_points_at_them() -> None:
    """The two repositories this began as are ported (SPEC 4.12): no copy, no import of theirs, no path into one."""
    assert not (ROOT / "legacy").exists()
    code = [
        p
        for d in ("src", "tests", "scripts", "docker")
        for p in (ROOT / d).rglob("*")
        if p.suffix in (".py", ".sh", ".yml")
    ]
    into = re.compile(r"legacy/(?:Quant|Sentiment)|[\"']legacy[\"'] */ *[\"'](?:Quant|Sentiment)")
    assert not [p for p in code if p != Path(__file__) and into.search(p.read_text())]


def test_every_legacy_module_is_ported_or_dropped_on_purpose() -> None:
    """Each source file of the two repositories has a row in SPEC 4.12, and each new home named there exists."""
    listed = (ROOT / ".agent" / "phase0" / "legacy_manifest.sha256").read_text().splitlines()
    files = [ln.split("  ", 1)[1] for ln in listed if not ln.endswith("__init__.py")]
    section = (ROOT / "SPEC.md").read_text().split("### 4.12", 1)[1].split("\n---", 1)[0]
    rows = [[re.findall(r"`([^`]+)`", c) for c in ln.split("|")[1:3]] for ln in section.splitlines() if "| `" in ln]
    old = [name for names, _ in rows for name in names]
    code = [f for f in files if f.endswith((".py", ".sh", ".html", ".js", ".css", ".yaml"))]
    assert len(code) > 35
    assert not [f for f in code if not any(fnmatch(f, f"*/{name}") for name in old)]
    homes = {h for _, new in rows for h in new if "/" in h and " " not in h}
    assert len(homes) > 25
    assert not [h for h in homes if not any(any(base.glob(h)) for base in (ROOT / "src" / "quantradar", ROOT))]


def test_source_never_references_legacy() -> None:
    """src/ must not import the legacy top-level packages or read files under legacy/."""
    offenders = [
        p for p in (ROOT / "src").rglob("*.py") if "legacy/" in p.read_text() or LEGACY_IMPORT.search(p.read_text())
    ]
    assert not offenders
    assert LEGACY_IMPORT.search("import radar.engine\n") and LEGACY_IMPORT.search("from radar import db\n")
    assert not LEGACY_IMPORT.search("from quantradar.radar.runtime import radar_db\n")


def _scanner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("scan_secrets", ROOT / "scripts" / "scan_secrets.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_secret_scan_is_clean() -> None:
    scanner = _scanner()
    assert scanner.scan(list(scanner.candidate_files())) == []


def test_secret_scan_allowlist_covers_only_its_own_line(tmp_path: Path) -> None:
    scanner = _scanner()
    fake = 'API_KEY = "' + "Ab3" * 13 + 'x"'
    target = ROOT / "tests" / f"_scan_probe_{tmp_path.name}.py"
    try:
        target.write_text(fake + "  # pragma: allowlist secret\n")
        assert scanner.scan([target]) == []
        target.write_text(fake + "\n# pragma: allowlist secret\n")
        assert scanner.scan([target]) != []
    finally:
        target.unlink(missing_ok=True)


def test_secret_scan_allowlist_is_honoured_only_under_tests(tmp_path: Path) -> None:
    """R2-21: outside tests/ the marker hides nothing."""
    scanner = _scanner()
    fake = 'API_KEY = "' + "Ab3" * 13 + 'x"'
    target = ROOT / "scripts" / f"_scan_probe_{tmp_path.name}.py"
    try:
        target.write_text(fake + "  # pragma: allowlist secret\n")
        assert scanner.scan([target]) != []
    finally:
        target.unlink(missing_ok=True)


def test_secret_scan_allowlist_is_honoured_in_review_reports(tmp_path: Path) -> None:
    """R4-08/R5-06: review reports quote probes, so the marker works under .agent/reviews/ too, and only there."""
    scanner = _scanner()
    fake = 'API_KEY = "' + "Ab3" * 13 + 'x"'
    for folder, hidden in ((ROOT / ".agent" / "reviews", True), (ROOT / ".agent", False)):
        target = folder / f"_scan_probe_{tmp_path.name}.md"
        try:
            target.write_text(fake + "  # pragma: allowlist secret\n")
            assert (scanner.scan([target]) == []) is hidden, folder
        finally:
            target.unlink(missing_ok=True)


def test_scanner_reads_non_utf8_files_and_finds_prefixed_secrets(tmp_path: Path) -> None:
    """R1-11: one latin-1 byte must not hide a file; prod.env is a secret path."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("scan_secrets", ROOT / "scripts" / "scan_secrets.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "latin1.txt").write_bytes(b"caf\xe9\nALPACA_LIVE_SECRET_KEY=" + b"Ab3" * 13 + b"x\n")
    (root / "prod.env").write_text("X=1\n")
    (root / "ok.py").write_text("x = 1\n")
    mod.ROOT = root
    hits = {str(rel): name for rel, name in mod.scan(sorted(root.iterdir()))}
    assert hits == {"latin1.txt": "assigned_secret", "prod.env": "secret file present"}


def test_every_test_directory_is_a_package() -> None:
    """Every directory below tests/ with a test module or a conftest is a package, so pytest imports each test
    module as ``tests.<...>`` and the ``tests`` package (which installs the offline guard from source) is imported
    first, whatever ``confcutdir``, config file or plugin options a run was given (Phase 1 review R6-02)."""
    from _pytest.pathlib import resolve_pkg_root_and_module_name

    tests = ROOT / "tests"
    # pytest's default python_files collects *_test.py too (R7-11)
    modules = sorted({*tests.rglob("test_*.py"), *tests.rglob("*_test.py"), *tests.rglob("conftest.py")})
    assert modules
    for path in modules:
        assert (path.parent / "__init__.py").is_file(), f"{path.parent} is not a package"
        root, name = resolve_pkg_root_and_module_name(path)
        assert root == ROOT and name.startswith("tests."), (path, name)
