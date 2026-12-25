"""Rich table rendering: width fit, ANSI behavior, and no-loss wrapping."""

from __future__ import annotations

from io import StringIO

import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from lairen.cli import _print_table, _wrap_value

HEADERS = ("REF", "ALIAS", "LABEL", "AUTH", "HOLDER", "HOLDER STATE", "DEPLOYED")
REF_A = "kimi/dahtvhvtuanmgr37ecj0--66589f22-fc6a-4985-b791-92e800f0e7d4"
REF_B = "kimi/dahtvhvtuanmgr37ecj0--bbc12aa4-60ae-42a3-a62c-607edec7d13e"
HOME_A = "/home/huangzhe/.local/share/lairen/holders/kimi/kimi-3180-1"
ROWS = [
    (
        REF_A,
        "kimi-3180-1",
        "dahtvhvtuanmgr37ecj0",
        "stored",
        HOME_A,
        "ok",
        "/data/huangzhe/code/media-indexing (copy)",
    ),
    (
        REF_B,
        "kimi-3180-2",
        "dahtvhvtuanmgr37ecj0",
        "none",
        "/home/huangzhe/.local/share/lairen/holders/kimi/kimi-3180-2",
        "no-login",
        "/data/huangzhe/code/passenger_flow_ros (copy)\n/data/huangzhe/code/PassengerFlow (copy)",
    ),
]


def tty_console(width: int) -> tuple[Console, StringIO]:
    buf = StringIO()
    con = Console(
        file=buf,
        force_terminal=True,
        width=width,
        height=25,
        color_system="standard",
        markup=False,
        highlight=False,
    )
    return con, buf


def plain_lines(rendered: str) -> list[str]:
    plain = Text.from_ansi(rendered).plain
    return plain.splitlines()


def test_narrow_tty_uses_vertical_blocks_and_preserves_full_values() -> None:
    con, buf = tty_console(80)
    _print_table(HEADERS, ROWS, console=con)
    raw = buf.getvalue()
    lines = plain_lines(raw)

    assert "\x1b[" in raw  # styled on a real terminal
    assert max(cell_len(line) for line in lines) <= 80
    assert "…" not in lines[0]
    assert all("…" not in line for line in lines)
    assert "╭" not in raw and "│" not in raw  # vertical key-value layout, not cramped grid

    assert any(REF_A in line for line in lines)
    assert any(REF_B in line for line in lines)
    assert any(HOME_A in line for line in lines)
    assert any("/data/huangzhe/code/passenger_flow_ros (copy)" in line for line in lines)
    assert any("/data/huangzhe/code/PassengerFlow (copy)" in line for line in lines)


def test_wide_tty_uses_horizontal_rounded_table() -> None:
    con, buf = tty_console(240)
    _print_table(HEADERS, ROWS, console=con)
    lines = plain_lines(buf.getvalue())

    assert max(cell_len(line) for line in lines) <= 240
    assert any("╭" in line and "┬" in line for line in lines)
    header_line = next(line for line in lines if "HOLDER STATE" in line and "REF" in line)
    assert "DEPLOYED" in header_line
    assert any(REF_A in line for line in lines)
    assert all("…" not in line for line in lines)


@pytest.mark.parametrize("width", [40, 80, 120])
def test_tty_tables_never_exceed_terminal_width(width: int) -> None:
    con, buf = tty_console(width)
    _print_table(HEADERS, ROWS, console=con)
    lines = plain_lines(buf.getvalue())
    assert max(cell_len(line) for line in lines) <= width


def test_non_tty_output_is_plain_and_ignores_ansi(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("COLUMNS", raising=False)
    _print_table(HEADERS, ROWS)
    out = capsys.readouterr().out
    assert "\x1b[" not in out
    assert "…" not in out
    assert REF_A in out
    assert "/data/huangzhe/code/PassengerFlow (copy)" in out


def test_wrap_value_breaks_at_boundaries_without_losing_nonspace_text() -> None:
    path = "/data/huangzhe/code/some-very-long-project-name/.local/share/kimi-holder-3180"
    wrapped = _wrap_value(path, 28)
    lines = wrapped.split("\n")
    assert all(cell_len(line) <= 28 for line in lines)
    assert "".join("".join(lines).split()) == "".join(path.split())
    assert all(line.endswith(("/", "-")) for line in lines[:-1])

    timestamp = "2026-12-25T13:48:39+00:00"
    assert _wrap_value(timestamp, 10, atomic=True) == timestamp


def test_cli_columns_env_bounds_plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from lairen.cli import cli

    monkeypatch.setenv("COLUMNS", "80")
    result = CliRunner().invoke(cli, ["providers"])
    assert result.exit_code == 0, result.output
    assert "\x1b[" not in result.output
    assert "…" not in result.output
    assert "PROVIDER" in result.output and "kimi" in result.output
    lines = result.output.rstrip("\n").splitlines()
    assert max(cell_len(line) for line in lines) <= 80
