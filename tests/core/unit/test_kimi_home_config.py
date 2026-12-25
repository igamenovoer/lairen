"""Kimi holder config capture/merge, login checks, and home template storage."""

from __future__ import annotations

import base64
import json
import tomllib
from pathlib import Path

import pytest

from lairen.errors import LairenError
from lairen.holder import holder_state
from lairen.models import Holder
from lairen.providers.kimi import KIMI_PROVIDER_NAME, KimiProvider
from lairen.store import HomeTemplateStore


def b64(value: dict[str, object]) -> str:
    return (
        base64.urlsafe_b64encode(json.dumps(value).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )


def jwt(claims: dict[str, object]) -> str:
    return f"{b64({'alg': 'none'})}.{b64(claims)}.signature"


def kimi_blob(user_id: str = "user-1", device_id: str = "dev-1") -> str:
    claims = {"user_id": user_id, "device_id": device_id}
    return json.dumps(
        {
            "access_token": jwt({**claims, "exp": 2_000_000_000}),
            "refresh_token": jwt({**claims, "exp": 2_000_100_000}),
            "expires_at": 2_000_000_000,
            "scope": "kimi-code",
            "token_type": "Bearer",
        }
    )


def write_donor_config(home: Path, default_model: str = "kimi-code/k3") -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        "\n".join(
            [
                f'default_model = "{default_model}"',
                "",
                "[thinking]",
                "enabled = true",
                'effort = "high"',
                "",
                f'[providers."{KIMI_PROVIDER_NAME}"]',
                'type = "kimi"',
                'base_url = "https://api.kimi.com/coding/v1"',
                'api_key = ""',
                "",
                f'[providers."{KIMI_PROVIDER_NAME}".oauth]',
                'storage = "file"',
                'key = "oauth/kimi-code"',
                "",
                "[providers.deepseek]",
                'type = "openai"',
                'base_url = "https://api.deepseek.com"',
                'api_key = "sk-secret-third-party"',
                "",
                '[models."kimi-code/k3"]',
                f'provider = "{KIMI_PROVIDER_NAME}"',
                'model = "k3"',
                "max_context_size = 1048576",
                'capabilities = ["thinking", "tool_use"]',
                "",
                '[models."kimi-code/kimi-for-coding"]',
                f'provider = "{KIMI_PROVIDER_NAME}"',
                'model = "kimi-for-coding"',
                "max_context_size = 1048576",
                "",
                '[models."deepseek/deepseek-flash"]',
                'provider = "deepseek"',
                'model = "deepseek-flash"',
                "max_context_size = 128000",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_kimi_login_detection_rejects_empty_tokens(tmp_path: Path) -> None:
    provider = KimiProvider()
    empty_blob = json.dumps(
        {
            "access_token": "",
            "refresh_token": "",
            "expires_at": 0,
            "scope": "kimi-code",
            "token_type": "Bearer",
            "expires_in": 0,
        }
    )
    assert not provider.has_login(empty_blob)
    with pytest.raises(LairenError, match="no login token"):
        provider.parse_identity(tmp_path, empty_blob)

    home = tmp_path / "holder"
    provider.write_live(home, empty_blob)
    holder = Holder(home=str(home))
    assert holder_state("kimi", holder) == "no-login"

    provider.write_live(home, kimi_blob())
    assert provider.has_login(kimi_blob())
    assert holder_state("kimi", holder) == "ok"


def test_capture_extra_files_keeps_only_managed_kimi_config(tmp_path: Path) -> None:
    home = tmp_path / "donor"
    write_donor_config(home, default_model="deepseek/deepseek-flash")
    provider = KimiProvider()

    files = provider.capture_extra_files(home)
    assert set(files) == {"config.toml"}
    assert "sk-secret-third-party" not in files["config.toml"]
    parsed = tomllib.loads(files["config.toml"])
    assert set(parsed["providers"]) == {KIMI_PROVIDER_NAME}
    assert parsed["providers"][KIMI_PROVIDER_NAME]["oauth"]["key"] == "oauth/kimi-code"
    assert set(parsed["models"]) == {"kimi-code/k3", "kimi-code/kimi-for-coding"}
    assert parsed["default_model"] == "kimi-code/kimi-for-coding"
    assert parsed["services"]["moonshot_search"]["oauth"]["key"] == "oauth/kimi-code"


def test_deploy_extra_files_writes_usable_config_and_preserves_healthy_one(
    tmp_path: Path,
) -> None:
    donor = tmp_path / "donor"
    write_donor_config(donor)
    provider = KimiProvider()
    files = provider.capture_extra_files(donor)

    fresh = tmp_path / "fresh"
    provider.deploy(fresh, kimi_blob())
    provider.deploy_extra_files(fresh, files)
    parsed = tomllib.loads((fresh / "config.toml").read_text(encoding="utf-8"))
    assert parsed["default_model"] == "kimi-code/k3"
    assert KIMI_PROVIDER_NAME in parsed["providers"]
    assert (fresh / provider.CREDENTIAL_RELPATH).is_file()

    # A healthy existing config (with comments and custom default) is untouched.
    existing_text = (
        "# user comment\n" + (fresh / "config.toml").read_text(encoding="utf-8")
    )
    existing_text = existing_text.replace(
        'default_model = "kimi-code/k3"', 'default_model = "kimi-code/kimi-for-coding"', 1
    )
    (fresh / "config.toml").write_text(existing_text, encoding="utf-8")
    provider.deploy_extra_files(fresh, files)
    assert (fresh / "config.toml").read_text(encoding="utf-8") == existing_text

    # An incomplete config gains managed entries without losing other providers.
    partial = tmp_path / "partial"
    (partial / "config.toml").parent.mkdir(parents=True, exist_ok=True)
    (partial / "config.toml").write_text(
        'default_model = "deepseek/deepseek-flash"\n'
        "[providers.deepseek]\n"
        'type = "openai"\n'
        'api_key = "sk-keep"\n'
        'base_url = "https://api.deepseek.com"\n'
        '[models."deepseek/deepseek-flash"]\n'
        'provider = "deepseek"\n'
        'model = "deepseek-flash"\n'
        "max_context_size = 128000\n",
        encoding="utf-8",
    )
    provider.deploy_extra_files(partial, files)
    merged = tomllib.loads((partial / "config.toml").read_text(encoding="utf-8"))
    assert merged["providers"]["deepseek"]["api_key"] == "sk-keep"
    assert KIMI_PROVIDER_NAME in merged["providers"]
    assert merged["default_model"] == "deepseek/deepseek-flash"
    assert "kimi-code/k3" in merged["models"]


def test_home_template_store_roundtrip_and_path_safety(tmp_path: Path) -> None:
    store = HomeTemplateStore(tmp_path / "templates")
    assert store.get("kimi", "u--d") == {}
    store.set("kimi", "u--d", {"config.toml": "x = 1\n"})
    assert store.get("kimi", "u--d") == {"config.toml": "x = 1\n"}

    store.set("kimi", "u--d", {"../escape": "bad", "/abs": "bad", "config.toml": "y = 2\n"})
    assert store.get("kimi", "u--d") == {"config.toml": "y = 2\n"}
    for path in (tmp_path / "templates").iterdir():
        assert (path.stat().st_mode & 0o777) == 0o600

    assert store.delete("kimi", "u--d") is True
    assert store.get("kimi", "u--d") == {}
    assert store.delete("kimi", "u--d") is False
