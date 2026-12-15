"""An InfluxDB source's options are checked the same from Python and a config file."""

import pytest

from sightglass import InfluxSource
from sightglass.dashboard import load

BASE = {"url": "http://x", "org": "o", "token": "t", "bucket": "b"}
BASE_LINES = 'url = "http://x"\norg = "o"\ntoken = "t"\nbucket = "b"'

# (Python arguments, config lines, message)
CHECKS = [
    pytest.param({"url": ""}, 'url = ""', "url: needs a url", id="url"),
    pytest.param({"org": ""}, 'org = ""', "org: needs an org", id="org"),
    pytest.param({"token": ""}, 'token = ""', "token: needs a token", id="token"),
    pytest.param(
        {"bucket": ""},
        'bucket = ""',
        "bucket: give a bucket, or a query (a bucket or a query, and not both)",
        id="neither",
    ),
    pytest.param(
        {"query": "q"},
        'query = "q"',
        "bucket: give a bucket, or a query (a bucket or a query, and not both)",
        id="both",
    ),
    pytest.param({"prefix": 1}, "prefix = 1", "prefix: must be text", id="text"),
    pytest.param(
        {"fields": "v"}, 'fields = "v"', "fields: must be a list of names", id="fields"
    ),
    pytest.param(
        {"id_from": [1]}, "id_from = [1]", "id_from: must be a list of names", id="ids"
    ),
    pytest.param(
        {"id_from": []}, "id_from = []", "id_from: needs at least one column", id="none"
    ),
    pytest.param(
        {"tags": {"a": 1}},
        "tags = { a = 1 }",
        "tags: tags must be a table of text",
        id="tags",
    ),
    pytest.param(
        {"interval": 0},
        "interval = 0",
        "interval: must be a number above 0",
        id="interval",
    ),
    pytest.param(
        {"window": "x"}, 'window = "x"', "window: must be a number above 0", id="window"
    ),
    pytest.param(
        {"timeout": True},
        "timeout = true",
        "timeout: must be a number above 0",
        id="timeout",
    ),
]


def config(tmp_path, lines):
    path = tmp_path / "dashboard.toml"
    path.write_text(
        f'[[source]]\ntype = "influxdb"\n{lines}\n[[panel]]\nids = ["a"]', "utf-8"
    )
    load(path)


@pytest.mark.parametrize(("options", "lines", "message"), CHECKS)
def test_each_check_gives_the_same_message_from_python_and_a_file(
    tmp_path, options, lines, message
):
    arguments = BASE | options
    with pytest.raises(ValueError) as in_python:
        InfluxSource(arguments.pop("url"), **arguments)
    keys = {line.split(" = ")[0] for line in lines.splitlines()}
    kept = [x for x in BASE_LINES.splitlines() if x.split(" = ")[0] not in keys]
    with pytest.raises(ValueError) as in_a_file:
        config(tmp_path, "\n".join([*kept, lines]))
    assert str(in_python.value) == message
    assert str(in_a_file.value).endswith(f": [[source]] 1: {message}")


def test_a_missing_key_is_named_by_the_source(tmp_path):
    with pytest.raises(ValueError, match=r"\[\[source\]\] 1: url: needs a url"):
        config(tmp_path, 'org = "o"')


def test_a_config_takes_the_keys_of_the_signature(tmp_path):
    with pytest.raises(ValueError, match="unknown 'colour'"):
        config(tmp_path, BASE_LINES + "\ncolour = 1")


def test_the_token_is_filled_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("INFLUX_TOKEN", "s3cret")
    path = tmp_path / "dashboard.toml"
    path.write_text(
        '[[source]]\ntype = "influxdb"\nurl = "http://x"\norg = "o"\n'
        'token = "${INFLUX_TOKEN}"\nbucket = "b"\n[[panel]]\nids = ["a"]',
        "utf-8",
    )
    (source,) = load(path).sources
    assert source.token == "s3cret"
