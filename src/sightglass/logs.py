"""A program's log records on its dashboard: :class:`LogHandler`."""

from __future__ import annotations

import copy
import logging
import threading
import traceback
from typing import Any, Protocol

from .elements import LogMonitor
from .monitor import Monitor

__all__ = ["LogHandler"]


class _Target(Protocol):
    def set(self, id: str, value: Any) -> None: ...


class LogHandler(logging.Handler):
    """Send log records to a dashboard, one line each::

        logging.getLogger().addHandler(LogHandler(monitor))  # or a Client

    Lines read ``LEVEL message`` (another ``logging.Formatter`` can be set),
    so the page and the terminal show warnings and errors in their colours.
    A record with an exception ends with its error, not its traceback:
    ``ERROR job 42 failed (KeyError: 'missing')``; the program's other
    handlers still get the traceback.

    With a :class:`~sightglass.Monitor`, a :class:`~sightglass.LogMonitor` of
    the last 20 lines, timestamped, is declared for ``id`` unless one is
    already. Like every handler, it never raises: a record it can't format or
    send goes to ``handleError``.

    A :class:`~sightglass.Client` can't report its own trouble through itself
    (it would send a line about each failed send, forever), so records from
    the ``sightglass.client`` logger are left out, as are records logged while
    this handler is sending one.
    """

    def __init__(self, target: _Target, id: str = "log", level: int = logging.NOTSET):
        super().__init__(level)
        self.target = target
        self.id = id
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        self._sending = threading.local()
        if isinstance(target, Monitor) and id not in target:
            target.add(LogMonitor(id, lines=20, timestamp=True))

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "sightglass.client" or getattr(self._sending, "on", False):
            return
        self._sending.on = True
        try:
            self.target.set(self.id, self.format_line(record))
        except Exception:  # a handler never raises into the code that logged
            self.handleError(record)
        finally:
            self._sending.on = False

    def format_line(self, record: logging.LogRecord) -> str:
        """``record`` as one line: its message (newlines joined) and, for an
        exception, the error it ended in, in brackets."""
        plain = copy.copy(record)  # the record is shared with other handlers
        plain.exc_info = plain.exc_text = plain.stack_info = None
        line = _one_line(self.format(plain))
        error = record.exc_info[1] if record.exc_info else None
        if error is not None:
            line += f" ({_error_line(error)})"
        return line


def _error_line(error: BaseException) -> str:
    """``KeyError: 'missing'``: the line a traceback ends in, without the
    source lines a SyntaxError adds before it or the notes after it."""
    lines = traceback.format_exception_only(type(error), error)
    found = next((line for line in lines if not line.startswith(" ")), lines[-1])
    return _one_line(found)


def _one_line(text: str) -> str:
    """``text``'s lines joined with a space, each stripped."""
    return " ".join(part.strip() for part in text.splitlines() if part.strip())
