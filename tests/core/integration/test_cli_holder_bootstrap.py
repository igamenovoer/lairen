"""Self-contained holder creation, healing, and Kimi config bootstrap."""

from __future__ import annotations

import base64
import json
import shlex
import shutil
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from lairen.cli import cli
from lairen.providers import get_provider


def b64(value: dict[str, object]) -> str:
    return (
        base64.urlsafe_b64encode(json.dumps(value).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )


def jwt(claims: dict[str, object]) -> str:
    return f"{b64({'alg': 'none'})}.{b64(claims)}.signature"


def kimi_text(
    user_id: str = "user-1",
    device_id: str = "dev-1",
    access_exp: int = 2_000_000_000,
    refresh_exp: int = 2_000_100_000,
) -> str:
    claims = {"user_id": user_id, "device_id": device_id}
    return json.dumps(
        {
            "access_token": jwt({**claims, "exp": access_exp}),
            "refresh_token": jwt({**claims, "exp": refresh_exp}),
            "expires_at": access_exp,
            "scope": "kimi-code",
            "token_type": "Bearer",
        }
    )


def write_kimi_home(
    home: Path,
    user_id: str = "user-1",
    device_id: str = "dev-1",
    access_exp: int = 2_000_000_000,
    refresh_exp: int = 2_000_100_000,
) -> Path:
    cred = home / "credentials" / "kimi-code.json"
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text(
        kimi_text(user_id, device_id, access_exp, refresh_exp), encoding="utf-8"
    )
    (home / "config.toml").write_text(
        'default_model = "kimi-code/k3"\n'
        '[providers."managed:kimi-code"]\n'
        'type = "kimi"\n'
        'base_url = "https://api.kimi.com/coding/v1"\n'
        'api_key = ""\n'
        '[providers."managed:kimi-code".oauth]\n'
        'storage = "file"\n'
        'key = "oauth/kimi-code"\n'
        '[models."kimi-code/k3"]\n'
        'provider = "managed:kimi-code"\n'
        'model = "k3"\n'
        "max_context_size = 1048576\n",
        encoding="utf-8",
    )
    return home


def write_logged_out_home(home: Path) -> Path:
    cred = home / "credentials" / "kimi-code.json"
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text(
        json.dumps(
            {
                "access_token": "",
                "refresh_token": "",
                "expires_at": 0,
                "scope": "kimi-code",
                "token_type": "Bearer",
                "expires_in": 0,
            }
        ),
        encoding="utf-8",
    )
    return home


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv("LAIREN_HOME", str(tmp_path / "lairen"))
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)
    default_home = tmp_path / "default-kimi-home"
    write_kimi_home(default_home, user_id="default-user", device_id="default-dev")
    monkeypatch.setattr(get_provider("kimi"), "DEFAULT_HOME", default_home)
    return CliRunner()


def show(runner: CliRunner, ref: str) -> dict:
    result = runner.invoke(cli, ["account", "show", ref, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_auth_only_account_creates_holder_with_no_home_arg(
    runner: CliRunner, tmp_path: Path
) -> None:
    src = write_kimi_home(tmp_path / "src")
    result = runner.invoke(
        cli,
        [
            "account",
            "add",
            "--provider",
            "kimi",
            "--home",
            str(src),
            "--alias",
            "k1",
            "--no-holder",
        ],
    )
    assert result.exit_code == 0, result.output

    env_before = runner.invoke(cli, ["deploy", "env", "k1"])
    assert env_before.exit_code == 1
    assert "no holder home" in env_before.output
    assert show(runner, "k1")["ref"] in env_before.output
    assert "lairen account set-home" in env_before.output

    result = runner.invoke(cli, ["account", "set-home", "k1"])
    assert result.exit_code == 0, result.output
    payload = show(runner, "k1")
    holder_home = Path(payload["holder"]["home"])
    assert holder_home.parent.name == "kimi"
    assert holder_home.name == "k1"
    assert holder_home.is_dir()
    assert holder_home != src.resolve()
    assert payload["holder_state"] == "ok"
    config = tomllib.loads((holder_home / "config.toml").read_text(encoding="utf-8"))
    assert config["default_model"] == "kimi-code/k3"
    assert "managed:kimi-code" in config["providers"]

    env_result = runner.invoke(cli, ["deploy", "env", "k1", "--shell", "bash"])
    assert env_result.exit_code == 0, env_result.output
    assert env_result.stdout.strip() == f"export KIMI_CODE_HOME={shlex.quote(str(holder_home))}"


def test_set_home_materializes_into_missing_and_logged_out_paths(
    runner: CliRunner, tmp_path: Path
) -> None:
    src = write_kimi_home(tmp_path / "src")
    assert runner.invoke(
        cli,
        [
            "account", "add", "--provider", "kimi", "--home", str(src),
            "--alias", "k1", "--no-holder",
        ],
    ).exit_code == 0

    missing_target = tmp_path / "custom-holder"
    result = runner.invoke(
        cli, ["account", "set-home", "k1", "--home", str(missing_target)]
    )
    assert result.exit_code == 0, result.output
    assert (missing_target / "credentials" / "kimi-code.json").is_file()
    assert show(runner, "k1")["holder"]["home"] == str(missing_target.resolve())

    logged_out = write_logged_out_home(tmp_path / "logged-out-slot")
    result = runner.invoke(
        cli, ["account", "set-home", "k1", "--home", str(logged_out)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads((logged_out / "credentials" / "kimi-code.json").read_text()) == (
        json.loads((src / "credentials" / "kimi-code.json").read_text())
    )
    assert show(runner, "k1")["holder_state"] == "ok"


def test_deploy_env_restores_missing_and_logged_out_holder_from_store(
    runner: CliRunner, tmp_path: Path
) -> None:
    holder = write_kimi_home(tmp_path / "holder")
    assert runner.invoke(
        cli,
        ["account", "add", "--provider", "kimi", "--home", str(holder), "--alias", "k1"],
    ).exit_code == 0

    write_logged_out_home(holder)
    assert show(runner, "k1")["holder_state"] == "no-login"

    result = runner.invoke(cli, ["deploy", "env", "k1", "--shell", "bash"])
    assert result.exit_code == 0, result.output
    expected_export = f"export KIMI_CODE_HOME={shlex.quote(str(holder.resolve()))}"
    assert result.stdout.strip() == expected_export
    assert show(runner, "k1")["holder_state"] == "ok"
    restored = json.loads((holder / "credentials" / "kimi-code.json").read_text())
    assert restored["refresh_token"]

    shutil.rmtree(holder)
    result = runner.invoke(cli, ["deploy", "env", "k1", "--shell", "bash"])
    assert result.exit_code == 0, result.output
    assert (holder / "credentials" / "kimi-code.json").is_file()
    assert show(runner, "k1")["holder_state"] == "ok"


def test_deploy_env_refuses_holder_now_holding_foreign_identity(
    runner: CliRunner, tmp_path: Path
) -> None:
    holder = write_kimi_home(tmp_path / "holder")
    assert runner.invoke(
        cli,
        ["account", "add", "--provider", "kimi", "--home", str(holder), "--alias", "k1"],
    ).exit_code == 0

    write_kimi_home(holder, user_id="other-user", device_id="other-dev")
    result = runner.invoke(cli, ["deploy", "env", "k1"])
    assert result.exit_code == 1
    assert "holds kimi/other-user--other-dev" in result.output


def test_materialize_syncs_fresher_auth_from_known_lease_home(
    runner: CliRunner, tmp_path: Path
) -> None:
    src = write_kimi_home(
        tmp_path / "src", access_exp=2_000_000_000, refresh_exp=2_000_100_000
    )
    assert runner.invoke(
        cli,
        [
            "account", "add", "--provider", "kimi", "--home", str(src),
            "--alias", "k1", "--no-holder",
        ],
    ).exit_code == 0

    lease_home = tmp_path / "lease" / ".kimi-code"
    assert runner.invoke(
        cli, ["deploy", "copy", "k1", "--home", str(lease_home)]
    ).exit_code == 0

    fresher = write_kimi_home(
        lease_home, access_exp=2_000_500_000, refresh_exp=2_001_000_000
    )
    assert fresher == lease_home

    result = runner.invoke(cli, ["account", "set-home", "k1"])
    assert result.exit_code == 0, result.output
    holder_home = Path(show(runner, "k1")["holder"]["home"])
    deployed = json.loads((holder_home / "credentials" / "kimi-code.json").read_text())
    assert deployed["refresh_token"] == json.loads(
        (lease_home / "credentials" / "kimi-code.json").read_text()
    )["refresh_token"]
    assert deployed["expires_at"] == 2_000_500_000


def test_materialized_config_survives_losing_all_donor_homes(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = write_kimi_home(tmp_path / "src")
    assert runner.invoke(
        cli,
        [
            "account", "add", "--provider", "kimi", "--home", str(src),
            "--alias", "k1", "--no-holder",
        ],
    ).exit_code == 0

    shutil.rmtree(src)
    monkeypatch.setattr(
        get_provider("kimi"), "DEFAULT_HOME", tmp_path / "nonexistent-default"
    )

    result = runner.invoke(
        cli, ["account", "set-home", "k1", "--home", str(tmp_path / "isolated-holder")]
    )
    assert result.exit_code == 0, result.output
    config_path = tmp_path / "isolated-holder" / "config.toml"
    parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert "managed:kimi-code" in parsed["providers"]
    assert parsed["default_model"] == "kimi-code/k3"


def test_scan_ignores_logged_out_kimi_blob(runner: CliRunner, tmp_path: Path) -> None:
    scan_root = tmp_path / "scan-root"
    write_logged_out_home(scan_root / "empty-slot")
    result = runner.invoke(
        cli, ["account", "scan", str(scan_root), "--provider", "kimi", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert result.output.startswith("no accounts found")
