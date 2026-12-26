from pathlib import Path

import pytest
from pydantic import ValidationError

from quantradar.core.config import Settings, load_settings
from quantradar.core.types import ExecutionMode

ROOT = Path(__file__).resolve().parents[2]


def test_defaults_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    s = load_settings()
    assert s.execution.mode is ExecutionMode.SHADOW
    assert s.allow_live_trading is False
    assert s.radar.synthesizer == "rules"
    assert s.radar.mcp.allow_writes is False


def test_layering_yaml_then_env_then_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text("execution:\n  mode: PAPER\nradar:\n  alert_conviction: 0.7\n  digest_hour: 8\n")
    s = load_settings(cfg)
    assert s.execution.mode is ExecutionMode.PAPER and s.radar.alert_conviction == 0.7
    monkeypatch.setenv("QR_RADAR__ALERT_CONVICTION", "0.8")
    s = load_settings(cfg)
    assert s.radar.alert_conviction == 0.8 and s.radar.digest_hour == 8  # env beats YAML; YAML beats defaults
    s = load_settings(cfg, radar={"alert_conviction": 0.9})
    assert s.radar.alert_conviction == 0.9  # explicit override beats env


def test_live_requires_allow_live_trading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    cfg = tmp_path / "live.yaml"
    cfg.write_text("execution:\n  mode: LIVE\n")
    with pytest.raises(ValidationError, match="ALLOW_LIVE_TRADING"):
        load_settings(cfg)
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "true")
    assert load_settings(cfg).execution.mode is ExecutionMode.LIVE


@pytest.mark.parametrize(
    "content",
    ["allow_live_trading: true\nexecution:\n  mode: LIVE\n", "ALLOW_LIVE_TRADING: true\nexecution:\n  mode: LIVE\n"],
)
def test_live_opt_in_cannot_come_from_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    """R1-08: the opt-in is an environment fact, not a setting."""
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    cfg = tmp_path / "live.yaml"
    cfg.write_text(content)
    with pytest.raises(ValidationError):
        load_settings(cfg)


def test_live_opt_in_cannot_come_from_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    with pytest.raises(ValidationError):
        load_settings(allow_live_trading=True, execution={"mode": "LIVE"})
    with pytest.raises(ValidationError):
        Settings(allow_live_trading=True, execution={"mode": "LIVE"})  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="ALLOW_LIVE_TRADING"):
        Settings(execution={"mode": "LIVE"})  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["1", "yes", "on", "t", "True", "TRUE", " true", ""])
def test_live_opt_in_must_be_exactly_true(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("ALLOW_LIVE_TRADING", value)
    with pytest.raises(ValidationError):
        Settings(execution={"mode": "LIVE"})  # type: ignore[arg-type]
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "true")
    assert Settings(execution={"mode": "LIVE"}).execution.mode is ExecutionMode.LIVE  # type: ignore[arg-type]


def test_mistyped_secret_is_not_echoed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """R1-09: pydantic must not print the value of an unknown (mistyped) secret key."""
    secret = "sk-live-" + "Z" * 40
    monkeypatch.setenv("QR_RADAR__LLM__APIKEY", secret)
    with pytest.raises(ValidationError) as err:
        load_settings()
    assert secret not in str(err.value)
    monkeypatch.delenv("QR_RADAR__LLM__APIKEY")
    cfg = tmp_path / "typo.yaml"
    cfg.write_text(f"radar:\n  llm:\n    apikey: {secret}\n")
    with pytest.raises(ValidationError) as err:
        load_settings(cfg)
    assert secret not in str(err.value)


def test_env_example_loads_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    """R1-25: exporting config/env.example as-is (empty values) must not break or 'configure' anything."""
    for line in (ROOT / "config" / "env.example").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            monkeypatch.setenv(line.split("=", 1)[0], "")
    s = load_settings()
    assert s.radar.llm.api_key is None and s.radar.sinks.webhook_secret is None
    assert s.radar.llm.provider == "openai_compat"


def test_data_dir_env_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("QR_DATA_DIR", raising=False)
    monkeypatch.setenv("QUANTRADAR_DATA_DIR", str(tmp_path / "vol"))
    assert load_settings().data_dir == tmp_path / "vol"
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path / "qr"))
    assert load_settings().data_dir == tmp_path / "qr"


def test_unknown_keys_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "bad.yaml"
    cfg.write_text("execution:\n  moed: PAPER\n")
    with pytest.raises(ValidationError):
        load_settings(cfg)
    with pytest.raises(ValidationError):
        Settings(nonsense=1)  # type: ignore[call-arg]


def test_secrets_never_render(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-" + "q" * 40
    monkeypatch.setenv("QR_RADAR__LLM__API_KEY", secret)
    s = load_settings()
    assert s.radar.llm.api_key is not None and s.radar.llm.api_key.get_secret_value() == secret
    for rendering in (repr(s), str(s), s.model_dump_json()):
        assert secret not in rendering


def test_missing_config_file_is_an_error() -> None:
    with pytest.raises(FileNotFoundError):
        load_settings("/nonexistent/quantradar.yaml")


def test_example_config_validates() -> None:
    load_settings(ROOT / "config" / "quantradar.example.yaml")


def test_settings_are_frozen_and_copies_are_revalidated(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-19: nothing can switch a loaded Settings to LIVE without the opt-in."""
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    s = load_settings()
    with pytest.raises(ValidationError):
        s.execution.mode = ExecutionMode.LIVE  # type: ignore[misc]
    live = s.execution.model_copy(update={"mode": ExecutionMode.LIVE})
    with pytest.raises(ValidationError, match="ALLOW_LIVE_TRADING"):
        s.model_copy(update={"execution": live})
    assert s.model_copy(update={"data_dir": "/elsewhere"}).data_dir == Path("/elsewhere")


def test_unprefixed_data_dir_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-19: some other tool's DATA_DIR must not move Holdout's data."""
    monkeypatch.delenv("QR_DATA_DIR", raising=False)
    monkeypatch.delenv("QUANTRADAR_DATA_DIR", raising=False)
    monkeypatch.setenv("DATA_DIR", "/somewhere/else")
    assert load_settings().data_dir == Path("data")
    assert load_settings(data_dir="/explicit").data_dir == Path("/explicit")
