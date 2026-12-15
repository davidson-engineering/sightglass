"""The monitor: a registry of elements that sources update and outputs display."""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import logging
import os
import threading
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from time import monotonic, perf_counter
from typing import Any, Protocol, Self, TypeVar, runtime_checkable

from .elements import JSON, Element, IndicatorLamp, TextElement
from .formatting import Style
from .history import History
from .signals import Signals

logger = logging.getLogger(__name__)

Update = Mapping[str, Any]
"""A set of new values keyed by element id (``{"X.velocity": 12.5}``)."""

# Unknown ids are reported once each; stop remembering new ones past this many
# so a noisy link can't grow memory without bound.
_MAX_REPORTED_KEYS = 1000
_DROP_SUMMARY_SECONDS = 60

# A lamp the monitor creates for a boolean is white when off, not alarming red.
UNLIT = Style(fg="white", bold=True)

# Defaults every way in (Python, the command line, a config file) shares.
MAX_ELEMENTS = 2000
"""The most ids that get an element of their own, unless told otherwise."""
TITLE = "Dashboard"
"""The page heading, unless given one."""
THEMES = ("classic", "terminal")
"""The pages' looks; the first is the default."""

WRITES_ENV = "SIGHTGLASS_ALLOW_WRITES"
"""The environment variable that must be ``1`` for any value to be written to
a device, whatever the source's own setting."""


def writes_permitted() -> bool:
    """Whether this machine allows writes to devices: ``SIGHTGLASS_ALLOW_WRITES=1``."""
    return os.environ.get(WRITES_ENV) == "1"


def writes_guard_message() -> str:
    return (
        f"writes to devices are off on this machine: set {WRITES_ENV}=1 to allow them"
    )


class WriteError(Exception):
    """Values that were not written to a device: :attr:`failures` maps each id
    to the exception saying why (PermissionError when writing isn't allowed,
    ValueError for a value that doesn't fit, anything else for a device
    that failed). Nothing is retried."""

    def __init__(self, failures: Mapping[str, BaseException]) -> None:
        self.failures = dict(failures)
        super().__init__(
            "; ".join(f"{id}: {error}" for id, error in self.failures.items())
        )


T = TypeVar("T")


@dataclass
class Group:
    """Elements displayed together under a heading. Their ids share the prefix
    ``"<name>."`` (e.g. ``"X.velocity"``)."""

    name: str
    elements: list[Element] = field(default_factory=list)
    border: bool = True


class SourceError(Exception):
    """A source that couldn't produce values, the message saying why. Sources
    raise it (or a subclass) for expected failures, which the command line
    reports as one line."""


class Source(Protocol):
    """Something that produces batches of updates, e.g. one per chunk read.

    A source may also do any of what :class:`Declaring`, :class:`Polling`,
    :class:`Listable` and :class:`Writable` name, just by having those
    attributes: it inherits from nothing.
    """

    def updates(self) -> AsyncIterator[list[Update]]: ...


@runtime_checkable
class Declaring(Protocol):
    """A source with ``elements``: how its ids look. The monitor adds each one
    whose id isn't declared yet when it starts reading the source."""

    elements: Sequence[Element]


@runtime_checkable
class Polling(Protocol):
    """A source that polls, with ``feeds``: one feed for each poll schedule,
    listed in the signals view with polls a second and poll times."""

    feeds: Sequence[Any]


@runtime_checkable
class Listable(Protocol):
    """A source with ``async def snapshot() -> {id: value}``, every id it makes
    from one read, for ``--list``. Without it, the first batch is used."""

    def snapshot(self) -> Awaitable[dict[str, object]]: ...


@runtime_checkable
class Writable(Protocol):
    """A source that can also write to its device: ``claims(id) -> bool``, true
    for the ids it reads, and ``async def write(update)``, which writes
    ``{id: value}`` to the device or raises :class:`WriteError`. Values sent to
    a claimed id with :meth:`Monitor.update`, :meth:`Monitor.set` or
    ``POST /update`` then go to ``write()`` rather than to the display, which
    keeps showing what the source reads back."""

    def claims(self, id: str) -> bool: ...

    def write(self, update: Update) -> Awaitable[None]: ...


class Output(Protocol):
    """Something that displays a monitor until cancelled.

    An output may also define ``async def start(monitor)`` for setup that can
    fail, like binding a port. The monitor awaits it before anything runs, so
    such errors are raised straight away (and from :meth:`Monitor.start`).
    ``async def flush(monitor)`` is awaited before :meth:`Monitor.stop` shuts
    down, to deliver the final values. ``async def close()`` is awaited to
    release what ``start`` set up, if a later output's ``start`` fails.
    """

    async def run(self, monitor: Monitor) -> None: ...


@runtime_checkable
class _Starting(Protocol):
    def start(self, monitor: Monitor) -> Awaitable[None]: ...


@runtime_checkable
class _Flushing(Protocol):
    def flush(self, monitor: Monitor) -> Awaitable[None]: ...


@runtime_checkable
class _Closing(Protocol):
    def close(self) -> Awaitable[None]: ...


class Monitor:
    """Holds the elements, applies updates to them and tracks what changed.

    Updates are addressed by element id. An id the monitor hasn't seen creates
    a new element (a lamp for ``True``/``False``, text otherwise; dotted ids
    such as ``"job.rate"`` are grouped under ``"job"``). Declare elements
    yourself for bars, units and formats, and pass ``strict=True`` to reject
    unknown ids instead. For multi-part elements the id may be followed by a
    field (``"status.motor1.speed"`` updates field ``"motor1.speed"`` of
    element ``"status"``).

    Values for ids that a running source claims (see :class:`Source`) are
    written to its device instead of being shown, if writes are allowed.

    ``update``, ``set``, ``add`` and ``add_group`` may be called from any
    thread. Every applied batch bumps :attr:`version`; outputs use
    :meth:`wait_for_change` and :meth:`changes_since` to redraw only when, and
    only what, something changed.

    :attr:`signals` keeps every accepted value by the id it was sent to, as
    sent, with its last minute: the dashboard's signals view. With
    ``history=seconds``, :attr:`history` keeps that long of every numeric
    one, in 50 ms slots, for value-vs-time plots (``GET /history``); it is
    None otherwise (or pass a :class:`History`). :attr:`max_elements` and
    :attr:`history` can be set until the monitor starts; after that, setting
    either raises ``RuntimeError``.
    """

    def __init__(
        self,
        *,
        strict: bool = False,
        max_elements: int = MAX_ELEMENTS,
        history: float | History | None = None,
    ) -> None:
        self._started = False
        self.strict = strict
        self.max_elements = max_elements
        self.history = history
        self.layout: list[Element | Group] = []
        self.version = 0
        self.layout_version = 0
        self.accepted = 0  # values taken in, for measuring a feed's rate
        self.rejected = 0
        self.signals = Signals()
        self._elements: dict[str, Element] = {}
        self._versions: dict[str, int] = {}
        self._updated: dict[str, float] = {}  # id -> monotonic() of last update
        self._groups: dict[str, Group] = {}
        self._routes: dict[str, tuple[Element, str | None]] = {}
        self._reported: set[str] = set()
        # ids refused at max_elements since the last warning, up to _MAX_REPORTED_KEYS
        self._dropped: set[str] = set()
        self._dropped_at: float | None = None  # monotonic() of that warning
        self._changed = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self._thread: threading.Thread | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None  # stop()'s flush, kept alive
        self._outputs: list[Output] = []
        self._writers: list[Any] = []  # running sources that can write
        self._feeds: list[Any] = []  # running sources' polling figures
        self._writing: set[asyncio.Task[None]] = set()

    @property
    def max_elements(self) -> int:
        """The most elements the monitor creates; ids past it are dropped."""
        return self._max_elements

    @max_elements.setter
    def max_elements(self, value: int) -> None:
        self._before_start("max_elements")
        if value < 1:
            raise ValueError("max_elements must be at least 1")
        self._max_elements = value

    @property
    def history(self) -> History | None:
        """Recent values of every numeric id, or None when not kept."""
        return self._history

    @history.setter
    def history(self, value: float | History | None) -> None:
        self._before_start("history")
        if value is not None and not isinstance(value, History):
            value = History(value)
        self._history = value

    def _before_start(self, name: str) -> None:
        if self._started:
            raise RuntimeError(f"{name} can't be set once the monitor has started")

    # -- building -----------------------------------------------------------

    def add(self, *elements: Element) -> None:
        """Add elements, displayed in the order added."""
        self._on_loop(self._add, elements)

    def add_group(
        self, name: str, elements: Sequence[Element], *, border: bool = True
    ) -> Group:
        """Add copies of ``elements`` under ``name``.

        Element ``"velocity"`` becomes ``"<name>.velocity"``, so the same list can
        be reused for several groups (e.g. one per axis).
        """
        return self._on_loop(self._add_group, name, list(elements), border)

    def _add(self, elements: Sequence[Element]) -> None:
        self._check_new(elements)
        for element in elements:
            self._register(element)
            self.layout.append(element)
        self._layout_changed([element.id for element in elements])

    def _add_group(self, name: str, elements: list[Element], border: bool) -> Group:
        if name in self._groups:
            raise ValueError(f"duplicate group {name!r}")
        group = Group(name, [el.copy(f"{name}.{el.id}") for el in elements], border)
        self._check_new(group.elements)
        for element in group.elements:
            self._register(element)
        self._groups[name] = group
        self.layout.append(group)
        self._layout_changed([element.id for element in group.elements])
        return group

    def _check_new(self, elements: Sequence[Element]) -> None:
        ids = [element.id for element in elements]
        for id in ids:
            if id in self._elements or ids.count(id) > 1:
                raise ValueError(f"duplicate element id {id!r}")

    def _register(self, element: Element) -> None:
        self._elements[element.id] = element
        self._versions[element.id] = self.version
        self._routes.clear()

    def _create(self, key: str, value: Any) -> Element | None:
        """Create an element for an id seen for the first time."""
        if "" in key.split("."):
            self._reject(key, "empty id, or an empty part between dots")
            return None
        if self.strict:
            self._reject(key, "no element with this id")
            return None
        if len(self._elements) >= self.max_elements:
            self._drop(key)
            return None
        if isinstance(value, bool):
            element: Element = IndicatorLamp(key, off_style=UNLIT)
        else:
            element = TextElement(key)
        self._place(element)
        return element

    def _declare(self, elements: Sequence[Element]) -> None:
        """Add a source's own elements, except ids already declared."""
        new = [element for element in elements if element.id not in self._elements]
        for element in new:
            self._place(element)
        if new:
            self._mark_changed(element.id for element in new)

    def _place(self, element: Element) -> None:
        """Register an element, under the group its dotted id names."""
        self._register(element)
        prefix, dot, _ = element.id.rpartition(".")
        if dot:
            group = self._groups.get(prefix)
            if group is None:
                group = self._groups[prefix] = Group(prefix)
                self.layout.append(group)
            group.elements.append(element)
        else:
            self.layout.append(element)
        self.layout_version += 1

    # -- access -------------------------------------------------------------

    def __getitem__(self, id: str) -> Element:
        return self._elements[id]

    def __contains__(self, id: object) -> bool:
        return id in self._elements

    def __iter__(self) -> Iterator[Element]:
        return iter(list(self._elements.values()))

    def __len__(self) -> int:
        return len(self._elements)

    # -- updating -----------------------------------------------------------

    def update(self, *updates: Update) -> None:
        """Apply one or more ``{id: value}`` mappings, in order.

        Values an element rejects (and unknown ids, with ``strict=True``) are
        logged once per id and skipped; they never interrupt the rest of the
        batch. From another thread this returns immediately and the monitor's
        event loop applies the updates, in order, a moment later. Values for
        ids a source claims are written to its device, in order; failures are
        logged like rejected values (use :meth:`submit` to wait for them).
        """
        if loop := self._loop_elsewhere():
            batch = [dict(mapping) for mapping in updates]
            with contextlib.suppress(RuntimeError):  # loop closed meanwhile
                loop.call_soon_threadsafe(self._receive, batch)
                return
        self._receive(updates)

    def set(self, id: str, value: Any) -> None:
        """Update a single element (or field)."""
        self.update({id: value})

    async def submit(self, *updates: Update) -> None:
        """Like :meth:`update`, but wait for the values that go to devices and
        raise :class:`WriteError` for any that weren't written. Call it on the
        monitor's event loop (the web dashboard does, for ``POST /update``)."""
        local, writes = self._split(updates)
        self._apply_all(local)
        if writes:
            await self._write(writes)

    def claims(self, id: str) -> bool:
        """Whether updates to ``id`` go to a running source's device."""
        return any(source.claims(id) for source in self._writers)

    def _receive(self, updates: Iterable[Update]) -> None:
        if not self._writers:
            self._apply_all(updates)
            return
        local, writes = self._split(updates)
        self._apply_all(local)
        if writes:
            task = asyncio.get_running_loop().create_task(self._write_logged(writes))
            self._writing.add(task)
            task.add_done_callback(self._writing.discard)

    def _split(
        self, updates: Iterable[Update]
    ) -> tuple[list[Update], dict[Any, dict[str, Any]]]:
        """Separate values to show from values to write, per source."""
        local: list[Update] = []
        writes: dict[Any, dict[str, Any]] = {}
        for mapping in updates:
            shown = {}
            for key, value in mapping.items():
                for source in self._writers:
                    if source.claims(key):
                        writes.setdefault(source, {})[key] = value
                        break
                else:
                    shown[key] = value
            if shown:
                local.append(shown)
        return local, writes

    async def _write(self, writes: dict[Any, dict[str, Any]]) -> None:
        failures: dict[str, BaseException] = {}
        for source, update in writes.items():
            if not writes_permitted():
                failures.update(
                    dict.fromkeys(update, PermissionError(writes_guard_message()))
                )
                continue
            try:
                await source.write(update)
            except WriteError as error:
                failures.update(error.failures)
            except Exception as error:
                failures.update(dict.fromkeys(update, error))
        if failures:
            raise WriteError(failures)

    async def _write_logged(self, writes: dict[Any, dict[str, Any]]) -> None:
        try:
            await self._write(writes)
        except WriteError as error:
            for id, reason in error.failures.items():
                self._reject(id, f"not written: {reason}")

    def _apply_all(self, updates: Iterable[Update]) -> None:
        changed = []
        accepted = []
        for mapping in updates:
            for key, value in mapping.items():
                if element := self._apply(key, value):
                    changed.append(element.id)
                    accepted.append((key, value))
        if changed:
            self.accepted += len(accepted)
            now = monotonic()
            for id in changed:
                self._updated[id] = now
            self._mark_changed(changed)
            self.signals.record(accepted, now, self.version)
            if self.history is not None:  # in finer time than monotonic()
                self.history.record(accepted, perf_counter())

    def _apply(self, key: str, value: Any) -> Element | None:
        """Update the element ``key`` addresses; return it, or None if rejected."""
        route = self._route(key)
        if route is None:
            if (element := self._create(key, value)) is None:
                return None
            route = (element, None)
        element, field = route
        try:
            if field is None:
                element.update(value)
            else:
                element.update_field(field, value)
        except KeyError as error:
            self._reject(key, str(error.args[0]) if error.args else "unknown field")
            return None
        except (TypeError, ValueError) as error:
            self._reject(key, f"bad value {value!r}: {error}")
            return None
        return element

    def _route(self, key: str) -> tuple[Element, str | None] | None:
        if route := self._routes.get(key):
            return route
        if key in self._elements:
            route = (self._elements[key], None)
        else:
            parts = key.split(".")
            for i in range(len(parts) - 1, 0, -1):
                if element := self._elements.get(".".join(parts[:i])):
                    route = (element, ".".join(parts[i:]))
                    break
            else:
                return None
        self._routes[key] = route
        return route

    def _drop(self, key: str) -> None:
        """Count an id refused at max_elements; warn first, then once a minute."""
        self.rejected += 1
        if len(self._dropped) < _MAX_REPORTED_KEYS:
            self._dropped.add(key)
        now = monotonic()
        if self._dropped_at is None:
            logger.warning(
                "Ignored update for %r: no element with this id, and the monitor "
                "already has %d elements (max_elements); further new ids are "
                "dropped, summarised once a minute. Raise max_elements "
                "(--max-elements) to keep them",
                key,
                self.max_elements,
            )
        elif now - self._dropped_at >= _DROP_SUMMARY_SECONDS:
            full = len(self._dropped) >= _MAX_REPORTED_KEYS
            logger.warning(
                "updates for %s%d ids were dropped in the last minute, e.g. %r; "
                "raise max_elements (--max-elements) to keep them",
                "at least " if full else "",
                len(self._dropped),
                key,
            )
        else:
            return
        self._dropped.clear()
        self._dropped_at = now

    def _reject(self, key: str, reason: str) -> None:
        self.rejected += 1
        if key in self._reported:
            logger.debug("Ignored update for %r: %s", key, reason)
        elif len(self._reported) < _MAX_REPORTED_KEYS:
            self._reported.add(key)
            logger.warning(
                "Ignored update for %r: %s (further problems with this id are "
                "logged at DEBUG)",
                key,
                reason,
            )

    def _layout_changed(self, ids: Iterable[str]) -> None:
        self.layout_version += 1
        self._mark_changed(ids)

    def _mark_changed(self, ids: Iterable[str]) -> None:
        self.version += 1
        for id in ids:
            self._versions[id] = self.version
        self._changed.set()
        self._changed = asyncio.Event()

    # -- observing ----------------------------------------------------------

    async def wait_for_change(self, since: int) -> int:
        """Wait until :attr:`version` differs from ``since``; return the new version."""
        self._bind()
        while self.version == since:
            await self._changed.wait()
        return self.version

    def changes_since(self, version: int) -> dict[str, JSON]:
        """``to_json()`` of every element updated after ``version``."""
        return {id: self._elements[id].to_json() for id in self.updated_since(version)}

    def updated_since(self, version: int) -> list[str]:
        """The ids of the elements updated after ``version``."""
        return [id for id, changed in self._versions.items() if changed > version]

    def snapshot(self) -> dict[str, JSON]:
        """``to_json()`` of every element."""
        return {id: element.to_json() for id, element in self._elements.items()}

    def ages(self) -> dict[str, float | None]:
        """Seconds since each element was last updated (None if never), for
        telling a value that is still arriving from one that stopped."""
        now = monotonic()
        return {
            id: None if (updated := self._updated.get(id)) is None else now - updated
            for id in self._elements
        }

    def feeds(self) -> list[dict[str, JSON]]:
        """How each polling source is keeping up (polls a second, how long they
        take), for the signals view; empty for sources that don't poll."""
        now = asyncio.get_running_loop().time()
        return [feed.to_json(now) for feed in self._feeds]

    def describe(self) -> list[dict[str, JSON]]:
        """Layout and element metadata, for building a display."""
        items: list[dict[str, JSON]] = []
        for item in self.layout:
            if isinstance(item, Group):
                items.append(
                    {
                        "group": item.name,
                        "elements": [_describe(el) for el in item.elements],
                    }
                )
            else:
                items.append(_describe(item))
        return items

    # -- running ------------------------------------------------------------

    async def consume(self, source: Source) -> None:
        """Apply every batch ``source`` produces, until it ends or is cancelled."""
        self._bind()
        if isinstance(source, Declaring):
            self._declare(list(source.elements))
        feeds = list(source.feeds) if isinstance(source, Polling) else []
        self._feeds.extend(feeds)
        try:
            async for batch in source.updates():
                self._apply_all(batch)
        finally:
            for feed in feeds:
                self._feeds.remove(feed)

    async def run(
        self, *, sources: Iterable[Source] = (), outputs: Iterable[Output] = ()
    ) -> None:
        """Feed all ``sources`` into the monitor and run all ``outputs``.

        Runs until cancelled. If a source or output fails, the others are
        cancelled and its error is raised.
        """
        sources, outputs = list(sources), list(outputs)
        self._started = True
        await self._start_outputs(outputs)
        await self._run(sources, outputs)

    def serve(
        self, *, sources: Iterable[Source] = (), outputs: Iterable[Output] | None = None
    ) -> None:
        """Run in the foreground until Ctrl+C, then return quietly.

        ``outputs`` defaults to a :class:`WebDashboard`.
        """
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(self.run(sources=sources, outputs=_default_outputs(outputs)))

    def start(
        self,
        *,
        sources: Iterable[Source] = (),
        outputs: Iterable[Output] | None = None,
        timeout: float = 10,
    ) -> Self:
        """Run in a background thread, returning once the outputs are up.

        Your program then carries on and calls :meth:`set`/:meth:`update` from
        any thread. ``outputs`` defaults to a :class:`WebDashboard`. Setup
        errors (e.g. the port is in use) are raised here. It stops when your
        program exits, after delivering the final values, or earlier with
        :meth:`stop` or by using the monitor as a context manager.
        """
        if self._thread is not None:
            raise RuntimeError("this monitor is already running")
        sources, outputs = list(sources), _default_outputs(outputs)
        self._started = True
        self._outputs = outputs
        ready = threading.Event()
        failure: list[BaseException] = []

        async def main() -> None:
            self._task = asyncio.current_task()
            await self._start_outputs(outputs)
            ready.set()
            await self._run(sources, outputs)
            if not outputs:
                # The program reads the monitor itself, so there is no output
                # whose end would end it: the loop applies what other threads
                # send until stop(). Ending as soon as the sources had (at
                # once, with none) dropped values handed over while the loop
                # closed, and applied later ones on the sender's thread.
                await asyncio.Event().wait()

        def thread() -> None:
            try:
                asyncio.run(main())
            except asyncio.CancelledError:
                pass  # stopped
            except BaseException as error:
                if ready.is_set():
                    logger.error("Monitor stopped: %s", error, exc_info=error)
                failure.append(error)
            finally:
                self._task = None
                ready.set()

        self._thread = threading.Thread(target=thread, name="sightglass", daemon=True)
        self._thread.start()
        if not ready.wait(timeout):
            raise TimeoutError(f"the monitor did not start within {timeout} s")
        if failure:
            self._thread = None
            raise failure[0]
        atexit.register(self.stop)
        return self

    def stop(self, timeout: float = 5) -> None:
        """Stop a monitor started with :meth:`start`: deliver the latest values
        to the outputs, shut them down and wait for the thread to finish."""
        thread, loop = self._thread, self._loop
        if thread is None:
            return
        if threading.get_ident() == self._loop_thread:
            raise RuntimeError("stop() can't be called from the monitor's own thread")
        atexit.unregister(self.stop)
        if loop is not None:
            # A plain callback, not a coroutine: the loop may already be shutting
            # down, and then it may never run, which is fine, as there is
            # nothing left to stop. A coroutine handed over then would be left
            # pending when the loop closes, and waiting for it would block.
            with contextlib.suppress(RuntimeError):  # the loop has closed
                loop.call_soon_threadsafe(self._stop_on_loop, timeout)
        thread.join(2 * timeout)  # the flush, then the outputs shutting down
        self._thread = None

    def _stop_on_loop(self, timeout: float) -> None:
        """On the loop's thread: deliver the latest values, then cancel the
        main task, if it is still running."""
        task = self._task
        if task is None or task.done():
            return  # ended by itself: no outputs left to flush to

        async def flush_then_cancel() -> None:
            with contextlib.suppress(Exception):  # stopping anyway
                await asyncio.wait_for(self._flush_outputs(), timeout)
            task.cancel()

        self._stopping = asyncio.get_running_loop().create_task(flush_then_cancel())

    async def _flush_outputs(self) -> None:
        for output in self._outputs:
            if isinstance(output, _Flushing):
                await output.flush(self)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    async def _start_outputs(self, outputs: list[Output]) -> None:
        self._bind()
        started: list[Output] = []
        try:
            for output in outputs:
                if isinstance(output, _Starting):
                    await output.start(self)
                    started.append(output)
        except BaseException:
            for output in started:
                if isinstance(output, _Closing):
                    await output.close()
            raise

    async def _run(self, sources: list[Source], outputs: list[Output]) -> None:
        self._writers = [source for source in sources if isinstance(source, Writable)]
        try:
            async with asyncio.TaskGroup() as tasks:
                for source in sources:
                    tasks.create_task(self.consume(source))
                for output in outputs:
                    tasks.create_task(output.run(self))
        except ExceptionGroup as group:
            if len(group.exceptions) == 1:  # the usual case: show just that error
                raise group.exceptions[0] from None
            raise
        finally:
            self._writers = []
            for task in list(self._writing):
                task.cancel()
            await asyncio.gather(*self._writing, return_exceptions=True)

    # -- threads ------------------------------------------------------------

    def _bind(self) -> None:
        """Remember the running event loop, so other threads can hand it work."""
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._loop = loop
            self._loop_thread = threading.get_ident()
            self._changed = asyncio.Event()

    def _loop_elsewhere(self) -> asyncio.AbstractEventLoop | None:
        """The monitor's event loop, if it's running on a thread other than ours."""
        loop = self._loop
        if loop is None or not loop.is_running():
            return None
        if threading.get_ident() == self._loop_thread:
            return None
        return loop

    def _on_loop(self, function: Callable[..., T], *args: Any) -> T:
        """Call ``function`` on the event loop's thread and wait for the result."""
        loop = self._loop_elsewhere()
        if loop is None:
            return function(*args)
        result: concurrent.futures.Future[T] = concurrent.futures.Future()

        def call() -> None:
            try:
                result.set_result(function(*args))
            except BaseException as error:
                result.set_exception(error)

        loop.call_soon_threadsafe(call)
        return result.result(timeout=10)  # never hang if the loop is shutting down


def start(
    *,
    sources: Iterable[Source] = (),
    outputs: Iterable[Output] | None = None,
    strict: bool = False,
    max_elements: int = MAX_ELEMENTS,
    history: float | None = None,
) -> Monitor:
    """Create a :class:`Monitor` and :meth:`~Monitor.start` it in the background::

    monitor = start()                 # prints the dashboard's address
    monitor.set("progress", 0.5)      # from anywhere in your program

    ``strict``, ``max_elements`` and ``history`` are :class:`Monitor`'s.
    """
    monitor = Monitor(strict=strict, max_elements=max_elements, history=history)
    return monitor.start(sources=sources, outputs=outputs)


def _default_outputs(outputs: Iterable[Output] | None) -> list[Output]:
    if outputs is not None:
        return list(outputs)
    from . import WebDashboard  # imported lazily: needs the [web] extra

    return [WebDashboard()]


def _describe(element: Element) -> dict[str, JSON]:
    return {"id": element.id, **element.describe()}
