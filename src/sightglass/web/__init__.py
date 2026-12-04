"""Web dashboard (requires ``aiohttp``).

The server pushes values to the browser over a WebSocket: a full snapshot on
connect (and again whenever elements are added), then only the elements that
changed, at most ``fps`` times a second. The bundled ``sightglass.js`` writes
each value into every page element whose ``data-bind`` attribute names it, so
a dashboard is plain HTML::

    <span data-bind="position_x"></span>
    <div class="led" data-bind="machine_status.estop" data-mode="state"></div>

Without a page of your own, a generic page listing every element is served.

Any program can also push values with an HTTP POST to ``/update``, and read
the current values from ``/values``::

    curl -d '{"temperature": 21.5}' http://127.0.0.1:8080/update
    curl -d 'progress=5 status=running' http://127.0.0.1:8080/update
    curl http://127.0.0.1:8080/values

A monitor with ``history`` also answers ``GET /history``: the last minutes
of any ids, reduced to about one point per pixel of a plot::

    curl 'http://127.0.0.1:8080/history?id=MAIN.fTemp&id=MAIN.fFlow&seconds=60'

Every page that loads ``sightglass.js`` also has a signals view (the ` key):
every value sent, by id, with a chart of its last minute, streamed over a
second WebSocket (``/ws/signals``) only while the signals view is open.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import hmac
import json
import logging
import math
import os
import sys
import time
import webbrowser
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import monotonic, perf_counter
from typing import Any

from aiohttp import WSCloseCode, WSMsgType, web

from ..decoders import DecodeError, KeyValueDecoder, flatten
from ..elements import Sparkline
from ..monitor import THEMES, TITLE, Monitor, WriteError
from ..signals import RESOLUTION, slot_at

logger = logging.getLogger(__name__)

ASSETS = Path(__file__).parent / "static"
MONITOR_KEY = web.AppKey("monitor", Monitor)
HISTORY_POINTS = 600
"""Points per id from ``GET /history`` unless it asks for a number."""
HISTORY_MAX_POINTS = 10_000
HISTORY_MAX_IDS = 10_000
HISTORY_POINT_BUDGET = 1_000_000
"""Points in one answer at most, all ids together: with many ids, each gets
fewer (5000 ids, 200 each), so a page can load the answer."""
HISTORY_SLICE = 0.002
"""Seconds of reducing ids between handing the event loop back."""
dumps = functools.partial(json.dumps, allow_nan=False)
"""What pages are sent: JSON has no NaN or infinity. Elements show those as
no value; this makes any other way one could get out fail in tests, not in
a page that drops the message."""

# /_sightglass/theme.js, loaded in a page's <head>: applies the viewer's
# theme before anything is drawn (no flash of the other one).
THEME_SCRIPT = """\
// The viewer's theme: their choice in this browser, or the dashboard's default.
(() => {
  const root = document.documentElement;
  let theme = %s;
  let crt = "on";
  try {
    const chosen = localStorage.getItem("sightglass.theme");
    if (%s.includes(chosen)) theme = chosen;
    if (localStorage.getItem("sightglass.crt") === "off") crt = "off";
  } catch {}  // storage blocked: the default it is
  root.dataset.theme = theme;
  root.dataset.crt = crt;
})();
"""


class WebDashboard:
    """Serves a dashboard page, streams the monitor's values to it, accepts
    updates posted to ``/update`` and returns the current values from
    ``/values`` (JSON).

    Args:
        page: your dashboard HTML file; a generic page is used if omitted.
        html: the page's HTML itself, instead of a file (for a page that is
            generated, like the one ``sightglass --config`` builds).
        static_dir: served at ``/static/`` (your CSS, images, ...).
        host: interface to listen on. The default only accepts local
            connections; use ``"0.0.0.0"`` to allow other machines (who can
            then see the values, and post updates unless ``token`` is set).
        port: TCP port; 0 picks a free one (see :attr:`url` once started).
        title: heading of the generic page.
        token: if set, posting to ``/update`` requires the header
            ``Authorization: Bearer <token>``. Values for a device (ids a
            source writes, see :class:`~sightglass.monitor.Source`) are only
            accepted over HTTP with a token.
        theme: the pages' theme unless a viewer picks another: "classic" or
            "terminal" (a phosphor-green terminal, with optional CRT effects).
        stale_after: seconds without new data after which the page dims its
            values, for sources expected to update continuously.
        fps: maximum pushes per second to each browser.
        debug: show, in the signals view, figures on whether the dashboard and
            the page keep up (polls a second, frames a second, waits). Off by
            default: measuring costs the page a little.
        announce: print the address when the server starts.
        open_browser: open the page in a browser once the server is up (not
            on Linux without a display, e.g. over SSH).

    The page loads the client from ``/_sightglass/sightglass.js``; the LCD
    and LED styles and fonts are at ``/_sightglass/instruments.css``.
    """

    def __init__(
        self,
        page: str | Path | None = None,
        *,
        html: str | None = None,
        static_dir: str | Path | None = None,
        host: str = "127.0.0.1",
        port: int = 8080,
        title: str = TITLE,
        token: str | None = None,
        theme: str = "classic",
        stale_after: float | None = None,
        fps: float = 30,
        debug: bool = False,
        announce: bool = True,
        open_browser: bool = False,
    ) -> None:
        if fps <= 0:
            raise ValueError("fps must be positive")
        if stale_after is not None and not (
            stale_after > 0 and math.isfinite(stale_after)
        ):
            raise ValueError("stale_after must be a positive number of seconds")
        if not 0 <= port <= 65535:
            raise ValueError(f"port must be from 0 to 65535, not {port}")
        if page and html:
            raise ValueError("give a page file or html, not both")
        self.html = html
        self.page = Path(page) if page else ASSETS / "auto.html"
        self.static_dir = Path(static_dir) if static_dir else None
        self.host = host
        self.port = port
        self.title = title
        self.token = token
        if theme not in THEMES:
            raise ValueError(f"theme must be classic or terminal, not {theme!r}")
        self.theme = theme
        self.stale_after = stale_after
        self.fps = fps
        self.debug = debug
        self.announce = announce
        self.open_browser = open_browser
        self._runner: web.AppRunner | None = None
        self._sockets: set[web.WebSocketResponse] = set()
        self._sent: dict[int, int] = {}  # version each open page has been sent
        self._sent_changed = asyncio.Event()
        for path in (self.page, self.static_dir):
            if path and not path.exists():
                raise FileNotFoundError(path)

    @property
    def url(self) -> str:
        host = "localhost" if self.host in ("0.0.0.0", "::", "") else self.host
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{self.port}/"

    def app(self, monitor: Monitor) -> web.Application:
        app = web.Application()
        app[MONITOR_KEY] = monitor
        app.router.add_get("/", self._index)
        app.router.add_get("/ws", self._websocket)
        app.router.add_get("/ws/signals", self._signals_websocket)
        app.router.add_post("/update", self._receive)
        app.router.add_get("/values", self._values)
        app.router.add_get("/history", self._history)
        app.router.add_get("/_sightglass/theme.js", self._theme_script)
        app.router.add_static("/_sightglass/", ASSETS)
        if self.static_dir:
            app.router.add_static("/static/", self.static_dir)
        app.on_response_prepare.append(_revalidate)
        return app

    async def start(self, monitor: Monitor) -> None:
        """Start serving (called by the monitor before it runs anything)."""
        if self._runner is not None:
            return
        runner = web.AppRunner(self.app(monitor), access_log=None, shutdown_timeout=1)
        await runner.setup()
        try:
            await web.TCPSite(runner, self.host, self.port).start()
        except OSError as error:
            await runner.cleanup()
            if error.errno in (errno.EADDRINUSE, 10048) or "in use" in str(error):
                raise OSError(
                    error.errno,
                    f"port {self.port} is already in use (is another dashboard "
                    f"running?); choose a different port",
                ) from None
            raise
        self._runner = runner
        self.port = runner.addresses[0][1]
        if self.announce:
            everywhere = (
                " (on all network interfaces)" if self.host == "0.0.0.0" else ""
            )
            print(f"Dashboard: {self.url}{everywhere}", file=sys.stderr, flush=True)
        if self.open_browser and _has_display():
            # webbrowser.open can block briefly while it launches the browser.
            await asyncio.to_thread(webbrowser.open, self.url)

    async def run(self, monitor: Monitor) -> None:
        await self.start(monitor)
        try:
            await asyncio.Event().wait()  # serve until cancelled
        finally:
            await self.close()

    async def flush(self, monitor: Monitor, within: float = 1.0) -> None:
        """Wait (up to ``within`` seconds) until every open page has the latest
        values, so a program that is about to exit leaves its final state on
        screen."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + within
        while any(sent < monitor.version for sent in self._sent.values()):
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            changed = self._sent_changed
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), remaining)

    def _record_sent(self, connection: int, version: int) -> None:
        self._sent[connection] = version
        self._sent_changed.set()
        self._sent_changed = asyncio.Event()

    async def close(self) -> None:
        if self._runner is not None:
            runner, self._runner = self._runner, None
            # Close pages' sockets first; the server would otherwise wait for
            # them, and they'd only notice when their connection timed out.
            await asyncio.gather(
                *(
                    ws.close(code=WSCloseCode.GOING_AWAY, message=b"server stopped")
                    for ws in list(self._sockets)
                ),
                return_exceptions=True,
            )
            await runner.cleanup()

    async def _index(self, request: web.Request) -> web.StreamResponse:
        if self.html is not None:
            return web.Response(text=self.html, content_type="text/html")
        return web.FileResponse(self.page)

    async def _receive(self, request: web.Request) -> web.Response:
        if self.token is not None:
            given = request.headers.get("Authorization", "")
            if not hmac.compare_digest(given, f"Bearer {self.token}"):
                raise web.HTTPUnauthorized(text="missing or wrong token\n")
        try:
            updates = parse_posted_updates(await request.read())
        except DecodeError as error:
            raise web.HTTPBadRequest(text=f"{error}\n") from None
        monitor = request.app[MONITOR_KEY]
        if self.token is None and (
            claimed := [
                key for update in updates for key in update if monitor.claims(key)
            ]
        ):
            raise web.HTTPForbidden(
                text="".join(
                    f"{key}: values for a device are only accepted from programs "
                    "with the dashboard's token: start it with --token\n"
                    for key in claimed
                )
            )
        try:
            await monitor.submit(*updates)
        except WriteError as error:
            return web.Response(
                status=_write_status(error),
                text="".join(f"{id}: {why}\n" for id, why in error.failures.items()),
            )
        return web.Response(status=204)

    async def _theme_script(self, request: web.Request) -> web.Response:
        script = THEME_SCRIPT % (json.dumps(self.theme), json.dumps(list(THEMES)))
        return web.Response(text=script, content_type="text/javascript")

    async def _values(self, request: web.Request) -> web.Response:
        return web.json_response(request.app[MONITOR_KEY].snapshot(), dumps=dumps)

    async def _history(self, request: web.Request) -> web.Response:
        history = request.app[MONITOR_KEY].history
        if history is None:
            raise web.HTTPNotFound(
                text="this dashboard keeps no history: start it with --history "
                "SECONDS (Monitor(history=...))\n"
            )
        try:
            ids, start, end, points, step = _history_query(
                request.query, history.seconds
            )
            ids = history.matching(ids)
            if len(ids) > HISTORY_MAX_IDS:
                raise ValueError(
                    f"at most {HISTORY_MAX_IDS} ids per request; these match {len(ids)}"
                )
            # Slots are kept in perf_counter() time; the page plots wall-clock
            # time.
            offset = time.time() - perf_counter()
            end = min(end - offset, perf_counter())  # nothing that hasn't happened
            start = min(start - offset, end)
            if points is not None and ids:
                points = max(min(points, HISTORY_POINT_BUDGET // len(ids)), 2)
            window = history.window(start, end, points, step=step)
            if window.points > HISTORY_MAX_POINTS:
                raise ValueError(
                    f"that step gives {window.points} points; at most "
                    f"{HISTORY_MAX_POINTS} per request"
                )
            if window.points * len(ids) > HISTORY_POINT_BUDGET:
                raise ValueError(
                    f"that step gives {window.points} points for each of "
                    f"{len(ids)} ids; at most {HISTORY_POINT_BUDGET} in all"
                )
        except ValueError as error:
            raise web.HTTPBadRequest(text=f"{error}\n") from None
        # Each id reduced and written as JSON a few ms at a time, letting
        # values arrive in between: encoding a whole answer at once (16 MB for
        # 1000 busy ids over 10 minutes) held the loop for 190 ms.
        parts = []
        # perf_counter(), not monotonic(): on Windows before Python 3.13 that
        # ticks every 15.6 ms, so it can't time a 2 ms slice.
        sliced = perf_counter()
        for id in ids:
            parts.append(f"{json.dumps(id)}:{json.dumps(history.trace(id, window))}")
            if perf_counter() - sliced > HISTORY_SLICE:
                await asyncio.sleep(0)
                sliced = perf_counter()
        head = history.describe(window)
        head["start"] += offset
        body = f'{json.dumps(head)[:-1]}, "signals": {{{", ".join(parts)}}}}}'
        return web.Response(text=body, content_type="application/json")

    def _snapshot(self, monitor: Monitor) -> dict[str, Any]:
        return {
            "type": "snapshot",
            "title": self.title,
            "staleAfter": self.stale_after,
            "history": monitor.history.seconds if monitor.history else None,
            "layout": monitor.describe(),
            "values": monitor.snapshot(),
            "ages": monitor.ages(),
        }

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        return await self._stream(request, self._send_values)

    async def _signals_websocket(self, request: web.Request) -> web.WebSocketResponse:
        return await self._stream(request, self._send_signals)

    async def _stream(
        self,
        request: web.Request,
        send: Callable[[web.WebSocketResponse, Monitor], Awaitable[None]],
    ) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=10)
        await ws.prepare(request)
        self._sockets.add(ws)
        sender = asyncio.create_task(send(ws, request.app[MONITOR_KEY]))
        try:
            async for message in ws:  # the page sends nothing; wait for close
                if message.type == WSMsgType.ERROR:
                    break
        finally:
            sender.cancel()
            self._sockets.discard(ws)
            self._sent.pop(id(ws), None)
        return ws

    async def _send_values(self, ws: web.WebSocketResponse, monitor: Monitor) -> None:
        # Each browser gets its own loop, so a slow one just receives fewer,
        # larger updates instead of holding up the others.
        version, layout = monitor.version, monitor.layout_version
        merged = (
            0  # updates sent folded into another: the page was too slow, or the cap
        )
        try:
            snapshot = self._snapshot(monitor)
            await ws.send_json(snapshot, dumps=dumps)
            sent = _Sent(monitor, snapshot["values"])
            self._record_sent(id(ws), version)
            while not ws.closed:
                latest = await monitor.wait_for_change(version)
                if monitor.layout_version != layout:  # elements added: redraw
                    layout = monitor.layout_version
                    snapshot = self._snapshot(monitor)
                    await ws.send_json(snapshot, dumps=dumps)
                    sent = _Sent(monitor, snapshot["values"])
                else:
                    merged += latest - version - 1
                    values, fresh = sent.since(monitor, version)
                    await ws.send_json(
                        {
                            "type": "update",
                            "values": values,
                            "fresh": fresh,
                            "merged": merged,
                        },
                        dumps=dumps,
                    )
                version = latest
                self._record_sent(id(ws), version)
                await asyncio.sleep(1 / self.fps)
        except ConnectionError:
            pass

    async def _send_signals(self, ws: web.WebSocketResponse, monitor: Monitor) -> None:
        """The signals view's feed: every signal with its last minute, then the
        signals that changed, with their slots since the previous message. A
        message goes out every slot even if nothing changed, so the page's
        charts keep moving with the server's clock."""
        version, now = monitor.version, monotonic()
        try:
            await ws.send_json(
                {
                    "type": "snapshot",
                    "debug": self.debug,
                    "feeds": monitor.feeds() if self.debug else [],
                    **monitor.signals.snapshot(now),
                },
                dumps=dumps,
            )
            feeds_at = now
            sent = slot_at(now)  # the newest slot the page has
            while not ws.closed:
                next_slot = (sent + 1) * RESOLUTION - monotonic()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        monitor.wait_for_change(version), max(next_slot, 0) + 0.001
                    )
                now = monotonic()
                changed = monitor.signals.changes(version, sent, now)
                version, slot = monitor.version, slot_at(now)
                if changed or slot != sent:
                    message = {
                        "type": "update",
                        "slot": slot,
                        "from": sent,
                        "signals": changed,
                    }
                    if (
                        self.debug and now - feeds_at >= 1
                    ):  # figures over seconds: not every slot
                        message["feeds"] = monitor.feeds()
                        feeds_at = now
                    await ws.send_json(message, dumps=dumps)
                    sent = slot
                await asyncio.sleep(1 / self.fps)
        except ConnectionError:
            pass


class _Sent:
    """What one page was last sent, so each update carries only what changed:
    a value that arrived again unchanged is listed in ``fresh`` (the page
    only needs to know it arrived, for data-stale-after), and a Sparkline
    sends its new points (:meth:`Sparkline.delta`), which the page adds to
    the list it has."""

    def __init__(self, monitor: Monitor, snapshot: dict[str, Any]) -> None:
        self.values = dict(snapshot)  # by id: to_json(), or a Sparkline's text
        self.marks: dict[str, tuple[int, int]] = {}  # by Sparkline id
        for element in monitor:
            if isinstance(element, Sparkline) and element.id in self.values:
                self.marks[element.id] = element.mark()
                self.values[element.id] = self.values[element.id]["text"]

    def since(self, monitor: Monitor, version: int) -> tuple[dict[str, Any], list[str]]:
        """The ``values`` and ``fresh`` of an update for what changed after
        ``version``."""
        values: dict[str, Any] = {}
        fresh: list[str] = []
        for key in monitor.updated_since(version):
            element = monitor[key]
            if isinstance(element, Sparkline) and key in self.marks:
                value, self.marks[key] = element.delta(self.marks[key])
                if (
                    value["values"]
                    or value["drop"]
                    or self.values[key] != value["text"]
                ):
                    values[key] = value
                    self.values[key] = value["text"]
                else:
                    fresh.append(key)
                continue
            value = element.to_json()
            if key in self.values and self.values[key] == value:
                fresh.append(key)
            else:
                values[key] = self.values[key] = value
        return values, fresh


def _has_display() -> bool:
    """Whether opening a browser makes sense. On Linux without a graphical
    session, webbrowser would fall back to a text browser in the terminal."""
    if not sys.platform.startswith("linux"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _history_query(
    query: Any, seconds: float
) -> tuple[list[str], float, float, int | None, float | None]:
    """``GET /history``'s ids, window (Unix times) and points or step, or
    ValueError."""
    ids = query.getall("id", [])
    if not ids:
        raise ValueError("name the ids to send: ?id=speed&id=X.velocity")
    if len(ids) > HISTORY_MAX_IDS:
        raise ValueError(f"at most {HISTORY_MAX_IDS} ids per request")
    points: int | None = None
    step: float | None = None
    if "step" in query:
        if "points" in query:
            raise ValueError("give step or points, not both")
        step = _seconds(query, "step", 0)
        if step <= 0:
            raise ValueError("step must be a positive number of seconds")
    else:
        try:
            points = int(query.get("points", HISTORY_POINTS))
        except ValueError:
            raise ValueError("points must be a whole number") from None
        if not 2 <= points <= HISTORY_MAX_POINTS:
            raise ValueError(f"points must be from 2 to {HISTORY_MAX_POINTS}")
    end = _seconds(query, "to", time.time())
    if "from" in query and "seconds" in query:
        raise ValueError("give from or seconds, not both")
    if "from" in query:
        start = _seconds(query, "from", 0)
        if start > end:
            raise ValueError("from must not be after to")
    else:
        length = _seconds(query, "seconds", seconds)
        if length < 0:
            raise ValueError("seconds must not be negative")
        start = end - length
    return ids, start, end, points, step


def _seconds(query: Any, name: str, default: float) -> float:
    if name not in query:
        return default
    try:
        value = float(query[name])
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a number of seconds")
    return value


def parse_posted_updates(body: bytes) -> list[dict[str, Any]]:
    """The updates in a POST body: a JSON object or list of objects, or lines of
    ``id value`` / ``key=value`` pairs."""
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        raise DecodeError("no updates in the request body")
    if text.startswith(("{", "[")):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            raise DecodeError(f"invalid JSON: {error}") from None
        items = data if isinstance(data, list) else [data]
        if not all(isinstance(item, dict) for item in items):
            raise DecodeError("expected a JSON object or a list of objects")
        return [flatten(item) for item in items]
    decoder = KeyValueDecoder()
    return [
        decoder.decode_line(line.strip()) for line in text.splitlines() if line.strip()
    ]


def _write_status(error: WriteError) -> int:
    """403 for writes that aren't allowed, 400 for values that don't fit, and
    409 when the device failed. Never 5xx: Client retries those, and a write
    must not arrive late."""
    reasons = list(error.failures.values())
    if any(isinstance(reason, PermissionError) for reason in reasons):
        return 403
    if any(
        isinstance(reason, ValueError | TypeError | LookupError) for reason in reasons
    ):
        return 400
    return 409


async def _revalidate(request: web.Request, response: web.StreamResponse) -> None:
    # Without this, browsers cache pages and assets heuristically and keep
    # showing old CSS/JS after you edit your dashboard or upgrade the package.
    # Revalidating is cheap: unchanged files come back as 304 Not Modified.
    response.headers.setdefault("Cache-Control", "no-cache")
