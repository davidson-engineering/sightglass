"""The sources a config file can name: ``[[source]]`` of a ``type``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..decoders import Decoder
from ..monitor import Source
from ._config import expand, number, only

SOURCE_KEYS = {
    "rest": set(),  # Endpoint's fields, and RestSource's: see source_keys
    "ads": {"file", "target", "variables", "types", "ip", "interval", "timeout"},
    "zmq": {"endpoint", "pattern", "bind", "decoder", "fields", "names"},
    "serial": {"port", "baudrate", "decoder", "fields", "names"},
    "influxdb": set(),  # InfluxSource's arguments: see source_keys
}
SOURCE_TYPES = tuple(SOURCE_KEYS)
REST_OWN = {"headers", "timeout"}  # RestSource's, besides every Endpoint field


def source_keys(kind: str) -> set[str]:
    """The keys a ``[[source]]`` of this type takes."""
    if kind == "rest":  # the dataclass's fields: a new one is a key at once
        from dataclasses import fields

        from ..sources.rest import Endpoint

        return {f.name for f in fields(Endpoint)} | REST_OWN
    if kind == "influxdb":  # the constructor's arguments
        from inspect import signature

        from ..sources.influx import InfluxSource

        return set(signature(InfluxSource).parameters)
    return SOURCE_KEYS[kind]


DECODERS = ("keyvalue", "json", "csv", "binary")


def build(table: dict[str, Any], index: int, base: Path) -> Source:
    where = f"[[source]] {index + 1}"
    kind = table.get("type", "rest")
    if kind not in SOURCE_TYPES:
        raise ValueError(
            f"{where}: type must be {' or '.join(SOURCE_TYPES)}, not {kind!r}"
        )
    only(table, source_keys(kind) | {"type"}, where)
    table = expand(table, where)
    return SOURCES[kind](table, where, base)


def _rest(table: dict[str, Any], where: str, base: Path) -> Source:
    if "url" not in table:
        raise ValueError(f"{where} needs a url")
    from dataclasses import fields

    from .. import Endpoint, RestSource

    interval = number(table, "interval", 1.0, where) if "interval" in table else None
    options = {f.name: table[f.name] for f in fields(Endpoint) if f.name in table}
    if interval is not None:
        options["interval"] = interval
    try:  # these check their own options, and don't know ``where``
        endpoint = Endpoint(**options)
        return RestSource(
            endpoint,
            interval=interval or 1.0,
            headers=table.get("headers", {}),
            timeout=number(table, "timeout", 5.0, where),
        )
    except ValueError as error:
        raise ValueError(f"{where}: {error}") from None


def _ads(table: dict[str, Any], where: str, base: Path) -> Source:
    """A PLC: ``file`` names an interface file (relative to this config), or
    ``target`` and ``variables`` say it here. Never writes to the PLC."""
    from .. import AdsSource

    options: dict[str, Any] = {}
    for key in ("interval", "timeout"):
        if key in table:
            options[key] = number(table, key, 1.0, where)
    if "file" in table:
        if not isinstance(table["file"], str):
            raise ValueError(f"file in {where} must be a path")
        if {"target", "variables", "types", "ip"} & table.keys():
            raise ValueError(f"{where}: with a file, the PLC is described in the file")
        try:
            return AdsSource.from_file(base / table["file"], **options)
        except OSError as error:
            raise ValueError(f"{where}: {error}") from None
    target = table.get("target")
    if not isinstance(target, str) or not target:
        raise ValueError(f"{where} needs a target (the AMS net id) or a file")
    variables = table.get("variables")
    if not isinstance(variables, list | dict) or not variables:
        raise ValueError(
            f'variables in {where} must be names (["MAIN.*"]) or a table of types'
        )
    if isinstance(variables, dict):
        for name, given in variables.items():
            if isinstance(given, dict) and given.get("write") is True:
                raise ValueError(
                    f"{where} never writes to the PLC; drop write = true from {name}"
                )
    for key in ("types", "ip"):
        if key in table:
            if not isinstance(table[key], str):
                raise ValueError(f"{key} in {where} must be text")
            options[key] = table[key]
    return AdsSource(target, variables, **options)


def _decoder(table: dict[str, Any], where: str) -> Decoder:
    from .. import BinaryFrameDecoder, CsvDecoder, JsonDecoder, KeyValueDecoder

    kind = table.get("decoder", "keyvalue")
    if kind not in DECODERS:
        raise ValueError(
            f"decoder in {where} must be {' or '.join(DECODERS)}, not {kind!r}"
        )
    for key, wanted in (("fields", "csv"), ("names", "binary")):
        if key in table and kind != wanted:
            raise ValueError(f'{key} in {where} goes with decoder = "{wanted}"')
    if kind == "csv":
        fields = table.get("fields")
        if (
            not isinstance(fields, list)
            or not fields
            or not all(isinstance(f, str) for f in fields)
        ):
            raise ValueError(f"{where}: decoder csv needs fields, a list of ids")
        return CsvDecoder(fields)
    if kind == "binary":
        names = table.get("names")
        if (
            not isinstance(names, dict)
            or not names
            or not all(k.isdigit() and isinstance(v, str) for k, v in names.items())
        ):
            raise ValueError(
                f'{where}: decoder binary needs names, a table like {{ "1" = "X" }}'
            )
        return BinaryFrameDecoder({int(byte): name for byte, name in names.items()})
    return JsonDecoder() if kind == "json" else KeyValueDecoder()


def _zmq(table: dict[str, Any], where: str, base: Path) -> Source:
    from .. import ZmqSource

    pattern = table.get("pattern", "sub")
    if pattern not in ("sub", "pull"):
        raise ValueError(f"pattern in {where} must be sub or pull, not {pattern!r}")
    endpoint = table.get("endpoint", "tcp://localhost:5556")
    if not isinstance(endpoint, str):
        raise ValueError(f"endpoint in {where} must be text")
    bind = table.get("bind")
    if bind is not None and not isinstance(bind, bool):
        raise ValueError(f"bind in {where} must be true or false")
    return ZmqSource(
        endpoint, decoder=_decoder(table, where), pattern=pattern, bind=bind
    )


def _serial(table: dict[str, Any], where: str, base: Path) -> Source:
    from .. import SerialSource

    port = table.get("port", "auto")
    if not isinstance(port, str):
        raise ValueError(f"port in {where} must be text")
    baudrate = int(number(table, "baudrate", 115200, where))
    return SerialSource(port, baudrate=baudrate, decoder=_decoder(table, where))


def _influxdb(table: dict[str, Any], where: str, base: Path) -> Source:
    from .. import InfluxSource

    options = {key: value for key, value in table.items() if key != "type"}
    for key in ("url", "org", "token"):  # InfluxSource says which is missing
        options.setdefault(key, "")
    try:  # it checks its own options, and doesn't know ``where``
        return InfluxSource(options.pop("url"), **options)
    except ValueError as error:
        raise ValueError(f"{where}: {error}") from None


SOURCES = {
    "rest": _rest,
    "ads": _ads,
    "zmq": _zmq,
    "serial": _serial,
    "influxdb": _influxdb,
}
