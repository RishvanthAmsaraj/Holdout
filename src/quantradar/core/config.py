"""Typed, layered configuration.

Precedence (later wins): defaults -> YAML file -> ``QR_*`` environment variables -> explicit overrides.
Nested environment keys use ``__``: ``QR_EXECUTION__MODE=PAPER``. Empty variables count as unset (so a
verbatim ``env.example`` loads). Secrets are ``SecretStr``; they never render in ``repr``/logs and input
values are hidden from validation errors (a mistyped secret variable must not echo its value).

LIVE mode is refused unless the process environment has ``ALLOW_LIVE_TRADING`` set to exactly ``true``.
That opt-in is read from ``os.environ`` only: it is not a setting, so neither a YAML file nor code
passing overrides can supply it. Halting is the exception (``settings_for_halting``): stopping must not need the
permission to trade, and orders are still refused without the opt-in (the gate asks for it at every order).
"""

from __future__ import annotations

import contextvars
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict, YamlConfigSettingsSource

from quantradar.core.types import ExecutionMode

_YAML_PATH: contextvars.ContextVar[Path | None] = contextvars.ContextVar("quantradar_yaml_path", default=None)
_HALTING: contextvars.ContextVar[bool] = contextvars.ContextVar("quantradar_halting", default=False)
DATA_DIR_VARS = ("QR_DATA_DIR", "QUANTRADAR_DATA_DIR")
Dollar = Literal["USD", "USDT", "USDC"]
DOLLARS: tuple[str, ...] = get_args(Dollar)


class _Section(BaseModel):
    # frozen: settings are validated once; nothing can flip a field (e.g. the execution mode) afterwards
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


LLM_DEFAULT_BASE_URLS = {
    "openai_compat": "http://127.0.0.1:11434/v1",  # a local Ollama: nothing paid is required
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}


class LLMSettings(_Section):
    provider: Literal["openai_compat", "anthropic", "gemini"] = "openai_compat"
    base_url: str | None = None  # None: the provider's default endpoint (see LLM_DEFAULT_BASE_URLS)
    model: str = "llama3.1"
    api_key: SecretStr | None = None
    timeout_s: float = 90.0
    max_tokens: int = 800
    max_retries: int = 2
    # openai_compat only: json_schema (strict schema), json_object (JSON mode) or none (prompted JSON)
    response_format: Literal["json_schema", "json_object", "none"] = "json_object"

    def endpoint(self) -> str:
        return (self.base_url or LLM_DEFAULT_BASE_URLS[self.provider]).rstrip("/")


class SinkSettings(_Section):
    webhook_url: SecretStr | None = None  # may embed a token in its path: masked in repr and logs
    webhook_secret: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None
    discord_webhook_url: SecretStr | None = None
    slack_webhook_url: SecretStr | None = None
    jsonl_compat: bool = False  # legacy alerts_queue.txt contract (off for new installs)


class McpSettings(_Section):
    allow_writes: bool = False
    allow_proposals: bool = False  # agents may propose orders; each needs a human (over HTTP, scope orders:propose)
    http_token: SecretStr | None = None
    jwks_url: str | None = None
    issuer_url: str | None = None
    resource_url: str = "http://127.0.0.1:8000/mcp"


class RadarSettings(_Section):
    crypto: list[str] = Field(default_factory=lambda: ["BTC", "ETH", "SOL", "XRP", "DOGE"])
    equities: list[str] = Field(
        default_factory=lambda: ["NVDA", "AVGO", "TSM", "AMD", "VRT", "SMCI", "PLTR", "LMT", "RTX", "SPY", "QQQ"]
    )
    subreddits: list[str] = Field(default_factory=lambda: ["wallstreetbets", "stocks", "CryptoCurrency", "Solana"])
    news_keywords: list[str] = Field(
        default_factory=lambda: [
            "stock market",
            "crypto",
            "semiconductors",
            "data center",
            "defense stocks",
            "meme coins",
        ]
    )
    rss_feeds: list[SecretStr] = Field(default_factory=list)  # feed URLs can carry tokens (R3-03)
    edgar_13f_filers: list[str] = Field(default_factory=list)  # 13F managers (CIK or name) for edgar_13f
    lexicon_path: str | None = None  # optional word,weight CSV added to the rule synthesizer's lexicon
    sweep_interval_s: int = 900
    trigger_interval_s: int = 300
    digest_hour: int = Field(9, ge=0, le=23)
    digest_timezone: str = "America/New_York"
    alert_conviction: float = Field(0.6, ge=0.0, le=1.0)
    alert_dedupe_s: int = 6 * 3600
    synthesizer: Literal["rules", "llm"] = "rules"
    enabled_collectors: list[str] | None = None  # None: collectors enabled by default (keyed ones skip w/o creds)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    sinks: SinkSettings = Field(default_factory=SinkSettings)
    mcp: McpSettings = Field(default_factory=McpSettings)


class DataSettings(_Section):
    sec_identity: str | None = None  # "Name email@example.com" - SEC fair-access policy requires it
    price_source: str = ""  # whose daily prices are read where several vendors' are stored: yahoo, stooq
    alpaca_api_key: SecretStr | None = None
    alpaca_secret_key: SecretStr | None = None
    stocktwits_token: SecretStr | None = None  # the optional stocktwits collector


class RiskLimitsSettings(_Section):
    max_order_notional_pct: float = 0.05
    max_position_weight: float = 0.20
    max_gross_exposure: float = 1.00
    max_net_exposure: float = 1.00
    max_sector_weight: float = 0.40
    max_crypto_weight: float = 0.25
    max_open_positions: int = 20
    daily_loss_limit_pct: float = 0.02
    rolling_drawdown_pct: float = 0.10
    strategy_orders_per_min: int = 30
    agent_orders_per_min: int = 5
    agent_orders_per_day: int = 20
    reject_lockout_after: int = 3
    reject_lockout_s: int = 900
    duplicate_window_s: int = 60
    collar_bps: float = 50.0
    collar_atr_mult: float = 1.0
    quote_max_age_s: int = 60
    mark_max_age_s: int = 900
    market_order_max_notional_pct: float = 0.02
    max_adv_participation: float = 0.01
    allow_shorting: bool = False
    symbol_allowlist: list[str] | None = None
    symbol_denylist: list[str] = Field(default_factory=list)
    sectors: dict[str, str] = Field(default_factory=dict)


class ExecutionSettings(_Section):
    mode: ExecutionMode = ExecutionMode.SHADOW
    confirm_required: bool = False  # every order waits for a human (HITL)
    approval_ttl_s: int = Field(300, ge=10, le=86_400)  # how long a ContextBundle can be approved
    kill_switch_flatten: bool = False
    live_account_id: str | None = None  # LIVE: the account the operator must type to confirm
    equity_broker: Literal["alpaca", "ibkr"] = "alpaca"
    ccxt_exchange: str = "kraken"  # a ccxt exchange id, for crypto (``brokers.ccxt.VENUES`` lists them)
    # What coins are traded against. The radar prices them in dollars, and limits count in dollars: an order for a
    # market in another currency could be neither sized nor checked (R4r2-05).
    ccxt_quote: Dollar = "USD"
    # What to call the account there. Losses are counted per account, and an exchange account is known by its API key:
    # when you replace the key, put the old name here (the step that first sees the new key prints both), and take it
    # out again for another account (R4r3-03).
    ccxt_account: str = ""
    risk: RiskLimitsSettings = Field(default_factory=RiskLimitsSettings)


class CertificationSettings(_Section):
    dsr_fail_below: float = 0.90
    dsr_pass_at: float = 0.95
    pbo_fail_above: float = 0.30
    pbo_pass_at: float = 0.20
    regime_sharpe_warn_below: float = -0.5
    min_trades_warn: int = 30
    mintrl_confidence: float = 0.95


LIVE_OPT_IN_VAR = "ALLOW_LIVE_TRADING"


def live_trading_opted_in() -> bool:
    """True only when the process environment says exactly ``ALLOW_LIVE_TRADING=true``."""
    return os.environ.get(LIVE_OPT_IN_VAR) == "true"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="QR_",
        env_nested_delimiter="__",
        extra="forbid",
        env_ignore_empty=True,
        hide_input_in_errors=True,
        frozen=True,
        populate_by_name=True,  # `data_dir` works in YAML and overrides; only prefixed env names are read
    )

    # QR_DATA_DIR, or QUANTRADAR_DATA_DIR (the Docker volume convention); relative paths resolve from the cwd.
    # An unprefixed DATA_DIR from some other tool is deliberately ignored.
    data_dir: Path = Field(default=Path("data"), validation_alias=AliasChoices(*DATA_DIR_VARS))
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    radar: RadarSettings = Field(default_factory=RadarSettings)
    data: DataSettings = Field(default_factory=DataSettings)
    certification: CertificationSettings = Field(default_factory=CertificationSettings)

    @property
    def allow_live_trading(self) -> bool:
        return live_trading_opted_in()

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Settings:
        """A copy is re-validated, so ``update={"execution": ...}`` cannot switch to LIVE without the opt-in.
        (The execution gate also re-checks the opt-in at order time.)"""
        copied = super().model_copy(update=update, deep=deep)
        return type(self).model_validate(copied.model_dump())

    @model_validator(mode="after")
    def _live_requires_opt_in(self) -> Settings:
        if self.execution.mode is ExecutionMode.LIVE and not live_trading_opted_in() and not _HALTING.get():
            raise ValueError("execution.mode LIVE requires ALLOW_LIVE_TRADING=true in the process environment")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
        path = _YAML_PATH.get()
        if path is not None:
            sources.append(SecretRefusingYamlSource(settings_cls, yaml_file=path))
        return tuple(sources)


def secret_paths(model: type[BaseModel], prefix: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """Dotted paths of every ``SecretStr`` field in a settings model (nested sections included)."""
    out: list[tuple[str, ...]] = []
    for name, info in model.model_fields.items():
        ann = info.annotation
        args = getattr(ann, "__args__", ()) or (ann,)
        if any(a is SecretStr for a in args):
            out.append((*prefix, name))
        for a in args:
            if isinstance(a, type) and issubclass(a, BaseModel):
                out.extend(secret_paths(a, (*prefix, name)))
    return out


class SecretRefusingYamlSource(YamlConfigSettingsSource):
    """The YAML file is for settings, never secrets: a ``SecretStr`` field found in it is an error that says
    which environment variable to use instead."""

    def __call__(self) -> dict[str, Any]:
        data = super().__call__()
        found = []
        for path in secret_paths(self.settings_cls):
            node: Any = data
            for part in path:
                node = node.get(part) if isinstance(node, dict) else None
            if node not in (None, ""):
                found.append(path)
        if found:
            names = ", ".join("QR_" + "__".join(p).upper() for p in found)
            raise ValueError(
                f"secrets are read from the environment only, not from the config file; move these to the "
                f"environment: {names}"
            )
        return data


def load_settings(config_path: Path | str | None = None, **overrides: Any) -> Settings:
    """Build Settings from defaults, an optional YAML file, ``QR_*`` env vars and explicit overrides."""
    path = Path(config_path) if config_path is not None else None
    if path is not None and not path.is_file():
        raise FileNotFoundError(f"config file not found: {path}")
    token = _YAML_PATH.set(path)
    try:
        return Settings(**overrides)
    finally:
        _YAML_PATH.reset(token)


# ---------------------------------------------------------------------- halting, whatever the configuration says
def halting_data_dir(config_path: Path | str | None = None) -> Path:
    """The data directory ``load_settings`` would find, without reading, or minding, anything else: a halt is written
    there before the configuration is even looked at (R4r1-09)."""
    for name in DATA_DIR_VARS:
        if given := os.environ.get(name):
            return Path(given)
    try:
        import yaml

        given = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")).get("data_dir") if config_path else None
    except Exception:  # not there, not YAML, not a mapping: the default is where a process without it runs
        given = None
    return Path(str(given)) if given else Path("data")


def settings_for_halting(config_path: Path | str | None = None) -> Settings:
    """The settings, also where they say LIVE and this process has no opt-in for it."""
    token = _HALTING.set(True)
    try:
        return load_settings(config_path)
    finally:
        _HALTING.reset(token)


def plain_settings(data_dir: Path) -> Settings:
    """The defaults, whatever the environment says: for a halt whose configuration cannot be read at all."""
    return Settings.model_construct(
        data_dir=data_dir,
        execution=ExecutionSettings(),
        radar=RadarSettings(),
        data=DataSettings(),
        certification=CertificationSettings(),
    )
