"""The sightglass command, run the way a user would."""

import asyncio
import contextlib
import io
import json
import re
import subprocess
import sys
import time
import urllib.request

import aiohttp
import pytest

from sightglass import (
    BinaryFrameDecoder,
    CsvDecoder,
    SerialSource,
    StdinSource,
    TerminalDisplay,
    WebDashboard,
    ZmqSource,
)
from sightglass.cli import build, parser
from sightglass.monitor import MAX_ELEMENTS

from .conftest import run_cli, stop

# AdsSource checks these, and loading it loads pyads, which on Windows needs
# TwinCAT's ADS router: without one, that is the error the command prints.
NEEDS_PYADS = pytest.mark.skipif(
    sys.platform == "win32", reason="pyads needs TwinCAT's ADS router on Windows"
)


def args(*argv):
    return parser().parse_args(argv)


class Terminal(io.StringIO):
    """stdin when nothing is piped in."""

    def isatty(self):
        return True


def test_build_serial_csv(monkeypatch):
    monkeypatch.setattr("sys.stdin", Terminal())
    _, sources, outputs = build(
        args("--serial", "auto", "--csv", "a, b", "--port", "9")
    )
    (serial,) = sources
    assert isinstance(serial, SerialSource) and serial.decoder.fields == ["a", "b"]
    (web,) = outputs
    assert isinstance(web, WebDashboard) and web.port == 9


def test_build_zmq_pull_and_terminal(monkeypatch):
    monkeypatch.setattr("sys.stdin", Terminal())
    _, sources, outputs = build(args("--zmq", "tcp://*:5557", "--pull", "--terminal"))
    (zmq_source,) = sources
    assert isinstance(zmq_source, ZmqSource)
    assert (zmq_source.pattern, zmq_source.bind) == ("pull", True)
    assert isinstance(outputs[0], TerminalDisplay)


def test_zmq_messages_take_the_same_decoders_as_serial(monkeypatch):
    monkeypatch.setattr("sys.stdin", Terminal())
    _, (zmq_source,), _ = build(args("--zmq", "tcp://x:1", "--csv", "a,b"))
    assert isinstance(zmq_source.decoder, CsvDecoder)
    assert zmq_source.decoder.fields == ["a", "b"]
    _, (zmq_source,), _ = build(args("--zmq", "tcp://x:1", "--binary", "1=X"))
    assert isinstance(zmq_source.decoder, BinaryFrameDecoder)


def test_theme_option_reaches_both_kinds_of_page(monkeypatch):
    monkeypatch.setattr("sys.stdin", Terminal())
    _, _, (web,) = build(args("--theme", "terminal"))
    assert web.theme == "terminal"

    from sightglass.cli import main

    launched = {}
    monkeypatch.setattr("sightglass.launch.run", lambda **kw: launched.update(kw))
    assert main(["--demo", "launch", "--theme", "terminal"]) == 0
    assert launched["theme"] == "terminal"


def test_max_elements_lets_a_big_plc_show_every_variable(monkeypatch):
    monkeypatch.setattr("sys.stdin", Terminal())
    monitor, _, _ = build(args("--max-elements", "5000", "--history", "60"))
    assert monitor.max_elements == 5000
    monitor.update({f"GVL.f{i}": i for i in range(3000)})
    assert len(monitor.signals) == 3000
    assert build(args())[0].max_elements == MAX_ELEMENTS  # the default


def test_ads_names_split_on_commas_outside_array_indexes():
    from sightglass.cli import split_names

    assert split_names("MAIN.*, GVL.a[1,2],GVL.b") == ["MAIN.*", "GVL.a[1,2]", "GVL.b"]


def test_build_reads_piped_stdin(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("a=1\n"))  # a pipe
    _, sources, _ = build(args())
    assert isinstance(sources[0], StdinSource)


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--csv", "a,b"], "--csv, --json and --binary describe a --serial or --zmq"),
        (
            ["--serial", "auto", "--zmq", "tcp://x:1", "--json"],
            "--json describes one device; with --serial and --zmq use --config",
        ),
        (["--pull"], "--pull goes with --zmq"),
        (["--serial", "auto", "--binary", "X=1"], "BYTE=NAME"),
        (["--demo", "launch", "--title", "X"], "its own page and data; drop --title"),
        (["--demo", "launch", "--history", "60"], "drop --history"),
        (["--demo", "plot", "--terminal"], "--demo plot has its own page and data"),
        (["--demo", "plot", "--serial", "auto"], "drop --serial"),
        (["--demo", "load", "--terminal"], "--demo load has its own page and data"),
        (["--history", "0"], "seconds must be a positive number"),
        (["--serial", "auto", "--binary", "300=X"], "--binary 300=X: byte 300"),
        (["--serial", "auto", "--binary", "1="], "--binary 1=: byte 1 has no name"),
        (["--serial", "auto", "--csv", "a,,b"], "--csv a,,b: field 2 has no name"),
        (["--serial", "auto", "--csv", ","], "--csv ,: field 1 has no name"),
        (["--stale-after", "-1"], "--stale-after must be a positive number"),
        (["--stale-after", "0"], "--stale-after must be a positive number"),
        (["--max-elements", "0"], "--max-elements must be at least 1"),
        (["--vars", "MAIN.*"], "--vars and --allow-writes go with --ads"),
        pytest.param(
            ["--ads", "5.1.2.3.1.1"],
            "--ads needs --vars naming what to show",
            marks=NEEDS_PYADS,
        ),
        pytest.param(
            ["--ads", "5.1.2.3.1.1", "--vars", "MAIN.*", "--allow-writes"],
            "--allow-writes needs an interface file",
            marks=NEEDS_PYADS,
        ),
        (["--ads", "plc.toml", "--allow-writes"], "--allow-writes needs --token"),
    ],
)
def test_bad_combinations_are_explained(argv, message, capsys):
    from sightglass.cli import main

    assert main([*argv, "--port", "0"]) == 1
    assert message in capsys.readouterr().err


async def snapshot(url):
    async with aiohttp.ClientSession() as session, session.ws_connect(f"{url}ws") as ws:
        return (await ws.receive_json(timeout=5))["values"]


def test_pipe_a_programs_output():
    process, url = run_cli(stdin=subprocess.PIPE)
    try:
        process.stdin.write("starting up\n")  # ordinary output: printed as-is
        process.stdin.write("progress=5 status=running\n")
        process.stdin.write('{"job": {"items": 12}}\n')
        process.stdin.close()  # the program ends; the dashboard stays up
        time.sleep(0.5)
        values = asyncio.run(snapshot(url))
        assert values == {"progress": "5", "status": "running", "job.items": "12"}
    finally:
        out, err = stop(process)
    assert out == "starting up\n"
    assert "input ended; still showing the last values" in err


def test_post_with_curl_like_request():
    process, url = run_cli()
    try:
        request = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "-d", "temperature=21.5", f"{url}update"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        if request.returncode != 0:
            pytest.skip("curl not available")
        assert request.stdout == "204"
        assert asyncio.run(snapshot(url)) == {"temperature": "21.5"}
    finally:
        stop(process)


def test_history_keeps_the_last_minutes_for_plots():
    process, url = run_cli("--history", "60")
    try:
        for speed in (1, 5, 3):
            data = f"speed={speed}".encode()
            with urllib.request.urlopen(f"{url}update", data=data) as response:
                assert response.status == 204
        with urllib.request.urlopen(f"{url}history?id=speed&seconds=5") as response:
            result = json.load(response)
        trace = [p for p in result["signals"]["speed"] if p is not None]
        numbers = [n for p in trace for n in (p if isinstance(p, list) else [p])]
        assert (min(numbers), max(numbers)) == (1, 5)
        last = trace[-1] if isinstance(trace[-1], list) else [trace[-1]] * 2
        assert last[0] <= 3 <= last[1]  # held since it arrived
    finally:
        stop(process)


def test_demo():
    process, url = run_cli("--demo")
    try:
        time.sleep(0.3)
        values = asyncio.run(snapshot(url))
        assert {"job.progress", "job.rate", "X.velocity", "machine", "error"} <= set(
            values
        )
        assert values["job.rate"]["values"]  # the chart has history
    finally:
        stop(process)


def test_demo_launch():
    """The showcase: its page, and values from all three of its programs."""
    process, url = run_cli("--demo", "launch")
    try:
        with urllib.request.urlopen(url) as page:
            assert "Aries II" in page.read().decode()
        deadline = time.monotonic() + 20  # the feeders are separate processes
        while time.monotonic() < deadline:
            values = asyncio.run(snapshot(url))
            if values["clock.time"] and values["weather.wind"]["values"]:
                break
            time.sleep(0.2)
        assert re.fullmatch(r"\d\d:\d\d:\d\d", values["clock.time"])  # ground
        assert values["weather.wind"]["values"]  # the weather mast
        assert int(values["frame"]) > 0  # the vehicle
    finally:
        # Stopped abruptly: the feeders notice and exit too, or this would
        # wait for them on the pipes they share.
        _, err = stop(process)
    assert "Ground systems (process" in err


TERMINAL = {"COLUMNS": "120", "LINES": "36", "PYTHONIOENCODING": "utf-8"}


def test_demo_launch_in_the_terminal(tmp_path):
    """--terminal draws the launch screen, and all three feeds report."""
    with open(tmp_path / "screen", "w", encoding="utf-8") as screen:  # keeps up
        process, url = run_cli(
            "--demo", "launch", "--terminal", stdout=screen, cwd=tmp_path, env=TERMINAL
        )
        try:
            # Stop it once its feeder processes report: killed while they are
            # still starting, Windows children fail to attach to it.
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with urllib.request.urlopen(f"{url}values", timeout=5) as response:
                    values = json.load(response)
                if values["clock.time"] and values["weather.wind"]["values"]:
                    break
                time.sleep(0.2)
        finally:
            _, err = stop(process)
    log = tmp_path / "sightglass.log"
    logged = log.read_text() if log.exists() else "(no log)"
    report = f"values: {values}\nstderr: {err}\nlog: {logged}"
    assert values["clock.time"], report  # ground systems, from another process
    assert values["weather.wind"]["values"], report  # the weather mast, likewise
    out = (tmp_path / "screen").read_text(encoding="utf-8", errors="replace")
    assert out.startswith("\x1b[?1049h")  # the terminal's alternate screen
    for shown in ["Launch control", "Flight dynamics", "Go/no-go poll", "Events"]:
        assert shown in out
    assert "Traceback" not in err


def test_a_stalled_terminal_still_serves_the_page(tmp_path):
    """Nothing reads this terminal, so its pipe fills and the display stalls,
    as Ctrl+S would; the web page and the values must still be served."""
    process, url = run_cli("--demo", "launch", "--terminal", cwd=tmp_path, env=TERMINAL)
    try:
        time.sleep(2)  # long enough to fill any pipe
        with urllib.request.urlopen(url, timeout=5) as page:
            assert "Aries II" in page.read().decode()
        frames = []
        for _ in range(2):
            with urllib.request.urlopen(f"{url}values", timeout=5) as response:
                frames.append(int(json.load(response)["frame"]))
            time.sleep(0.5)
        assert frames[1] > frames[0]  # the vehicle's telemetry keeps arriving
    finally:
        stop(process)


def test_version():
    result = subprocess.run(
        [sys.executable, "-m", "sightglass", "--version"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert result.stdout.startswith("sightglass 0.")


def test_busy_port_is_explained_for_the_command_line():
    process, url = run_cli()
    try:
        port = int(url.rsplit(":", 1)[1].strip("/"))
        result = subprocess.run(
            [sys.executable, "-m", "sightglass", "--port", str(port)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    finally:
        stop(process)
    assert result.returncode == 1
    assert result.stderr == (
        f"sightglass: error: port {port} is already in use (is another dashboard "
        f"running?); choose a different port, e.g. --port {port + 1}\n"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="pyads needs TwinCAT on Windows")
def test_busy_port_is_explained_for_the_load_demo_too():
    """python -m sightglass.load says what sightglass does, port hint included."""
    process, url = run_cli()
    try:
        port = int(url.rsplit(":", 1)[1].strip("/"))
        result = subprocess.run(
            [sys.executable, "-m", "sightglass.load", "--port", str(port)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        stop(process)
    assert result.returncode == 1
    assert result.stderr == (
        f"sightglass: error: port {port} is already in use (is another dashboard "
        f"running?); choose a different port, e.g. --port {port + 1}\n"
    )


def test_no_input_note_when_stdin_is_empty():
    process, _ = run_cli()  # stdin is /dev/null, as under nohup or a service
    time.sleep(0.3)
    _, err = stop(process)
    assert "input ended" not in err


def _fake_endpoint(body: bytes):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/metrics"


def _list(*argv):
    return subprocess.run(
        [sys.executable, "-m", "sightglass", *argv],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_list_prints_the_ids_a_rest_endpoint_makes():
    body = b'{"host": {"memory": {"percent": 41.5}}, "load": [0.5, 0.7], "ok": true}'
    server, url = _fake_endpoint(body)
    try:
        done = _list("--rest", url, "--list")
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        "metrics.host.memory.percent = 41.5",
        "metrics.load.0 = 0.5",
        "metrics.load.1 = 0.7",
        "metrics.ok = True",
    ]


def test_list_reads_the_sources_of_a_config_file(tmp_path):
    server, url = _fake_endpoint(b'{"workers": {"worker-1": {"rss_mb": 12}}}')
    config = tmp_path / "dashboard.toml"
    config.write_text(
        f'[[source]]\ntype = "rest"\nurl = "{url}"\nprefix = "svc"\n'
        '[[panel]]\ntype = "value"\nid = "svc.x"\n'
    )
    try:
        done = _list("--config", str(config), "--list")
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["svc.workers.worker-1.rss_mb = 12"]


def test_list_of_an_unreachable_url_is_one_line_and_fails():
    server, url = _fake_endpoint(b"{}")
    server.shutdown()
    server.server_close()  # the port is now closed
    done = _list("--rest", url, "--list")
    assert done.returncode == 1
    assert done.stdout == ""
    assert done.stderr.startswith("sightglass: error: ")
    assert url in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1


def test_list_without_a_source_is_explained():
    done = _list("--list")
    assert done.returncode == 1
    assert "--list needs a source" in done.stderr


def test_pipe_survives_an_empty_id():
    process, url = run_cli(stdin=subprocess.PIPE)
    try:
        process.stdin.write("a=1\n")
        process.stdin.write('{"": 5}\n')
        process.stdin.write("b=2\n")
        process.stdin.close()
        time.sleep(0.5)
        values = asyncio.run(snapshot(url))
        assert values == {"a": "1", "b": "2"}
    finally:
        stop(process)


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("nope.toml", "No such file or directory"),
        # Windows refuses to open a directory as a file with "Permission denied".
        (".", "Permission denied" if sys.platform == "win32" else "Is a directory"),
    ],
)
def test_a_config_file_that_cant_be_read_is_named(tmp_path, path, reason, capsys):
    from sightglass.cli import main

    with contextlib.chdir(tmp_path):
        assert main(["--config", path, "--port", "0"]) == 1
    error = capsys.readouterr().err
    assert error == f"sightglass: error: can't read {path}: {reason}\n"


@pytest.mark.parametrize("port", ["70000", "-1"])
@pytest.mark.parametrize("mode", [[], ["--config", "CONFIG"], ["--demo", "launch"]])
def test_a_port_out_of_range_is_one_line(tmp_path, port, mode):
    config = tmp_path / "dashboard.toml"
    config.write_text('[[panel]]\ntype = "value"\nid = "x"\n')
    argv = [str(config) if arg == "CONFIG" else arg for arg in mode]
    done = subprocess.run(
        [sys.executable, "-m", "sightglass", *argv, f"--port={port}"],
        capture_output=True, text=True, timeout=30, cwd=tmp_path,
    )  # fmt: skip
    assert done.returncode == 1
    assert done.stderr == "sightglass: error: --port must be from 0 to 65535\n"


@pytest.mark.parametrize("port", [70000, -1])
def test_a_dashboard_refuses_a_port_out_of_range(port):
    from sightglass import WebDashboard

    with pytest.raises(ValueError, match=f"port must be from 0 to 65535, not {port}"):
        WebDashboard(port=port)


def test_history_and_max_elements_are_given_to_the_monitor_when_made():
    monitor, _, _ = build(args("--max-elements", "7", "--history", "60"))
    assert monitor.max_elements == 7
    assert monitor.history is not None and monitor.history.seconds == 60


def test_list_ids_reports_a_source_error_as_one_line():
    import sightglass
    from sightglass import cli

    class Broken:
        async def updates(self):
            raise sightglass.SourceError("no luck")
            yield []

    with pytest.raises(ValueError, match="no luck"):
        cli.list_ids([Broken()])


def test_list_ids_asks_a_listable_source_for_its_snapshot():
    from sightglass import cli

    class Plain:
        async def snapshot(self):
            return {"x": 1}

        async def updates(self):
            raise AssertionError("snapshot should be used")
            yield []

    assert cli.list_ids([Plain()]) == {"x": 1}
