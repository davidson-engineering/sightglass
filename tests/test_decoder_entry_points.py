"""Decoders: feed() for a stream, decode() for a message, both returning the
updates with the lines they couldn't read."""

import asyncio
import io
import logging

from aiohttp.test_utils import TestClient, TestServer

from sightglass import (
    CsvDecoder,
    JsonOrPairsDecoder,
    KeyValueDecoder,
    Monitor,
    SerialSource,
    StdinSource,
    WebDashboard,
    ZmqSource,
)

from .conftest import until
from .test_sources import _free_port


def test_feed_and_decode_return_updates_and_unread_lines():
    stream = CsvDecoder(["a", "b"])
    fed = stream.feed(b"1,2\nbad\n3,4\n")
    assert fed == [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]
    assert [(u.number, u.data) for u in fed.unread] == [(2, "bad")]

    message = CsvDecoder(["a", "b"]).decode(b"1,2\n\nbad")
    assert message == [{"a": "1", "b": "2"}]
    assert [(u.number, u.data) for u in message.unread] == [(3, "bad")]


def test_a_clean_chunk_has_nothing_unread():
    assert CsvDecoder(["a"]).feed(b"1\n").unread == []


def test_decode_line_is_private():
    assert not hasattr(CsvDecoder, "decode_line")


def test_json_or_pairs_decoder():
    decoded = JsonOrPairsDecoder().decode(b'{"x": {"y": 1}}\nn=2 s="a b"\nhello there')
    assert decoded == [{"x.y": 1}, {"n": "2", "s": "a b"}]
    assert [u.number for u in decoded.unread] == [3]


async def test_post_with_one_bad_line_names_it_and_applies_nothing():
    monitor = Monitor()
    dashboard = WebDashboard()
    async with TestClient(TestServer(dashboard.app(monitor))) as client:
        response = await client.post("/update", data=b"a=1\nnonsense\nb=2\n")
        assert response.status == 400
        assert "line 2" in await response.text()
        assert "a" not in monitor and "b" not in monitor
        assert (await client.post("/update", data=b"a=1\nb=2\n")).status == 204
    assert monitor["a"].value == "1"


async def test_stdin_passes_non_value_lines_through_with_the_same_decoder_type():
    source = StdinSource(
        stream=io.StringIO("hello\nx=1\n"), output=(echoed := io.StringIO())
    )
    assert isinstance(source.decoder, JsonOrPairsDecoder)
    assert [batch async for batch in source.updates()] == [[{"x": "1"}]]
    assert echoed.getvalue() == "hello\n"
    assert source.decoder.rejected == 0  # the program's output, not refusals


async def test_serial_logs_refusals_through_the_decoder(fake_device, consume, caplog):
    decoder = CsvDecoder(["a"])
    with caplog.at_level(logging.WARNING):
        consume(Monitor(), SerialSource(fake_device.port, decoder=decoder))
        await asyncio.sleep(0.3)
        fake_device.write(b"1\n")
        fake_device.write(b"1,2,3\n")
        await until(lambda: decoder.rejected >= 1)
    assert "CsvDecoder rejected 1 message(s)" in caplog.text


async def test_zmq_logs_refusals_through_the_decoder(consume, caplog):
    import zmq

    port = _free_port()
    pusher = zmq.Context.instance().socket(zmq.PUSH)
    pusher.setsockopt(zmq.LINGER, 0)
    pusher.connect(f"tcp://127.0.0.1:{port}")
    decoder = KeyValueDecoder()
    try:
        pusher.send_string("bare")
        with caplog.at_level(logging.WARNING):
            consume(
                Monitor(),
                ZmqSource(f"tcp://127.0.0.1:{port}", pattern="pull", decoder=decoder),
            )
            await until(lambda: decoder.rejected >= 1)
    finally:
        pusher.close()
    assert "KeyValueDecoder rejected 1 message(s)" in caplog.text
