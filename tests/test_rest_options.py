"""A REST source's options mean the same, and are checked the same, from Python,
the command line and a config file."""

from dataclasses import fields

import pytest

from sightglass import Endpoint, RestSource
from sightglass.cli import build, parser
from sightglass.dashboard import load
from sightglass.dashboard.sources import source_keys

# (Python arguments, command line, config lines, message)
CHECKS = [
    pytest.param(
        {"url": "localhost:8000"},
        ["--rest", "localhost:8000"],
        'url = "localhost:8000"',
        "url: wants an http:// or https:// URL",
        id="scheme",
    ),
    pytest.param(
        {"url": "http://"},
        ["--rest", "http://"],
        'url = "http://"',
        "url: wants an http:// or https:// URL",
        id="host",
    ),
    pytest.param(
        {"url": ""},
        ["--rest", ""],
        'url = ""',
        "url: needs a URL",
        id="empty",
    ),
    pytest.param(
        {"url": "http://x", "headers": {"": "v"}},
        ["--rest", "http://x", "--rest-header", ": v"],
        'url = "http://x"\nheaders = { "" = "v" }',
        "headers: must be names and values that are text",
        id="header-name",
    ),
]


def python(options):
    options = dict(options)
    headers = options.pop("headers", None)
    RestSource(Endpoint(**options), headers=headers)


def command_line(argv):
    build(parser().parse_args(argv))


def config(tmp_path, lines):
    path = tmp_path / "dashboard.toml"
    path.write_text(f'[[source]]\n{lines}\n[[panel]]\nids = ["a"]', "utf-8")
    load(path)


@pytest.mark.parametrize(("options", "argv", "lines", "message"), CHECKS)
def test_each_check_gives_the_same_message_from_every_path(
    tmp_path, options, argv, lines, message
):
    with pytest.raises(ValueError) as in_python:
        python(options)
    with pytest.raises(ValueError) as on_the_command_line:
        command_line(argv)
    with pytest.raises(ValueError) as in_a_file:
        config(tmp_path, lines)
    assert str(in_python.value) == message
    assert str(on_the_command_line.value).endswith(f": {message}")
    assert str(on_the_command_line.value).startswith("--rest")
    assert str(in_a_file.value).endswith(f": [[source]] 1: {message}")


def test_a_config_url_without_a_scheme_fails_in_one_line(tmp_path):
    with pytest.raises(ValueError) as error:
        config(tmp_path, 'url = "localhost:8000"')
    assert "\n" not in str(error.value)
    with pytest.raises(ValueError, match="url: wants an http"):
        Endpoint("localhost:8000")


def test_the_command_line_names_the_flag_of_the_option():
    with pytest.raises(ValueError, match=r"^--rest-interval: interval: "):
        command_line(["--rest", "http://x", "--rest-interval", "0"])


def test_a_config_names_its_source_by_position(tmp_path):
    path = tmp_path / "dashboard.toml"
    path.write_text(
        '[[source]]\nurl = "http://x"\n[[source]]\nurl = "x:1"\n[[panel]]\nids = ["a"]',
        "utf-8",
    )
    with pytest.raises(ValueError, match=r": \[\[source\]\] 2: url: "):
        load(path)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (
            {"accept": ["503"]},
            "accept: accept in ['503'] is not a list of status codes",
        ),
        ({"accept": True}, "accept: accept in True is not a list of status codes"),
        ({"include": "a*"}, "include: include in 'a*' is not a list of id patterns"),
        ({"rate": [1]}, "rate: rate in [1] is not a list of id patterns"),
        ({"interval": 0}, "interval: must be a number above 0"),
        ({"prefix": 5}, "prefix: a prefix of 5 must be text"),
    ],
)
def test_endpoint_checks_its_own_arguments(options, message):
    with pytest.raises(ValueError) as error:
        Endpoint("http://x", **options)
    assert str(error.value) == message


def test_a_config_takes_lists_for_endpoint_tuples(tmp_path):
    path = tmp_path / "dashboard.toml"
    path.write_text(
        '[[source]]\nurl = "http://x"\naccept = [503]\nrate = ["a"]\n'
        '[[panel]]\nids = ["a"]',
        "utf-8",
    )
    (endpoint,) = load(path).sources[0].endpoints
    assert (endpoint.accept, endpoint.rate) == ((503,), ("a",))


def test_config_keys_are_the_endpoints_fields_and_the_sources_own():
    assert source_keys("rest") == {f.name for f in fields(Endpoint)} | {
        "headers",
        "timeout",
    }
