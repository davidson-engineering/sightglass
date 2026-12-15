"""A decoder's options are checked the same way from Python, the command line
and a config file: one message, after each path's own location."""

import pytest

from sightglass import BinaryFrameDecoder, CsvDecoder
from sightglass.cli import build, parser
from sightglass.dashboard import load

# (Python call, --csv/--binary flag, config source lines, message)
CASES = [
    pytest.param(
        lambda: BinaryFrameDecoder({300: "X"}),
        ["--binary", "300=X"],
        'decoder = "binary"\nnames = { "300" = "X" }',
        "byte 300 is not from 0 to 255",
        id="byte-too-high",
    ),
    pytest.param(
        lambda: BinaryFrameDecoder({-1: "X"}),
        ["--binary=-1=X"],
        'decoder = "binary"\nnames = { "-1" = "X" }',
        "byte -1 is not from 0 to 255",
        id="byte-negative",
    ),
    pytest.param(
        lambda: BinaryFrameDecoder({"X": "Y"}),
        ["--binary", "X=Y"],
        'decoder = "binary"\nnames = { "X" = "Y" }',
        "byte 'X' is not a number",
        id="byte-not-a-number",
    ),
    pytest.param(
        lambda: BinaryFrameDecoder({" 300 ": "X"}),
        ["--binary", " 300 = X"],
        'decoder = "binary"\nnames = { " 300 " = "X" }',
        "byte 300 is not from 0 to 255",
        id="byte-with-spaces",
    ),
    pytest.param(
        lambda: BinaryFrameDecoder({1: " "}),
        ["--binary", "1= "],
        'decoder = "binary"\nnames = { "1" = " " }',
        "byte 1 has no name",
        id="binary-empty-name",
    ),
    pytest.param(
        lambda: CsvDecoder(["a", "", "b"]),
        ["--csv", "a,,b"],
        'decoder = "csv"\nfields = ["a", "", "b"]',
        "field 2 has no name",
        id="csv-empty-field",
    ),
    pytest.param(
        lambda: CsvDecoder(["a", " "]),
        ["--csv", "a, "],
        'decoder = "csv"\nfields = ["a", " "]',
        "field 2 has no name",
        id="csv-blank-field",
    ),
]


@pytest.mark.parametrize(("make", "argv", "source", "message"), CASES)
def test_each_path_gives_the_decoders_message(make, argv, source, message, tmp_path):
    with pytest.raises(ValueError) as python:
        make()
    assert str(python.value).startswith(message)

    with pytest.raises(ValueError) as cli:
        build(parser().parse_args(["--serial", "auto", *argv, "--port", "0"]))
    assert str(cli.value).endswith(f": {python.value}")
    assert str(cli.value).startswith(argv[0].partition("=")[0])

    path = tmp_path / "dashboard.toml"
    path.write_text(
        f'[[source]]\ntype = "serial"\n{source}\n[[panel]]\nids = ["a"]\n', "utf-8"
    )
    with pytest.raises(ValueError) as config:
        load(path)
    assert str(config.value).endswith(f"[[source]] 1: {python.value}")


def test_a_byte_with_spaces_is_the_same_byte_everywhere(tmp_path):
    assert BinaryFrameDecoder({" 1 ": " X "}).names == {1: "X"}
    flag = build(parser().parse_args(["--zmq", "tcp://x:1", "--binary", " 1 = X "]))
    assert flag[1][0].decoder.names == {1: "X"}
    path = tmp_path / "dashboard.toml"
    path.write_text(
        '[[source]]\ntype = "zmq"\ndecoder = "binary"\nnames = { " 1 " = "X" }\n'
        '[[panel]]\nids = ["a"]\n',
        "utf-8",
    )
    assert load(path).sources[0].decoder.names == {1: "X"}
