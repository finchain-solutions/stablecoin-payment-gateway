"""Load the JSON config. Secrets (API key, webhook secret, RPC URLs with keys)
are read from environment variables named in the file, never stored in it."""
import json
import os
from dataclasses import dataclass, field

from .gateway import ChainSettings, GatewayConfig
from .tokens import Token, register_token


class ConfigError(Exception):
    pass


@dataclass
class ChainRuntime:
    rpc_url: str
    start_block: int | None = None
    reorg_depth: int | None = None
    max_block_range: int = 500


@dataclass
class AppConfig:
    database: str
    api_host: str
    api_port: int
    api_key: str
    gateway: GatewayConfig
    chains: dict = field(default_factory=dict)  # chain_id -> ChainRuntime
    webhook_url: str | None = None
    webhook_secret: str | None = None
    poll_interval: float = 10.0


def _value(section: dict, key: str, required: bool = True):
    """Read `key`, or the environment variable named by `key_env`."""
    env_name = section.get(f"{key}_env")
    if env_name:
        value = os.environ.get(env_name)
        if not value and required:
            raise ConfigError(f"Environment variable {env_name} is not set (needed for {key})")
        return value
    value = section.get(key)
    if value is None and required:
        raise ConfigError(f"Missing {key} (or {key}_env)")
    return value


def load_config(path: str) -> AppConfig:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    try:
        for token in raw.get("custom_tokens", []):
            register_token(Token(token["symbol"], token["chain_id"], token["address"], token["decimals"]))

        settings, runtimes = [], {}
        for chain in raw["chains"]:
            settings.append(ChainSettings(
                chain_id=chain["chain_id"], confirmations=chain.get("confirmations"),
                mode=chain.get("mode", "address_pool"), tokens=tuple(chain.get("tokens", ["USDC"])),
                address_pool=tuple(chain.get("address_pool", ())),
                merchant_address=chain.get("merchant_address"),
                max_amount_tag=chain.get("max_amount_tag", 9999),
            ))
            runtimes[int(chain["chain_id"])] = ChainRuntime(
                rpc_url=_value(chain, "rpc_url"), start_block=chain.get("start_block"),
                reorg_depth=chain.get("reorg_depth"), max_block_range=chain.get("max_block_range", 500),
            )

        api = raw.get("api", {})
        webhook = raw.get("webhook") or {}
        webhook_url = webhook.get("url")
        return AppConfig(
            database=raw.get("database", "stablepay.db"),
            api_host=api.get("host", "127.0.0.1"),
            api_port=int(api.get("port", 8080)),
            api_key=_value(api, "api_key"),
            gateway=GatewayConfig(
                chains=settings,
                invoice_ttl=float(raw.get("invoice_ttl_seconds", 1800)),
                quarantine=float(raw.get("address_quarantine_seconds", 86400)),
            ),
            chains=runtimes,
            webhook_url=webhook_url,
            webhook_secret=_value(webhook, "secret") if webhook_url else None,
            poll_interval=float(raw.get("poll_interval_seconds", 10)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"Invalid config {path}: {exc}") from exc
