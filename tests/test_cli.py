from __future__ import annotations

import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest

from remote_ssh_mcp import __version__, cli
from remote_ssh_mcp.cli import _find_remote_error, build_parser
from remote_ssh_mcp.errors import RemoteMCPError

ROOT = Path(__file__).resolve().parents[1]


def test_help_exits_without_required_arguments(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["--help"])

    assert raised.value.code == 0
    output = capsys.readouterr().out
    assert "--connect-timeout" in output
    assert "--max-sessions" in output
    assert "transfers per session" in output
    assert "--target" not in output


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["--version"])

    assert raised.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_parser_has_no_startup_target() -> None:
    args = build_parser().parse_args([])

    assert not hasattr(args, "target")


def test_expected_startup_error_is_found_inside_exception_group() -> None:
    expected = RemoteMCPError("connection_start_failed", "master failed")
    grouped = ExceptionGroup("transport", [RuntimeError("noise"), expected])

    assert _find_remote_error(grouped) is expected


@pytest.mark.parametrize(
    ("entry", "arguments", "expected"),
    [
        (cli.main, {}, {"repository_root": None, "installed": False}),
        (
            cli.main,
            {"repository_root": Path("/explicit")},
            {"repository_root": Path("/explicit"), "installed": False},
        ),
        (cli.installed_main, {}, {"repository_root": None, "installed": True}),
    ],
)
def test_each_entry_point_selects_exactly_one_root_mode(
    monkeypatch: pytest.MonkeyPatch,
    entry: Callable[..., int],
    arguments: dict[str, object],
    expected: dict[str, object],
) -> None:
    selected: list[dict[str, object]] = []

    def refuse(_args: object, **options: object) -> None:
        selected.append(options)
        raise RemoteMCPError("invalid_configuration", "stop before serving")

    monkeypatch.setattr(cli.RuntimeConfig, "from_namespace", refuse)

    with pytest.raises(SystemExit) as raised:
        entry([], **arguments)

    assert raised.value.code == 2
    assert selected == [expected]


def test_console_script_is_the_installed_entry_point() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert project["project"]["scripts"] == {
        "remote-ssh-mcp": "remote_ssh_mcp.cli:installed_main"
    }
