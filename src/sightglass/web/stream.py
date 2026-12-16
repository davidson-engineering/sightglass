"""The page stream: what one page is sent, first whole, then only what changed.

Each element says what changed (:meth:`Element.delta`); this module only asks
every element the same way. It imports no aiohttp.
"""

from __future__ import annotations

from typing import Any

from ..monitor import Monitor


class PageStream:
    """What one page was last sent, so each update carries only what changed:
    a value that arrived again unchanged is listed in ``fresh`` (the page
    only needs to know it arrived, for data-stale-after), and an element that
    can send less (a Sparkline's new points) does."""

    def __init__(self, monitor: Monitor, snapshot: dict[str, Any]) -> None:
        """For a page just given ``snapshot`` (``monitor.snapshot()``)."""
        self.marks = {
            element.id: element.mark() for element in monitor if element.id in snapshot
        }

    def since(self, monitor: Monitor, version: int) -> tuple[dict[str, Any], list[str]]:
        """The ``values`` and ``fresh`` of an update for what changed after
        ``version``."""
        values: dict[str, Any] = {}
        fresh: list[str] = []
        for key in monitor.updated_since(version):
            element = monitor[key]
            if key not in self.marks:
                values[key] = element.to_json()
                self.marks[key] = element.mark()
                continue
            value, mark = element.delta(self.marks[key])
            if mark == self.marks[key]:
                fresh.append(key)
            else:
                values[key] = value
                self.marks[key] = mark
        return values, fresh
