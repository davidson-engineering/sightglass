import asyncio
import io
import json
import os
import re

import pytest
from aiohttp.test_utils import TestClient, TestServer

from sightglass import (
    LogMonitor,
    MachineState,
    Monitor,
    ProgressBar,
    RangeBar,
    Sparkline,
    TerminalDisplay,
    TextElement,
    WebDashboard,
)
from sightglass.formatting import visible_len
from sightglass.monitor import WRITES_ENV

from .conftest import Device, until


def make_monitor() -> Monitor:
    monitor = Monitor()
    monitor.add(TextElement("speed", caption="Speed: "))
    monitor.add_group("X", [RangeBar("velocity", units="mm/s")])
    monitor.add(ProgressBar("job", border=True))
    monitor.add(MachineState("machine", states=["estop", "enabled"]))
    return monitor


# -- terminal -----------------------------------------------------------------


def test_terminal_frame(monkeypatch):
    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((120, 40)))
    monitor = make_monitor()
    monitor.update({"speed": 5, "X.velocity": 50, "job": 25})
    frame = TerminalDisplay(width=40).render(monitor).split("\n")
    assert frame[0] == "Speed: 5"
    assert frame[1] == "┌─ X ──────────────────────────────────┐"
    assert frame[2].startswith(f"│ {'velocity':<12} [")
    assert frame[2].endswith("50.00 mm/s │")
    assert frame[4] == "┌─ job ────────────────────────────────┐"
    assert "25.0%" in frame[5]
    assert all(len(line) == 40 for line in frame[1:7])


def test_terminal_width_follows_a_narrow_terminal(monkeypatch):
    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((30, 40)))
    frame = TerminalDisplay(width=60).render(make_monitor()).split("\n")
    assert len(frame[1]) == 30


LONG = "a status message far longer than the narrowest terminal"


def every_element(border: bool) -> Monitor:
    """One of each element type, with values longer than a narrow terminal."""
    from sightglass import (
        Coordinate,
        Counters,
        IndicatorLamp,
        Table,
    )

    monitor = Monitor()
    columns = ["c1", "c2", "c3", "c4", "c5", "c6"]
    monitor.add(
        TextElement("status", label="a long status label", border=border),
        ProgressBar("job", label="a long progress label", border=border),
        RangeBar("speed", units="mm/s", border=border),
        Sparkline("rate", units="items/s", border=border),
        LogMonitor("log", border=border),
        IndicatorLamp("pump", label="a long lamp label", border=border),
        MachineState("machine", states=["estop", "enabled", "homed"], border=border),
        Coordinate("pos", units="mm", border=border),
        Counters("jobs", ["submitted", "done", "failed"], border=border),
        Table("narrow", rows=["first row"], columns=columns[:2], border=border),
        Table("wide", rows=["first row"], columns=columns, border=border),
    )
    monitor.update(
        {
            "status": LONG,
            "job": 40,
            "speed": 123456.789,
            "rate": 1234567,
            "log": LONG,
            "pump": True,
            "machine": 5,
            "pos": [12345.678, -2345.678, 345.678],
            "jobs": {"submitted": 123456, "done": 123000, "failed": 456},
            "narrow.first row.c1": LONG,
            "wide.first row.c6": LONG,
        }
    )
    return monitor


@pytest.mark.parametrize("border", [False, True])
@pytest.mark.parametrize("width", [20, 40, 80])
def test_terminal_never_draws_past_its_width(monkeypatch, width, border):
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda: os.terminal_size((width, 200))
    )
    frame = TerminalDisplay(width=width).render(every_element(border))
    too_wide = [line for line in frame.split("\n") if visible_len(line) > width]
    assert too_wide == []


def test_terminal_screen_draws_the_whole_terminal(monkeypatch):
    """A screen function lays out the frame itself, like a custom web page."""
    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((100, 3)))
    calls = []

    def screen(monitor, width, height):
        calls.append((width, height))
        return "\n".join(f"line {i}: {monitor['speed'].text}" for i in range(5))

    monitor = make_monitor()
    monitor.set("speed", 7)
    frame = TerminalDisplay(screen=screen).render(monitor)
    assert calls == [(100, 3)]  # the whole terminal, not the 60-column default
    assert frame.split("\n") == ["line 0: 7", "line 1: 7", "line 2: 7"]  # fits


async def test_terminal_screen_redraws_without_changes():
    """A screen may show time (how old data is), so it's redrawn regularly."""
    frames = []
    display = TerminalDisplay(
        screen=lambda monitor, width, height: str(len(frames)), stream=io.StringIO()
    )
    display.refresh = 0.05
    display.render = lambda monitor: frames.append(1) or "frame"
    task = asyncio.create_task(display.run(make_monitor()))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(frames) >= 4  # nothing changed, yet it kept drawing


async def test_a_stalled_terminal_does_not_stall_the_monitor():
    """A terminal that stops reading (Ctrl+S, a stuck SSH link, a full pipe)
    holds up its own display, not the dashboard or the sources."""
    import threading

    reading = threading.Event()

    class StalledTerminal(io.StringIO):
        def write(self, text):
            reading.wait(5)  # blocks, like a write to a terminal that isn't reading
            return super().write(text)

    monitor = make_monitor()
    task = asyncio.create_task(TerminalDisplay(stream=StalledTerminal()).run(monitor))
    try:
        started = asyncio.get_running_loop().time()
        await asyncio.sleep(0.2)  # the display is stuck writing by now
        monitor.set("speed", 9)
        assert asyncio.get_running_loop().time() - started < 1  # the loop runs on
        assert monitor["speed"].text == "9"
    finally:
        reading.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_terminal_redraws_on_change_and_restores_screen():
    monitor = make_monitor()
    out = io.StringIO()
    task = asyncio.create_task(TerminalDisplay(fps=1000, stream=out).run(monitor))
    await asyncio.sleep(0.05)
    assert out.getvalue().startswith("\x1b[?1049h\x1b[?25l\x1b[H")
    frames = out.getvalue().count("\x1b[H")
    await asyncio.sleep(0.05)
    assert out.getvalue().count("\x1b[H") == frames  # idle: no redraw
    monitor.set("speed", 7)
    await asyncio.sleep(0.05)
    assert out.getvalue().count("\x1b[H") == frames + 1
    assert "Speed: 7" in out.getvalue()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    restored = out.getvalue().rsplit("\x1b[?25h\x1b[?1049l", 1)
    assert len(restored) == 2  # cursor shown, normal screen back
    assert restored[1].startswith("Speed: 7")  # then the final frame, kept in view


# -- web ------------------------------------------------------------------------


@pytest.fixture
async def client():
    monitor = make_monitor()
    dashboard = WebDashboard(fps=200, title="Line 3", stale_after=2.5)
    async with TestClient(TestServer(dashboard.app(monitor))) as client:
        client.monitor = monitor
        yield client


async def test_web_serves_page_and_assets(client):
    page = await client.get("/")
    assert page.status == 200
    assert "/_sightglass/sightglass.js" in await page.text()
    for asset in ["sightglass.js", "instruments.css", "fonts/DSEG14Modern-Regular.ttf"]:
        response = await client.get(f"/_sightglass/{asset}")
        assert response.status == 200, asset
        assert response.headers["Cache-Control"] == "no-cache"


async def test_web_sends_snapshot_then_only_changes(client):
    ws = await client.ws_connect("/ws")
    snapshot = await ws.receive_json(timeout=1)
    assert snapshot["type"] == "snapshot"
    assert (snapshot["title"], snapshot["staleAfter"]) == ("Line 3", 2.5)
    assert snapshot["values"]["machine"] == {"estop": False, "enabled": False}
    assert snapshot["ages"]["machine"] is None  # never updated
    assert [item.get("id", item.get("group")) for item in snapshot["layout"]] == [
        "speed",
        "X",
        "job",
        "machine",
    ]

    client.monitor.update({"speed": 3, "machine": 2})
    update = await ws.receive_json(timeout=1)
    assert update == {
        "type": "update",
        "values": {"speed": "3", "machine": {"estop": False, "enabled": True}},
        "fresh": [],
        "merged": 0,
    }
    client.monitor.update({"X.velocity": 12})
    update = await ws.receive_json(timeout=1)
    assert update["values"] == {"X.velocity": {"text": "12.00 mm/s", "ratio": 0.12}}
    await ws.close()


async def test_web_sends_an_unchanged_value_as_fresh_not_again(client):
    ws = await client.ws_connect("/ws")
    await ws.receive_json(timeout=1)
    client.monitor.update({"speed": 3, "machine": 2})
    update = await ws.receive_json(timeout=1)
    assert update["values"]["speed"] == "3" and update["fresh"] == []
    client.monitor.update({"speed": 3})  # arrives again, the same
    update = await ws.receive_json(timeout=1)
    assert update["values"] == {} and update["fresh"] == ["speed"]
    client.monitor.update({"speed": 4, "machine": 2})  # one changed, one not
    update = await ws.receive_json(timeout=1)
    assert update["values"] == {"speed": "4"} and update["fresh"] == ["machine"]
    client.monitor.update({"speed": 3})  # back to an earlier value: changed
    update = await ws.receive_json(timeout=1)
    assert update["values"] == {"speed": "3"} and update["fresh"] == []
    await ws.close()


async def test_web_counts_the_updates_it_folds_into_one_message(client):
    ws = await client.ws_connect("/ws")
    await ws.receive_json(timeout=1)
    for value in (1, 2, 3):  # three updates before the page's next message
        client.monitor.update({"speed": value})
    update = await ws.receive_json(timeout=1)
    assert update["values"]["speed"] == "3" and update["merged"] == 2
    client.monitor.update({"speed": 4})
    assert (await ws.receive_json(timeout=1))["merged"] == 2  # a running total
    await ws.close()


async def test_web_custom_page_and_static_dir(tmp_path):
    (tmp_path / "page.html").write_text("<p>custom</p>")
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "site.css").write_text("p{}")
    dashboard = WebDashboard(tmp_path / "page.html", static_dir=tmp_path / "static")
    async with TestClient(TestServer(dashboard.app(Monitor()))) as client:
        assert await (await client.get("/")).text() == "<p>custom</p>"
        assert (await client.get("/static/site.css")).status == 200


async def test_web_serves_its_themes():
    dashboard = WebDashboard(theme="terminal")
    async with TestClient(TestServer(dashboard.app(Monitor()))) as client:
        script = await client.get("/_sightglass/theme.js")
        assert script.status == 200
        assert script.content_type == "text/javascript"
        assert 'let theme = "terminal"' in await script.text()  # the default
        fonts = ["VT323", "Micro5", "Silkscreen"]
        for asset in ["terminal.css"] + [f"fonts/{f}-latin.woff2" for f in fonts]:
            assert (await client.get(f"/_sightglass/{asset}")).status == 200, asset


def test_web_rejects_unknown_themes():
    with pytest.raises(ValueError, match="classic or terminal, not 'neon'"):
        WebDashboard(theme="neon")


def test_web_rejects_missing_page(tmp_path):
    with pytest.raises(FileNotFoundError):
        WebDashboard(tmp_path / "nope.html")


async def test_web_resends_layout_when_elements_appear(client):
    ws = await client.ws_connect("/ws")
    await ws.receive_json(timeout=1)
    client.monitor.set("new.thing", 5)  # created on first use
    message = await ws.receive_json(timeout=1)
    assert message["type"] == "snapshot"
    assert message["layout"][-1] == {
        "group": "new",
        "elements": [
            {"id": "new.thing", "kind": "TextElement", "label": "thing", "units": ""}
        ],
    }
    assert message["values"]["new.thing"] == "5"
    await ws.close()


async def test_web_streams_every_signal_with_its_last_minute(client):
    client.monitor.update({"speed": 3})
    ws = await client.ws_connect("/ws/signals")
    snapshot = await ws.receive_json(timeout=1)
    assert snapshot["type"] == "snapshot"
    assert (snapshot["resolution"], snapshot["slots"]) == (0.5, 120)
    assert snapshot["from"] == snapshot["slot"] - 119
    speed = snapshot["signals"]["speed"]
    assert (speed["text"], speed["number"]) == ("3", 3)
    assert len(speed["trace"]) == 120
    assert speed["trace"][-1] == 3

    # Then what changed, with its slots since the previous message.
    client.monitor.update({"X.velocity": "12.5"})
    while not (update := await ws.receive_json(timeout=1))["signals"]:
        pass  # a new slot started first
    assert update["type"] == "update"
    assert list(update["signals"]) == ["X.velocity"]  # as sent, not "12.50 mm/s"
    velocity = update["signals"]["X.velocity"]
    assert (velocity["text"], velocity["number"]) == ("12.5", 12.5)
    assert len(velocity["trace"]) == update["slot"] - update["from"] + 1

    # Every slot, even with nothing new, so the page's charts move on.
    tick = await ws.receive_json(timeout=1)
    assert tick["signals"] == {}
    assert tick["from"] == update["slot"] < tick["slot"]
    await ws.close()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"speed": 4, "X": {"velocity": 50}}', {"speed": 4, "X.velocity": 50.0}),
        (b'[{"speed": 1}, {"speed": 2}]', {"speed": 2}),
        (b"speed=5 new=hello", {"speed": "5", "new": "hello"}),
        (b"speed 6\nlog motor 2 stalled\n", {"speed": "6", "log": "motor 2 stalled"}),
    ],
)
async def test_web_accepts_posted_updates(client, body, expected):
    response = await client.post("/update", data=body)
    assert response.status == 204
    for id, value in expected.items():
        assert client.monitor[id].value == value


@pytest.mark.parametrize("body", [b"", b"{nope", b"[1, 2]", b"hello"])
async def test_web_rejects_bad_posts_with_a_reason(client, body):
    response = await client.post("/update", data=body)
    assert response.status == 400
    assert (await response.text()).strip()


async def test_web_token_protects_posting():
    monitor = Monitor()
    dashboard = WebDashboard(token="s3cret")
    async with TestClient(TestServer(dashboard.app(monitor))) as client:
        assert (await client.post("/update", data=b"a=1")).status == 401
        wrong = {"Authorization": "Bearer nope"}
        assert (await client.post("/update", data=b"a=1", headers=wrong)).status == 401
        right = {"Authorization": "Bearer s3cret"}
        assert (await client.post("/update", data=b"a=1", headers=right)).status == 204
        assert (await client.get("/")).status == 200  # viewing stays open
    assert monitor["a"].value == "1"


def test_web_start_prints_its_address_and_explains_a_busy_port(capsys):
    first = Monitor().start(outputs=[WebDashboard(port=0)])
    try:
        port = int(capsys.readouterr().err.split(":")[-1].strip(" /\n"))
        assert port > 0
        with pytest.raises(OSError, match=f"port {port} is already in use"):
            Monitor().start(outputs=[WebDashboard(port=port)])
    finally:
        first.stop()
    Monitor().start(outputs=[WebDashboard(port=port, announce=False)]).stop()


async def test_a_program_that_exits_leaves_its_final_values_on_the_page():
    """start()'s dashboard stops with the program: open pages must get the last
    values sent just before exit, and be disconnected promptly."""
    import subprocess
    import sys
    import time

    import aiohttp

    script = (
        "import sys\n"
        "from sightglass import WebDashboard, start\n"
        "monitor = start(outputs=[WebDashboard(port=0)])\n"
        "sys.stdin.readline()  # wait for the test's page to connect\n"
        "for i in range(1, 1001):\n"
        "    monitor.set('n', i)\n"
    )  # ...and exit straight away
    program = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, stdin=subprocess.PIPE, stderr=subprocess.PIPE
    )
    url = (await program.stderr.readline()).decode().split()[1]
    last = None
    async with aiohttp.ClientSession() as session, session.ws_connect(f"{url}ws") as ws:
        await ws.receive_json(timeout=5)
        program.stdin.write(b"go\n")
        await program.stdin.drain()
        started = time.monotonic()
        async for message in ws:
            last = message.json()["values"].get("n", last)
    await program.communicate()
    assert program.returncode == 0
    assert last == "1000"
    assert time.monotonic() - started < 3  # the page doesn't hold up the exit


def test_terminal_labels_every_row_and_heads_blocks(monkeypatch):
    from sightglass import LogMonitor, Table

    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((80, 40)))
    monitor = Monitor()
    monitor.add(
        TextElement("temperature", label="Temperature", units="°C"),
        Table("error", label="Following error", rows=["X"], columns=["now"]),
        LogMonitor("log", label="Log", lines=1),
    )
    monitor.update({"temperature": 21.5, "error.X.now": 1, "log": "hello"})
    frame = TerminalDisplay().render(monitor).split("\n")
    assert frame[0] == "Temperature  21.5 °C"
    assert frame[1] == "\x1b[1mFollowing error\x1b[0m"
    assert frame[2].startswith("┌")
    assert frame[-2] == "\x1b[1mLog\x1b[0m"
    assert frame[-1].rstrip() == "hello"


async def test_web_returns_current_values_as_json(client):
    client.monitor.update({"speed": 3, "X.velocity": 12})
    response = await client.get("/values")
    assert response.status == 200
    values = await response.json()
    assert values["speed"] == "3"
    assert values["X.velocity"] == {"text": "12.00 mm/s", "ratio": 0.12}


async def test_values_put_units_in_the_text_of_every_element(client):
    client.monitor.add(
        TextElement("uptime", units="s"),
        Sparkline("cpu", units="%"),
        RangeBar("temp", units="C"),
        ProgressBar("done"),
    )
    client.monitor.update({"uptime": 7, "cpu": 8.8, "temp": 50, "done": 5})
    values = await (await client.get("/values")).json()
    assert values["uptime"] == "7 s"
    assert values["cpu"]["text"] == "8.8 %"
    assert values["temp"]["text"] == "50.00 C"
    assert values["done"]["text"].endswith("%")


@pytest.mark.parametrize("seconds", [0, -1, float("nan"), float("inf")])
def test_stale_after_must_be_a_positive_number(seconds):
    with pytest.raises(ValueError, match="stale_after must be a positive number"):
        WebDashboard(stale_after=seconds)


async def test_a_new_sparkline_point_reaches_pages_alone(client):
    client.monitor.add(Sparkline("rate", points=300))
    client.monitor.update(*({"rate": v} for v in range(300)))
    ws = await client.ws_connect("/ws")
    snapshot = await ws.receive_json(timeout=1)
    assert snapshot["values"]["rate"]["values"] == list(range(300))  # whole
    client.monitor.set("rate", 7)
    update = await ws.receive_json(timeout=1)
    assert update["values"]["rate"] == {"text": "7", "values": [7], "drop": 0}


async def test_values_are_strict_json_after_a_number_that_is_not_finite(client):
    client.monitor.add(Sparkline("rate"))
    response = await client.post(
        "/update", data='{"rate": NaN, "job": Infinity, "X.velocity": -Infinity}'
    )
    assert response.status == 204

    def refuse(constant):
        raise AssertionError(f"{constant} is not JSON")

    values = json.loads(
        await (await client.get("/values")).text(), parse_constant=refuse
    )
    assert values["rate"]["text"] == values["job"]["text"] == "-"
    ws = await client.ws_connect("/ws")
    snapshot = json.loads((await ws.receive(timeout=1)).data, parse_constant=refuse)
    assert snapshot["values"]["X.velocity"] == {"text": "- mm/s", "ratio": None}
    await ws.close()


def test_open_browser_opens_the_dashboard_once_it_is_up(monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    monkeypatch.setattr("sightglass.web._has_display", lambda: True)
    web = WebDashboard(port=0, announce=False, open_browser=True)
    monitor = Monitor().start(outputs=[web])
    monitor.stop()
    assert opened == [web.url]


@pytest.mark.parametrize(
    ("platform", "env", "expected"),
    [
        ("darwin", {}, True),
        ("win32", {}, True),
        ("linux", {}, False),  # e.g. over SSH: don't start a text browser
        ("linux", {"DISPLAY": ":0"}, True),
        ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, True),
    ],
)
def test_browser_is_only_opened_with_a_display(monkeypatch, platform, env, expected):
    from sightglass.web import _has_display

    monkeypatch.setattr("sys.platform", platform)
    for name in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert _has_display() is expected


@pytest.mark.parametrize(
    ("token", "failure", "status", "reason"),
    [
        (None, None, 403, "only accepted from programs with the dashboard's token"),
        ("s3cret", None, 204, ""),
        ("s3cret", PermissionError("writes are off"), 403, "writes are off"),
        ("s3cret", ValueError("doesn't fit INT"), 400, "doesn't fit INT"),
        # 4xx, not 5xx: Client retries 5xx, and a write must not arrive late
        ("s3cret", RuntimeError("the PLC refused it"), 409, "the PLC refused it"),
    ],
)
async def test_web_posts_device_values_with_the_token_only(
    monkeypatch, token, failure, status, reason
):
    monkeypatch.setenv(WRITES_ENV, "1")
    monitor, device = Monitor(), Device(failure)
    task = asyncio.create_task(monitor.run(sources=[device]))
    await until(lambda: monitor.claims("dev.x"))
    dashboard = WebDashboard(token=token)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with TestClient(TestServer(dashboard.app(monitor))) as client:
            body = b"dev.setpoint=5 note=hi"
            response = await client.post("/update", data=body, headers=headers)
            assert response.status == status
            assert reason in await response.text()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert device.written == ([{"dev.setpoint": "5"}] if status == 204 else [])
    # Without a token nothing in the request is applied; otherwise the
    # values to show are, whatever happened to the device's.
    assert ("note" in monitor) == (token is not None)


async def test_the_signals_stream_says_whether_to_show_figures():
    for debug in (False, True):
        dashboard = WebDashboard(debug=debug)
        async with TestClient(TestServer(dashboard.app(Monitor()))) as client:
            ws = await client.ws_connect("/ws/signals")
            snapshot = await ws.receive_json(timeout=1)
            assert snapshot["debug"] is debug
            await ws.close()


def test_terminal_generic_layout_never_scrolls(monkeypatch):
    """Declared elements come first; what doesn't fit is counted, not scrolled."""
    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((80, 24)))
    monitor = make_monitor()
    monitor.update({"speed": 5, "X.velocity": 50, "job": 25})
    for n in range(30):
        monitor.set(f"res.app.workers.worker-{n}", n)
    frame = TerminalDisplay().render(monitor).split("\n")
    assert len(frame) == 24
    assert frame[0] == "Speed: 5"
    assert any("velocity" in line for line in frame)
    assert re.fullmatch(r"\+ \d+ more ids", frame[-1])
    shown = sum("worker-" in line for line in frame)
    assert shown + int(frame[-1].split()[1]) >= 30


def test_terminal_group_of_multiline_elements_is_cut_to_the_screen(monkeypatch):
    """A group cut partway counts its elements' lines, not the elements."""
    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((80, 24)))
    monitor = Monitor()
    monitor.add_group("logs", [LogMonitor(f"log{n}", lines=5) for n in range(6)])
    for n in range(6):
        for line in range(5):
            monitor.set(f"logs.log{n}", f"entry {line}")
    frame = TerminalDisplay().render(monitor).split("\n")
    assert len(frame) <= 24
    assert re.fullmatch(r"\+ \d+ more ids?", frame[-1])


def test_terminal_log_is_not_padded(monkeypatch):
    monkeypatch.setattr("shutil.get_terminal_size", lambda: os.terminal_size((80, 24)))
    monitor = Monitor()
    monitor.add(LogMonitor("events", lines=10))
    monitor.set("events", "one")
    assert TerminalDisplay().render(monitor).count("\n") == 1  # heading + entry


@pytest.mark.parametrize("body", [b'{"": 5}', b'{"x.": 5, "ok": 1}'])
async def test_web_post_of_an_empty_id_part_is_not_a_server_error(client, body):
    response = await client.post("/update", data=body)
    assert response.status == 204
    assert client.monitor.rejected >= 1
