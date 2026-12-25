"""Kimi Code provider.

Kimi identities are sessions: ``user_id`` plus ``device_id``.  Two logins of
the same account are distinct, separately deployable units, so the account id
is ``user_id--device_id`` rather than just ``user_id``.

Kimi Code reads ``credentials/kimi-code.json`` only under ``KIMI_CODE_HOME``
(or ``~/.kimi-code``), and its model catalog lives in ``config.toml`` under the
``managed:kimi-code`` provider.  ``capture_extra_files`` / ``deploy_extra_files``
keep a non-secret managed-config template with the stored credential so lairen
can materialize complete holder homes on its own.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import tomllib
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from lairen.errors import LairenError
from lairen.providers.base import Identity, Provider
from lairen.util import atomic_write_text, epoch_to_iso, normalize_epoch, parse_jwt_claims

KIMI_PROVIDER_NAME = "managed:kimi-code"
KIMI_OAUTH_KEY = "oauth/kimi-code"
KIMI_DEFAULT_BASE_URL = "https://api.kimi.com/coding/v1"
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else json.dumps(key, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        inner = ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }" if inner else "{}"
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    raise LairenError(f"unsupported TOML value in kimi config: {type(value).__name__}")


def dump_toml(data: dict[str, Any]) -> str:
    lines: list[str] = []

    def emit_table(table: dict[str, Any], path: tuple[str, ...]) -> None:
        scalars = [(k, v) for k, v in table.items() if not isinstance(v, dict)]
        tables = [(k, v) for k, v in table.items() if isinstance(v, dict)]
        if path:
            if lines and lines[-1] != "":
                lines.append("")
            lines.append("[" + ".".join(_toml_key(part) for part in path) + "]")
        for key, value in scalars:
            lines.append(f"{_toml_key(str(key))} = {_toml_value(value)}")
        for key, value in tables:
            emit_table(value, (*path, str(key)))

    emit_table(data, ())
    return "\n".join(lines).lstrip("\n") + "\n"


def _read_toml(path: Path) -> dict[str, Any] | None:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    return data


def _loads_toml(text: str) -> dict[str, Any] | None:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _pick_default_model(models: dict[str, Any]) -> str | None:
    if not models:
        return None
    preferred = "kimi-code/kimi-for-coding"
    if preferred in models:
        return preferred
    return sorted(models)[0]


def _managed_subset(data: dict[str, Any]) -> dict[str, Any] | None:
    raw_providers = data.get("providers")
    providers = raw_providers if isinstance(raw_providers, dict) else {}
    src_provider = providers.get(KIMI_PROVIDER_NAME)
    if not isinstance(src_provider, dict):
        return None
    raw_models = data.get("models")
    src_models = raw_models if isinstance(raw_models, dict) else {}
    models = {
        str(key): copy.deepcopy(value)
        for key, value in src_models.items()
        if isinstance(value, dict) and value.get("provider") == KIMI_PROVIDER_NAME
    }
    if not models:
        return None

    raw_base_url = src_provider.get("base_url")
    base_url = (
        raw_base_url if isinstance(raw_base_url, str) and raw_base_url else KIMI_DEFAULT_BASE_URL
    )
    oauth = (
        copy.deepcopy(src_provider["oauth"])
        if isinstance(src_provider.get("oauth"), dict)
        else {}
    )
    oauth["storage"] = "file"
    oauth["key"] = KIMI_OAUTH_KEY
    provider: dict[str, Any] = {
        "type": "kimi",
        "base_url": base_url,
        "api_key": "",
        "oauth": oauth,
    }
    if isinstance(src_provider.get("display_name"), str):
        provider["display_name"] = src_provider["display_name"]

    default_model = data.get("default_model")
    if not (isinstance(default_model, str) and default_model in models):
        default_model = _pick_default_model(models)

    subset: dict[str, Any] = {"default_model": default_model}
    if isinstance(data.get("thinking"), dict):
        subset["thinking"] = copy.deepcopy(data["thinking"])
    subset["providers"] = {KIMI_PROVIDER_NAME: provider}
    subset["models"] = models

    base_services = f"{base_url.rstrip('/')}"
    services: dict[str, Any] = {}
    raw_services = data.get("services")
    src_services = raw_services if isinstance(raw_services, dict) else {}
    for name, suffix in (("moonshot_search", "/search"), ("moonshot_fetch", "/fetch")):
        src_service = src_services.get(name)
        service = copy.deepcopy(src_service) if isinstance(src_service, dict) else {}
        service["base_url"] = service.get("base_url") or f"{base_services}{suffix}"
        service["api_key"] = ""
        service["oauth"] = dict(oauth)
        services[name] = service
    subset["services"] = services
    return subset


def _target_config_usable(data: dict[str, Any]) -> bool:
    providers = data.get("providers")
    if not isinstance(providers, dict) or not isinstance(
        providers.get(KIMI_PROVIDER_NAME), dict
    ):
        return False
    models = data.get("models")
    if not isinstance(models, dict):
        return False
    managed = [
        key
        for key, value in models.items()
        if isinstance(value, dict) and value.get("provider") == KIMI_PROVIDER_NAME
    ]
    default_model = data.get("default_model")
    return bool(managed) and isinstance(default_model, str) and default_model in models


def _builtin_subset() -> dict[str, Any]:
    oauth = {"storage": "file", "key": KIMI_OAUTH_KEY}
    return {
        "providers": {
            KIMI_PROVIDER_NAME: {
                "type": "kimi",
                "base_url": KIMI_DEFAULT_BASE_URL,
                "api_key": "",
                "oauth": oauth,
            }
        },
        "services": {
            "moonshot_search": {
                "base_url": f"{KIMI_DEFAULT_BASE_URL}/search",
                "api_key": "",
                "oauth": dict(oauth),
            },
            "moonshot_fetch": {
                "base_url": f"{KIMI_DEFAULT_BASE_URL}/fetch",
                "api_key": "",
                "oauth": dict(oauth),
            },
        },
    }


class KimiProvider(Provider):
    name = "kimi"
    env_var = "KIMI_CODE_HOME"
    tested = True
    DEFAULT_HOME = Path.home() / ".kimi-code"
    CREDENTIAL_RELPATH = Path("credentials/kimi-code.json")
    PROJECT_HOME_NAME = ".kimi-code"

    def has_login(self, blob: str) -> bool:
        try:
            data = self.load_json(blob)
        except LairenError:
            return False
        return _non_empty_str(data.get("access_token")) or _non_empty_str(
            data.get("refresh_token")
        )

    def parse_identity(self, home: Path, blob: str) -> Identity:
        if not self.has_login(blob):
            raise LairenError(f"{home / self.CREDENTIAL_RELPATH} has no login token")
        data = self.load_json(blob)
        claims = parse_jwt_claims(data.get("access_token"))
        if not claims:
            claims = parse_jwt_claims(data.get("refresh_token"))
        user_id = claims.get("user_id") or claims.get("sub")
        device_id = claims.get("device_id")
        if not user_id:
            digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
            user_id = f"kimi-{digest}"
        identity = f"{user_id}--{device_id}" if device_id else str(user_id)
        return Identity(
            id=identity,
            label=str(user_id),
            extra={
                "user_id": user_id,
                "device_id": device_id,
                "scope": data.get("scope"),
            },
        )

    def local_usage(self, blob: str) -> dict[str, object]:
        data = self.load_json(blob)
        access_claims = parse_jwt_claims(data.get("access_token"))
        refresh_claims = parse_jwt_claims(data.get("refresh_token"))
        expires_at = normalize_epoch(data.get("expires_at") or access_claims.get("exp"))
        refresh_expires = normalize_epoch(refresh_claims.get("exp"))
        return {
            "user_id": access_claims.get("user_id") or access_claims.get("sub"),
            "device_id": access_claims.get("device_id"),
            "scope": data.get("scope"),
            "token_type": data.get("token_type"),
            "access_token_expires_at": expires_at,
            "access_token_expires_iso": epoch_to_iso(expires_at),
            "refresh_token_expires_at": refresh_expires,
            "refresh_token_expires_iso": epoch_to_iso(refresh_expires),
        }

    def capture_extra_files(self, home: Path) -> dict[str, str]:
        data = _read_toml(home / "config.toml")
        if data is None:
            return {}
        subset = _managed_subset(data)
        if subset is None:
            return {}
        return {"config.toml": dump_toml(subset)}

    def deploy_extra_files(self, home: Path, files: dict[str, str]) -> None:
        subset: dict[str, Any] | None = None
        raw_template = files.get("config.toml")
        if raw_template:
            parsed = _loads_toml(raw_template)
            if parsed is not None:
                subset = _managed_subset(parsed) or (
                    parsed if _target_config_usable(parsed) else None
                )
        if subset is None:
            subset = _managed_subset(_read_toml(self.default_home() / "config.toml") or {})
        if subset is None:
            subset = _builtin_subset()

        target_path = home / "config.toml"
        target_data = _read_toml(target_path)
        if target_data is not None and _target_config_usable(target_data):
            return
        target = target_data if target_data is not None else {}

        raw_providers = target.get("providers")
        providers = dict(raw_providers) if isinstance(raw_providers, dict) else {}
        src_provider = subset["providers"][KIMI_PROVIDER_NAME]
        existing_provider = providers.get(KIMI_PROVIDER_NAME)
        if isinstance(existing_provider, dict):
            merged_provider = {**src_provider, **existing_provider}
            merged_provider["type"] = "kimi"
            merged_provider["oauth"] = dict(src_provider["oauth"])
            merged_provider["api_key"] = ""
        else:
            merged_provider = copy.deepcopy(src_provider)
        providers[KIMI_PROVIDER_NAME] = merged_provider

        raw_models = target.get("models")
        models = dict(raw_models) if isinstance(raw_models, dict) else {}
        for key, value in subset.get("models", {}).items():
            models.setdefault(key, copy.deepcopy(value))
        managed_models = {
            key: value
            for key, value in models.items()
            if isinstance(value, dict) and value.get("provider") == KIMI_PROVIDER_NAME
        }

        merged: dict[str, Any] = {}
        default_model = target.get("default_model")
        if isinstance(default_model, str) and default_model in models:
            merged["default_model"] = default_model
        else:
            chosen = subset.get("default_model")
            if not (isinstance(chosen, str) and chosen in managed_models):
                chosen = _pick_default_model(managed_models)
            if chosen is not None:
                merged["default_model"] = chosen

        for key, value in target.items():
            if key not in ("default_model", "providers", "models", "thinking", "services"):
                merged[key] = value
        if isinstance(target.get("thinking"), dict):
            merged["thinking"] = target["thinking"]
        elif isinstance(subset.get("thinking"), dict):
            merged["thinking"] = copy.deepcopy(subset["thinking"])
        merged["providers"] = providers
        merged["models"] = models

        raw_services = target.get("services")
        services = dict(raw_services) if isinstance(raw_services, dict) else {}
        for name, service in subset.get("services", {}).items():
            services.setdefault(name, copy.deepcopy(service))
        if services:
            merged["services"] = services

        atomic_write_text(target_path, dump_toml(merged), mode=0o600)
