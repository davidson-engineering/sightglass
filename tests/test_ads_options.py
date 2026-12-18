"""An ADS source's options mean the same, and are checked the same, from Python,
the command line and a config file. What is not about the source's own
arguments stays with the command line and the config loader, and is tested
here as such."""

import sys

import pytest

if sys.platform == "win32":
    # Importing AdsSource loads pyads, which needs TwinCAT's router on Windows.
    pytest.skip("ADS needs pyads' own router (Linux, macOS)", allow_module_level=True)

from sightglass import AdsSource
from sightglass.cli import build, parser
from sightglass.dashboard import load

NET_ID = "5.12.34.56.1.1"

# (id, Python arguments, command line, config lines, message)
CHECKS = [
    pytest.param(
        {"target": "x:y", "variables": ["A.*"]},
        ["--ads", "x:y", "--vars", "A.*"],
        'target = "x:y"\nvariables = ["A.*"]',
        "target: expected an AMS net id or address, then :port, not 'x:y'",
        "--ads",
        id="target-form",
    ),
    pytest.param(
        {"target": " ", "variables": ["A.*"]},
        ["--ads", " ", "--vars", "A.*"],
        'target = " "\nvariables = ["A.*"]',
        "target: needs a target (the PLC's AMS net id or address)",
        "--ads",
        id="target-empty",
    ),
    pytest.param(
        {"target": NET_ID, "variables": ["A B"]},
        ["--ads", NET_ID, "--vars", "A B"],
        f'target = "{NET_ID}"\nvariables = ["A B"]',
        "variables: not a PLC variable name: 'A B'",
        "--vars",
        id="variable-name",
    ),
    pytest.param(
        {"target": NET_ID, "variables": ["A.*"], "interval": 0},
        ["--ads", "interval0.toml"],
        f'target = "{NET_ID}"\nvariables = ["A.*"]\ninterval = 0',
        "interval: must be a number above 0",
        "--ads",
        id="interval",
    ),
]


def python(options):
    AdsSource(**options)


def command_line(argv, tmp_path):
    if "interval0.toml" in argv:
        path = tmp_path / "interval0.toml"
        path.write_text(
            f'target = "{NET_ID}"\ninterval = 0\n[variables]\n"A.n" = {{}}\n', "utf-8"
        )
        argv = [str(path) if a == "interval0.toml" else a for a in argv]
    build(parser().parse_args(argv))


def config(tmp_path, lines):
    path = tmp_path / "dashboard.toml"
    path.write_text(
        f'[[source]]\ntype = "ads"\n{lines}\n[[panel]]\nids = ["a"]', "utf-8"
    )
    load(path)


@pytest.mark.parametrize(("options", "argv", "lines", "message", "flag"), CHECKS)
def test_each_check_gives_the_same_message_from_every_path(
    tmp_path, options, argv, lines, message, flag
):
    with pytest.raises(ValueError) as in_python:
        python(options)
    with pytest.raises(ValueError) as on_the_command_line:
        command_line(argv, tmp_path)
    with pytest.raises(ValueError) as in_a_file:
        config(tmp_path, lines)
    assert str(in_python.value) == message
    assert str(on_the_command_line.value) == f"{flag}: {message}"
    assert str(in_a_file.value).endswith(f": [[source]] 1: {message}")


def test_no_variables_is_one_check_with_a_command_line_hint():
    message = "variables: the variables to read must be names"
    with pytest.raises(ValueError, match=message):
        AdsSource(NET_ID, [])
    with pytest.raises(ValueError, match="--ads needs --vars naming what to show"):
        build(parser().parse_args(["--ads", NET_ID]))


def test_allow_writes_needs_a_variable_marked_write_in_python_and_the_file(tmp_path):
    message = "allow_writes: needs a variable marked write = true"
    with pytest.raises(ValueError, match=message):
        AdsSource(NET_ID, ["GVL.n"], allow_writes=True)
    path = tmp_path / "plc.toml"
    path.write_text(f'target = "{NET_ID}"\n[variables]\n"GVL.n" = {{}}\n', "utf-8")
    with pytest.raises(ValueError, match=message):
        AdsSource.from_file(path, allow_writes=True)
    with pytest.raises(ValueError) as error:
        build(
            parser().parse_args(["--ads", str(path), "--allow-writes", "--token", "t"])
        )
    assert str(error.value).startswith(f"--allow-writes: {message}")
    with pytest.raises(ValueError, match="needs an interface file marking"):
        build(parser().parse_args(["--ads", NET_ID, "--vars", "A", "--allow-writes"]))


def test_allow_writes_needing_a_token_is_the_command_lines_rule(tmp_path):
    """The token belongs to the web dashboard, so AdsSource knows nothing of it."""
    path = tmp_path / "plc.toml"
    path.write_text(
        f'target = "{NET_ID}"\n[variables]\n"GVL.n" = {{ write = true }}\n', "utf-8"
    )
    with pytest.raises(ValueError, match="--allow-writes needs --token"):
        build(parser().parse_args(["--ads", str(path), "--allow-writes"]))


def test_a_config_dashboard_never_writing_is_the_config_loaders_policy(tmp_path):
    """AdsSource accepts write = true; the config loader refuses it."""
    AdsSource(NET_ID, {"GVL.n": {"write": True}})
    with pytest.raises(ValueError, match="never writes to the PLC; drop write = true"):
        config(
            tmp_path,
            f'target = "{NET_ID}"\nvariables = {{ "GVL.n" = {{ write = true }} }}',
        )
