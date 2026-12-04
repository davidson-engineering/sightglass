"""The HTTP client against a real dashboard."""

import socket
import subprocess
import sys
import time

import pytest

from sightglass import LogMonitor, Monitor, WebDashboard
from sightglass.client import Client, send


@pytest.fixture
def dashboard():
    web = WebDashboard(port=0, announce=False, token=None)
    monitor = Monitor().start(outputs=[web])
    monitor.url = web.url
    yield monitor
    monitor.stop()


def wait_for(condition, within=3.0):
    deadline = time.monotonic() + within
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.01)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_client_sends_in_order(dashboard):
    dashboard.add(LogMonitor("log", lines=100))  # from this (non-loop) thread
    with Client(dashboard.url) as client:
        for i in range(50):
            client.set("log", f"line {i}")
        client.update({"progress": 50, "status": "done"})
        assert client.flush()
    wait_for(lambda: "status" in dashboard)
    assert list(dashboard["log"].entries) == [f"line {i}" for i in range(50)]
    assert dashboard["progress"].value == 50


def test_send_once(dashboard):
    send({"job": {"state": "done"}}, dashboard.url)
    wait_for(lambda: "job.state" in dashboard)
    assert dashboard["job.state"].value == "done"


def test_send_explains_an_unreachable_dashboard():
    with pytest.raises(ConnectionError, match="can't send to the dashboard at"):
        send({"a": 1}, f"http://127.0.0.1:{free_port()}", timeout=1)


def test_client_keeps_updates_until_the_dashboard_starts():
    port = free_port()
    client = Client(f"http://127.0.0.1:{port}", interval=0.01)
    client.set("status", "queued before the dashboard existed")
    assert not client.flush(timeout=0.3)  # nothing listening yet
    monitor = Monitor().start(outputs=[WebDashboard(port=port, announce=False)])
    try:
        assert client.flush(timeout=5)
        wait_for(lambda: "status" in monitor)
        assert monitor["status"].value == "queued before the dashboard existed"
    finally:
        client.close(timeout=0)
        monitor.stop()


def test_client_drops_updates_the_dashboard_rejects(caplog):
    web = WebDashboard(port=0, announce=False, token="right")
    monitor = Monitor().start(outputs=[web])
    try:
        with Client(web.url, token="wrong") as client:
            client.set("a", 1)
            assert client.flush()  # rejected, not retried forever
        assert "rejected 1 update(s): HTTP 401" in caplog.text
        with Client(web.url, token="right") as client:
            client.set("a", 2)
            assert client.flush()
        wait_for(lambda: "a" in monitor)
    finally:
        monitor.stop()


def test_short_script_delivers_on_exit(dashboard):
    """The ZeroMQ PUB/SUB route lost these messages entirely."""
    script = (
        "from sightglass.client import Client\n"
        f"Client({dashboard.url!r}).set('status', 'quick script ran')\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True, timeout=20)
    wait_for(lambda: "status" in dashboard)
    assert dashboard["status"].value == "quick script ran"


def test_client_needs_no_optional_dependencies():
    script = (
        "import sys\n"
        "import sightglass.client\n"
        "loaded = {'aiohttp', 'zmq', 'serial', 'pyads'} & set(sys.modules)\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True, timeout=20)


def test_a_backlog_over_a_request_reaches_a_dashboard_that_comes_back(caplog):
    """More than the dashboard takes in one request (1 MiB) piles up while
    it is down; it all arrives once it starts, none of it refused."""
    port = free_port()
    client = Client(f"http://127.0.0.1:{port}", interval=0.01)
    for i in range(6000):
        client.set(f"log{i % 50}", f"line {i} " + "x" * 200)  # about 1.4 MB
    client.set("last", "done")
    assert not client.flush(timeout=0.3)
    monitor = Monitor().start(outputs=[WebDashboard(port=port, announce=False)])
    try:
        assert client.flush(timeout=10)
        wait_for(lambda: "last" in monitor)
        assert monitor["last"].value == "done"
        assert monitor["log49"].value.startswith("line 5999 ")
        assert "rejected" not in caplog.text
    finally:
        client.close(timeout=0)
        monitor.stop()


class FakeDashboard:
    """Stands in for client._post: records what arrives, in order."""

    def __init__(self, refuse_over: int | None = None):
        import threading

        self.arrived: list[dict] = []
        self.refuse_over = refuse_over
        self.hold = threading.Event()
        self.hold.set()
        self.holding = threading.Event()

    def __call__(self, url, payload, token, timeout):
        import json

        from sightglass.client import HTTPFailure

        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        if not self.hold.is_set():
            self.holding.set()
            self.hold.wait(5)
        if self.refuse_over is not None and len(body) > self.refuse_over:
            raise HTTPFailure(413, "Maximum request body size exceeded.")
        self.arrived.extend(json.loads(body))


def test_updates_queued_during_a_slow_post_are_lost_only_as_counted(
    monkeypatch, caplog
):
    dashboard = FakeDashboard()
    monkeypatch.setattr("sightglass.client._post", dashboard)
    dashboard.hold.clear()  # the first post waits
    client = Client("http://dashboard.invalid", max_pending=10, interval=0.01)
    client.set("n", 0)
    assert dashboard.holding.wait(5)
    for n in range(1, 40):  # far past max_pending while that post is out
        client.set("n", n)
    dashboard.hold.set()
    assert client.flush(timeout=5)
    sent = [update["n"] for update in dashboard.arrived]
    assert sent == sorted(set(sent))  # in order, none twice
    assert sent[0] == 0 and sent[-1] == 39  # the oldest out, the newest kept
    dropped = 40 - len(sent)
    assert f"Dropped {dropped} update(s)" in caplog.text
    client.close(timeout=0)


def test_a_post_refused_as_too_large_is_split_not_dropped(monkeypatch, caplog):
    dashboard = FakeDashboard(refuse_over=300)
    monkeypatch.setattr("sightglass.client._post", dashboard)
    client = Client("http://dashboard.invalid", interval=0.01)
    client._condition.acquire()  # queue them all before the first post
    try:
        client._pending.extend({"n": n} for n in range(100))
        client._pending.append({"huge": "x" * 400})  # too large even alone
        client._pending.append({"n": 100})
    finally:
        client._condition.notify_all()
        client._condition.release()
    assert client.flush(timeout=5)
    assert dashboard.arrived == [{"n": n} for n in range(101)]
    assert "rejected 1 update" in caplog.text
    client.close(timeout=0)


@pytest.mark.parametrize("url", ["localhost:8080", "ftp://x", "http://", "htp://host"])
def test_a_url_that_cant_work_is_refused_at_once(url):
    with pytest.raises(ValueError, match=f"not '{url}'"):
        Client(url)
    with pytest.raises(ValueError, match=f"not '{url}'"):
        send({}, url)


@pytest.mark.parametrize(
    ("url", "update"),
    [
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080/update"),
        ("https://host/", "https://host/update"),
        ("HTTPS://host/update", "HTTPS://host/update"),
    ],
)
def test_http_and_https_urls_are_taken(url, update):
    client = Client(url)
    try:
        assert client.url == update
    finally:
        client.close()


def test_client_warns_in_each_outage_and_counts_what_it_dropped(caplog):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    client = Client(url, max_pending=5, interval=0.01, exit_timeout=0.1)
    monitor = None
    try:
        for _outage in range(2):
            caplog.clear()
            for i in range(40):
                client.set("x", i)
            assert caplog.text.count("dropping the oldest updates beyond 5") == 1
            monitor = Monitor().start(outputs=[WebDashboard(port=port, announce=False)])
            assert client.flush(timeout=5)
            assert "update(s) for the dashboard" in caplog.text
            monitor.stop()
            monitor = None
    finally:
        if monitor:
            monitor.stop()
        client.close(timeout=0)


def test_close_reports_updates_it_could_not_deliver(caplog):
    client = Client(f"http://127.0.0.1:{free_port()}", max_pending=5, exit_timeout=0.1)
    for i in range(40):
        client.set("x", i)
    client.close()
    assert "Closing with 5 update(s) unsent" in caplog.text
    assert "35 dropped" in caplog.text
