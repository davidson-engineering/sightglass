"""Send values to a running dashboard from another program.

Uses only the standard library, so it works in any Python program without
installing the dashboard's extras::

    from sightglass.client import Client

    dashboard = Client()                    # http://127.0.0.1:8080
    dashboard.set("progress", 0.5)          # returns immediately
    dashboard.update({"rate": 18.6, "status": "running"})

Updates are sent in the background, in order, a few times a second. If the
dashboard isn't reachable yet they are kept and retried, and anything still
pending is sent when the program exits (waiting up to ``exit_timeout``).
For a single message, :func:`send` posts it straight away.

Any other language can do the same with an HTTP POST, e.g.
``curl -d 'progress=5' http://127.0.0.1:8080/update``.
"""

from __future__ import annotations

import atexit
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from typing import Any, Self

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:8080"
# The most one request sends: a dashboard takes up to 1 MiB. A backlog piled
# up while it was down goes in several, oldest first.
MAX_BODY = 512 * 1024


class _Queue:
    """What a :class:`Client` has to send, with no thread and no I/O.

    The client's thread asks for the next post, then says how it went. Callers
    serialise their calls (the client does it with its lock).
    """

    def __init__(self, max_pending: int, max_body: int = MAX_BODY) -> None:
        self.max_pending = max_pending
        self.pending: list[dict[str, Any]] = []
        self.dropped = 0  # dropped since the last report
        self.failures = 0  # failed posts in this outage
        self._warned = False  # warned about dropping in this outage
        self._sending = 0  # the first updates in pending: a post in flight
        self._max_body = max_body  # halved by each 413: a smaller limit

    def add(self, updates: Iterable[Mapping[str, Any]]) -> tuple[int, bool]:
        """Queue updates. Returns how many of the oldest were dropped past
        ``max_pending``, and whether this is the first drop of the outage.

        ``max_pending`` counts the updates not in a post in flight: those stay
        until the post ends, so counting them would drop the newest instead.
        """
        self.pending.extend(dict(update) for update in updates)
        overflow = len(self.pending) - self._sending - self.max_pending
        if overflow <= 0:
            return 0, False
        del self.pending[self._sending : self._sending + overflow]
        self.dropped += overflow
        first = not self._warned
        self._warned = True
        return overflow, first

    def next_post(self) -> tuple[bytes, int] | None:
        """The body of the next post and how many updates it holds, or None
        when there is nothing to send."""
        if not self.pending:
            return None
        body, count = _encode(self.pending, self._max_body)
        self._sending = count
        return body, count

    @property
    def backlog(self) -> bool:
        """More is queued than the post in flight holds."""
        return len(self.pending) > self._sending

    def sent(self) -> tuple[bool, int]:
        """The post was taken (or refused for good, which comes to the same:
        its updates are not kept). Returns whether it ends an outage, and how
        many updates were dropped since the last report."""
        recovered = self.failures > 0
        dropped = self.dropped
        self.dropped = 0
        self._warned = False
        self.failures = 0
        del self.pending[: self._sending]
        self._sending = 0
        return recovered, dropped

    def too_large(self) -> bool:
        """The dashboard refused the post as too large. True if the next one
        will be smaller; False if it was one update, which can only be
        treated as refused."""
        if self._sending <= 1:
            return False
        body, _count = _encode(self.pending[: self._sending], None)
        self._max_body = max(len(body) // 2, 1)
        self._sending = 0
        return True

    def failed(self) -> tuple[bool, float]:
        """The post didn't get through. Returns whether it is the first of
        the outage, and how long to wait before the next try."""
        self.failures += 1
        self._sending = 0
        return self.failures == 1, min(0.1 * 2**self.failures, 2.0)


class Client:
    """Sends updates to a :class:`~sightglass.WebDashboard` over HTTP.

    Args:
        url: the dashboard's address (as printed when it starts), with
            ``http://`` or ``https://``; anything else raises ValueError.
        token: the dashboard's ``token``, if it has one.
        interval: seconds to gather updates before each send.
        max_pending: updates kept while the dashboard is unreachable, not
            counting a post in flight; the oldest are dropped beyond this.
        exit_timeout: how long to keep trying to deliver pending updates when
            the program exits.
    """

    def __init__(
        self,
        url: str = DEFAULT_URL,
        *,
        token: str | None = None,
        interval: float = 0.05,
        max_pending: int = 10_000,
        exit_timeout: float = 2.0,
    ) -> None:
        self.url = _update_url(url)
        self.token = token
        self.interval = interval
        self.max_pending = max_pending
        self.exit_timeout = exit_timeout
        self._queue = _Queue(max_pending)
        self._condition = threading.Condition()
        self._flushing = False
        self._closing = False
        self._thread = threading.Thread(
            target=self._send_forever, name="sightglass client", daemon=True
        )
        self._thread.start()
        atexit.register(self.close)

    @property
    def _pending(self) -> list[dict[str, Any]]:
        return self._queue.pending

    def set(self, id: str, value: Any) -> None:
        """Queue a new value for one element."""
        self.update({id: value})

    def update(self, *updates: Mapping[str, Any]) -> None:
        """Queue ``{id: value}`` mappings; they are applied in order."""
        with self._condition:
            if self._closing:
                raise RuntimeError("this client is closed")
            _dropped, first = self._queue.add(updates)
            if first:
                logger.warning(
                    "Dashboard at %s unreachable; dropping the oldest updates "
                    "beyond %d",
                    self.url,
                    self.max_pending,
                )
            self._condition.notify_all()

    def flush(self, timeout: float = 2.0) -> bool:
        """Send everything queued now. Returns False if it couldn't within
        ``timeout`` seconds (e.g. the dashboard isn't running)."""
        with self._condition:
            self._flushing = True
            self._condition.notify_all()
            try:
                return self._condition.wait_for(
                    lambda: not self._queue.pending, timeout
                )
            finally:
                self._flushing = False

    def close(self, timeout: float | None = None) -> None:
        """Deliver what's queued (waiting up to ``timeout``, default
        ``exit_timeout``) and stop the background thread."""
        if self._closing:
            return
        self.flush(self.exit_timeout if timeout is None else timeout)
        with self._condition:
            if self._queue.pending or self._queue.dropped:
                logger.warning(
                    "Closing with %d update(s) unsent to the dashboard at %s"
                    " and %d dropped",
                    len(self._queue.pending),
                    self.url,
                    self._queue.dropped,
                )
            self._closing = True
            self._condition.notify_all()
        self._thread.join(1)
        atexit.unregister(self.close)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _send_forever(self) -> None:
        queue = self._queue
        while True:
            with self._condition:
                self._condition.wait_for(lambda: queue.pending or self._closing)
                if self._closing:
                    return
                post = queue.next_post()
            assert post is not None
            body, count = post
            try:
                _post(self.url, body, self.token, timeout=5)
            except (OSError, ValueError) as error:
                if _too_large(error):
                    with self._condition:
                        if queue.too_large():
                            continue  # the dashboard takes less: send less
                if _refused(error):
                    # The dashboard rejected these (bad token or data): retrying
                    # won't help, so report and drop them instead of blocking.
                    logger.error(
                        "Dashboard at %s rejected %d update(s): %s",
                        self.url,
                        count,
                        _reason(error),
                    )
                else:
                    with self._condition:  # back off, but wake up to close
                        first, delay = queue.failed()
                        if first:
                            logger.warning(
                                "Can't reach the dashboard at %s (%s); "
                                "will keep retrying",
                                self.url,
                                _reason(error),
                            )
                        self._condition.wait_for(lambda: self._closing, delay)
                    continue
            with self._condition:
                backlog = queue.backlog
                recovered, dropped = queue.sent()
                if recovered:
                    logger.info("Reached the dashboard at %s", self.url)
                if dropped:
                    logger.warning(
                        "Dropped %d update(s) for the dashboard at %s",
                        dropped,
                        self.url,
                    )
                self._condition.notify_all()
                if backlog:
                    continue  # send the rest of it now
                self._condition.wait_for(
                    lambda: self._flushing or self._closing, self.interval
                )


def send(
    updates: Mapping[str, Any],
    url: str = DEFAULT_URL,
    *,
    token: str | None = None,
    timeout: float = 5.0,
) -> None:
    """Send one ``{id: value}`` mapping now, raising ConnectionError on failure
    (ValueError for a URL without ``http://`` or ``https://``)."""
    target = _update_url(url)
    try:
        _post(target, _encode([dict(updates)], None)[0], token, timeout)
    except (OSError, ValueError) as error:
        raise ConnectionError(
            f"can't send to the dashboard at {target}: {_reason(error)}"
        ) from None


def _update_url(url: str) -> str:
    """The dashboard's ``POST /update`` address. A URL that could never work
    (``localhost:8080``, ``ftp://x``) raises ValueError now, rather than
    being retried for as long as the program runs."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError(f"the dashboard's URL needs http:// or https://, not {url!r}")
    url = url.rstrip("/")
    return url if url.endswith("/update") else f"{url}/update"


def _encode(updates: list[dict[str, Any]], limit: int | None) -> tuple[bytes, int]:
    """The JSON body of the first updates that fit in ``limit`` bytes (at
    least one, however large), and how many it holds."""
    if limit is None:
        return json.dumps(updates, default=str).encode(), len(updates)
    parts: list[bytes] = []
    size = 2  # the brackets
    for update in updates:
        part = json.dumps(update, default=str).encode()
        if parts and size + len(part) + 1 > limit:
            break
        parts.append(part)
        size += len(part) + 1
    return b"[" + b",".join(parts) + b"]", len(parts)


def _post(url: str, body: bytes, token: str | None, timeout: float) -> None:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout):
            pass
    except urllib.error.HTTPError as error:
        with error:  # it holds the open response; don't leak it
            detail = error.read().decode(errors="replace").strip()
        raise HTTPFailure(error.code, detail or str(error.reason)) from None


class HTTPFailure(OSError):
    """The dashboard answered with an HTTP error."""

    def __init__(self, code: int, detail: str) -> None:
        super().__init__(f"HTTP {code}: {detail}")
        self.code = code


def _refused(error: BaseException) -> bool:
    return isinstance(error, HTTPFailure) and 400 <= error.code < 500


def _too_large(error: BaseException) -> bool:
    return isinstance(error, HTTPFailure) and error.code == 413


def _reason(error: BaseException) -> str:
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return str(error)
