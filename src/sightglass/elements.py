"""Monitor elements: the individual values a dashboard displays.

Every element has an ``id`` that updates are addressed to. An element renders
itself two ways: ``render(width)`` for the terminal and ``to_json()`` for the
web dashboard. Elements with several parts (a table cell, one axis of a
coordinate) also accept updates to a sub-field, addressed as ``"<id>.<field>"``.

To add a new kind of element, subclass :class:`Element` and implement
``update``, ``to_json`` and ``render``.
"""

from __future__ import annotations

import copy
import math
import re
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import datetime
from time import monotonic
from typing import Any, Self

from .formatting import (
    Style,
    TextFormat,
    as_number,
    default_text,
    fit,
    styled,
    visible_len,
)

JSON = Any

NO_VALUE = "-"


def finite(number: float) -> float | None:
    """``number``, or None for NaN and infinities: what devices send for "no
    reading", shown as no value (and never sent to a page, as it isn't JSON)."""
    return number if math.isfinite(number) else None


def _check_finite(**settings: float | None) -> None:
    for name, number in settings.items():
        if number is not None and not math.isfinite(number):
            raise ValueError(f"{name} must be a finite number, not {number}")


class Element:
    """Base class for everything a monitor displays."""

    label_width = 12  # width of the label column in the terminal
    block = False  # multi-line (table, log): the terminal gives it a heading

    def __init__(self, id: str, *, label: str | None = None, border: bool = False):
        if not id:
            raise ValueError("element id must be a non-empty string")
        self.id = id
        self.label = id.rsplit(".", 1)[-1] if label is None else label
        self.border = border

    def update(self, value: Any) -> None:
        """Set the element's value. Raise ValueError/TypeError for bad input."""
        raise NotImplementedError

    def update_field(self, field: str, value: Any) -> None:
        """Set one part of a multi-part element (e.g. ``"row.column"`` of a table)."""
        raise self.unknown_field(field)

    def unknown_field(self, field: str) -> KeyError:
        return KeyError(f"{type(self).__name__} {self.id!r} has no field {field!r}")

    def to_json(self) -> JSON:
        """The value as sent to the web dashboard."""
        raise NotImplementedError

    def mark(self) -> Any:
        """What a page holds of this element now, for a later :meth:`delta`.
        Opaque to the caller; equal marks mean nothing changed."""
        return self.to_json()

    def delta(self, mark: Any) -> tuple[JSON, Any]:
        """What to send a page that holds the element as of ``mark``, and the
        new mark. The default is the whole :meth:`to_json`; an element that can
        send less overrides this and :meth:`mark` (see :class:`Sparkline`)."""
        return self.to_json(), self.mark()

    def render(self, width: int) -> str:
        """The value as drawn in the terminal, at most ``width`` columns wide."""
        raise NotImplementedError

    def describe(self) -> dict[str, JSON]:
        """Static metadata for the web dashboard (sent once per connection)."""
        return {"kind": type(self).__name__, "label": self.label}

    def copy(self, id: str) -> Self:
        """An independent copy of this element with a new id."""
        clone = copy.deepcopy(self)
        clone.id = id
        return clone

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.id!r})"


class TextElement(Element):
    """A single value shown as text, optionally scaled and number-formatted.

    In the terminal, ``caption`` (``"Speed: "``) is drawn in place of the
    fixed-width label column, for a layout of your own.
    """

    def __init__(
        self,
        id: str,
        *,
        label: str | None = None,
        value: Any = "",
        caption: str = "",
        units: str = "",
        scale: float | None = None,
        format: TextFormat | None = None,
        style: Style | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        _check_finite(scale=scale)
        self.caption = caption
        self.units = units
        self.scale = scale
        self.format = format
        self.style = style
        self.value = value

    def update(self, value: Any) -> None:
        if self.scale is not None:
            value = float(value) * self.scale
        self.value = value

    @property
    def text(self) -> str:
        text = (
            self.format.format(self.value) if self.format else default_text(self.value)
        )
        return f"{text} {self.units}" if self.units and text else text

    def to_json(self) -> JSON:
        return self.text

    def render(self, width: int) -> str:
        value = styled(self.text, self.style)
        if self.caption:  # the caller chose the layout
            return f"{self.caption}{value}"
        return f"{fit(self.label, self.label_width)} {value}"

    def describe(self) -> dict[str, JSON]:
        return {**super().describe(), "units": self.units}


class ProgressBar(Element):
    """Progress from 0 to ``total``, drawn as a filling bar. NaN or an
    infinity shows no value."""

    def __init__(
        self,
        id: str,
        *,
        total: float = 100,
        label: str | None = None,
        label_width: int = 12,
        bar_style: Style | None = None,
        style: Style | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        _check_finite(total=total)
        if total <= 0:
            raise ValueError("total must be positive")
        self.total = total
        self.label_width = label_width
        self.bar_style = bar_style
        self.style = style
        self.value: float | None = 0.0

    def update(self, value: Any) -> None:
        number = finite(float(value))
        self.value = None if number is None else min(max(number, 0.0), self.total)

    @property
    def ratio(self) -> float | None:
        return None if self.value is None else self.value / self.total

    @property
    def text(self) -> str:
        return NO_VALUE if self.ratio is None else f"{self.ratio * 100:.1f}%"

    def to_json(self) -> JSON:
        return {"text": self.text, "ratio": self.ratio}

    def render(self, width: int) -> str:
        text = self.text.rjust(6)
        bar_width = max(width - self.label_width - len(text) - 4, 1)
        filled = int(bar_width * (self.ratio or 0))
        bar = "█" * filled + "░" * (bar_width - filled)
        label = fit(self.label, self.label_width)
        return f"{label} [{styled(bar, self.bar_style)}] {styled(text, self.style)}"


class RangeBar(Element):
    """A value within ``[min, max]``, drawn as a marker on a track.

    The marker is clamped to the track, but the text always shows the actual
    (scaled) value so out-of-range readings are never hidden; NaN or an
    infinity shows no value. Units get a
    column of at least ``units_width`` characters, so bars with different units
    (``"mm/s"``, ``"Nm"``) line up.
    """

    def __init__(
        self,
        id: str,
        *,
        min: float = 0,
        max: float = 100,
        label: str | None = None,
        units: str = "",
        scale: float = 1,
        format: TextFormat | None = None,
        label_width: int = 12,
        value_width: int = 7,
        units_width: int = 4,
        marker: str = "|",
        track: str = "-",
        bar_style: Style | None = None,
        style: Style | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        _check_finite(min=min, max=max, scale=scale)
        if max <= min:
            raise ValueError("max must be greater than min")
        self.min = min
        self.max = max
        self.units = units
        self.scale = scale
        self.format = format or TextFormat(precision=2)
        self.label_width = label_width
        self.value_width = value_width
        self.units_width = units_width
        self.marker = marker
        self.track = track
        self.bar_style = bar_style
        self.style = style
        self.value: float | None = None

    def update(self, value: Any) -> None:
        self.value = finite(float(value) * self.scale)

    @property
    def ratio(self) -> float | None:
        if self.value is None:
            return None
        clamped = min(max(self.value, self.min), self.max)
        return (clamped - self.min) / (self.max - self.min)

    @property
    def text(self) -> str:
        if self.value is None:
            number = NO_VALUE.rjust(self.value_width)
        else:
            number = self.format.format(self.value).rjust(self.value_width)
        return f"{number} {self.units}" if self.units else number

    def to_json(self) -> JSON:
        return {"text": self.text.strip(), "ratio": self.ratio}

    def render(self, width: int) -> str:
        text_width = self.value_width
        if self.units:
            text_width += 1 + max(len(self.units), self.units_width)
        bar_width = max(width - self.label_width - text_width - 4, 1)
        if self.ratio is None:
            bar = self.track * bar_width
        else:
            position = min(int(bar_width * self.ratio), bar_width - 1)
            bar = (
                self.track * position
                + self.marker
                + self.track * (bar_width - position - 1)
            )
        label = fit(self.label, self.label_width)
        readout = styled(self.text, self.style) + " " * (text_width - len(self.text))
        return f"{label} [{styled(bar, self.bar_style)}] {readout}"

    def describe(self) -> dict[str, JSON]:
        return {
            **super().describe(),
            "units": self.units,
            "min": self.min,
            "max": self.max,
        }


SPARK = "▁▂▃▄▅▆▇█"


class Sparkline(Element):
    """A number with a small chart of its last ``points`` values, for spotting
    how a value is changing (throughput, temperature, error rate). Values are
    multiplied by ``scale`` (e.g. ``1 / 1024`` to show bytes as KB).

    With ``interval``, the chart keeps one point per ``interval`` seconds:
    updates within an interval replace its point, so a value sent many times a
    second can chart a longer period (``points * interval`` seconds). The
    number shown is always the latest value. NaN or an infinity shows no
    value and is left out of the chart.

    Pages are sent the whole list once, then only the points added since
    (:meth:`delta`).
    """

    def __init__(
        self,
        id: str,
        *,
        label: str | None = None,
        points: int = 60,
        interval: float | None = None,
        units: str = "",
        scale: float = 1,
        format: TextFormat | None = None,
        label_width: int = 12,
        style: Style | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        _check_finite(interval=interval, scale=scale)
        if points < 2:
            raise ValueError("points must be at least 2")
        if interval is not None and interval <= 0:
            raise ValueError("interval must be positive")
        self.interval = interval
        self.units = units
        self.scale = scale
        self.format = format
        self.label_width = label_width
        self.style = style
        self.history: deque[int | float] = deque(maxlen=points)
        self._point_started = 0.0
        self._added = 0  # points ever appended
        self._changes = 0  # points ever appended or replaced
        self._no_value = False  # the latest value was NaN or an infinity

    def update(self, value: Any) -> None:
        number = as_number(value)
        if number is None:
            raise ValueError("not a number")
        point = number * self.scale
        self._no_value = isinstance(point, float) and finite(point) is None
        if self._no_value:
            return
        if isinstance(number, int) and isinstance(point, float) and point.is_integer():
            point = int(point)  # a whole value stays whole: 36, not 36.0
        if self.interval is not None:
            now = monotonic()
            if self.history and now - self._point_started < self.interval:
                self.history[-1] = point
                self._changes += 1
                return
            self._point_started = now
        self.history.append(point)
        self._added += 1
        self._changes += 1

    @property
    def text(self) -> str:
        if self._no_value or not self.history:
            return NO_VALUE
        latest = self.history[-1]
        text = self.format.format(latest) if self.format else default_text(latest)
        return f"{text} {self.units}" if self.units else text

    def to_json(self) -> JSON:
        return {"text": self.text, "values": list(self.history)}

    def mark(self) -> tuple[int, int, str]:
        """Where the points are now (and the text), for a later :meth:`delta`."""
        return self._added, self._changes, self.text

    def delta(self, mark: tuple[int, int, str]) -> tuple[JSON, tuple[int, int, str]]:
        """What changed since ``mark``, and the new mark.

        A page holding ``to_json()["values"]`` as of ``mark`` drops its last
        ``drop`` points, appends ``values`` and keeps the last ``points``:
        then it holds ``to_json()["values"]`` as of now. One new point costs
        one number, not the whole list.
        """
        added, changes, _ = mark
        new = self._added - added
        if changes == self._changes:
            values: list[int | float] = []
            drop = 0
        else:
            # With an interval the page's last point may have been replaced
            # since (only the last point ever is), so it is sent again.
            drop = 1 if self.interval is not None and added else 0
            if new + drop > len(self.history):  # far behind: everything
                drop = min(added, self.points)
                new = len(self.history)
            else:
                new += drop
            values = list(self.history)[len(self.history) - new :]
        return {"text": self.text, "values": values, "drop": drop}, self.mark()

    def render(self, width: int) -> str:
        chart_width = max(width - self.label_width - 2 - len(self.text), 1)
        values = list(self.history)[-chart_width:]
        if values:
            low, high = min(values), max(values)
            if high == low:  # steady: a level line mid-height, not one at zero
                chart = SPARK[len(SPARK) // 2 - 1] * len(values)
            else:
                chart = "".join(
                    SPARK[round((v - low) / (high - low) * (len(SPARK) - 1))]
                    for v in values
                )
        else:
            chart = ""
        label = fit(self.label, self.label_width)
        return f"{label} {chart.ljust(chart_width)} {styled(self.text, self.style)}"

    def describe(self) -> dict[str, JSON]:
        return {**super().describe(), "units": self.units, "points": self.points}

    @property
    def points(self) -> int:
        """How many values the chart keeps."""
        return self.history.maxlen or 0


MIN_CELL_WIDTH = 4  # a table's cells shrink to this in a narrow terminal


class Table(Element):
    """A grid of values. Cells are addressed as ``"<id>.<row>.<column>"``.

    In a terminal narrower than the table, cells shrink to
    :data:`MIN_CELL_WIDTH`, then the columns that still don't fit are left
    out, with a line under the table saying how many.
    """

    block = True

    def __init__(
        self,
        id: str,
        *,
        rows: Sequence[str],
        columns: Sequence[str],
        label: str | None = None,
        cell_width: int = 8,
        row_label_width: int | None = None,
        format: TextFormat | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        self.rows = list(rows)
        self.columns = list(columns)
        self.cell_width = cell_width
        self.row_label_width = row_label_width or max(map(len, self.rows), default=1)
        self.format = format
        self.values: dict[str, dict[str, Any]] = {
            row: dict.fromkeys(self.columns, "") for row in self.rows
        }

    def update(self, value: Any) -> None:
        if not isinstance(value, Mapping):
            raise TypeError("Table.update expects a mapping of {row: {column: value}}")
        for row, cells in value.items():
            if not isinstance(cells, Mapping):
                raise TypeError(
                    "Table.update expects a mapping of {row: {column: value}}"
                )
            for column in cells:
                if row not in self.values or column not in self.values[row]:
                    raise self.unknown_field(f"{row}.{column}")
        for row, cells in value.items():
            self.values[row].update(cells)

    def update_field(self, field: str, value: Any) -> None:
        row, _, column = field.partition(".")
        if row not in self.values or column not in self.values[row]:
            raise self.unknown_field(field)
        self.values[row][column] = value

    def _cell(self, value: Any) -> str:
        return self.format.format(value) if self.format else default_text(value)

    def to_json(self) -> JSON:
        return {
            row: {column: self._cell(value) for column, value in cells.items()}
            for row, cells in self.values.items()
        }

    def _fit(self, width: int) -> tuple[int, int]:
        """How many columns fit in ``width``, and how wide their cells are."""
        room = width - self.row_label_width - 4  # the label column, two borders
        # Each column takes its cell, a space either side and a border.
        smallest = min(self.cell_width, MIN_CELL_WIDTH)
        shown = min(max(room // (smallest + 3), 0), len(self.columns))
        if not shown:
            return 0, self.cell_width
        return shown, min(self.cell_width, room // shown - 3)

    def render(self, width: int) -> str:
        shown, cell_width = self._fit(width)
        columns = self.columns[:shown]
        widths = [self.row_label_width + 2] + [cell_width + 2] * shown

        def rule(left: str, middle: str, right: str) -> str:
            return left + middle.join("─" * w for w in widths) + right

        def line(first: str, cells: list[str]) -> str:
            first = " " + fit(first, self.row_label_width) + " "
            rest = [" " + fit(c.center(cell_width), cell_width) + " " for c in cells]
            return "│" + "│".join([first, *rest]) + "│"

        lines = [rule("┌", "┬", "┐"), line("", columns), rule("├", "┼", "┤")]
        for row in self.rows:
            lines.append(line(row, [self._cell(self.values[row][c]) for c in columns]))
        lines.append(rule("└", "┴", "┘"))
        if left := len(self.columns) - shown:
            lines.append(f"+ {left} more column{'s' if left != 1 else ''}")
        return "\n".join(lines)

    def describe(self) -> dict[str, JSON]:
        return {**super().describe(), "rows": self.rows, "columns": self.columns}


# A log line's level: its first word, after the time if it starts with one,
# in capitals as Python's logging and most loggers write it ("ERROR", or
# "ERROR:"). sightglass.js marks lines with the same rule (data-mode="log").
LEVEL = re.compile(
    r"^(?:\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?\s+)?"
    r"(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\b"
)
LEVELS = {
    "DEBUG": "debug",
    "INFO": "info",
    "WARNING": "warning",
    "WARN": "warning",
    "ERROR": "error",
    "CRITICAL": "error",
    "FATAL": "error",
}
# How warnings and errors are drawn in the terminal; other lines stay plain.
LEVEL_STYLES = {
    "warning": Style(fg="yellow"),
    "error": Style(fg="red", bold=True),
}


def level_of(line: str) -> str | None:
    """``"debug"``, ``"info"``, ``"warning"`` or ``"error"`` for a log line
    that starts with its level, else None."""
    found = LEVEL.match(line)
    return LEVELS[found.group(1)] if found else None


class LogMonitor(Element):
    """The most recent ``lines`` messages, newest last. A line that starts
    with a level (``WARNING ...``, ``12:00:03 ERROR: ...``) is shown in that
    level's colour; :class:`~sightglass.LogHandler` writes lines that way."""

    block = True

    def __init__(
        self,
        id: str,
        *,
        lines: int = 10,
        timestamp: bool = False,
        timestamp_format: str = "%H:%M:%S",
        label: str | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        if lines < 1:
            raise ValueError(f"lines must be at least 1, not {lines}")
        self.lines = lines
        self.timestamp = timestamp
        self.timestamp_format = timestamp_format
        self.entries: deque[str] = deque(maxlen=lines)

    def update(self, value: Any) -> None:
        message = str(value)
        if self.timestamp:
            message = f"{datetime.now().strftime(self.timestamp_format)} {message}"
        self.entries.append(message)

    def to_json(self) -> JSON:
        return "\n".join(self.entries)

    def render(self, width: int) -> str:
        return "\n".join(self._styled(fit(entry, width)) for entry in self.entries)

    @staticmethod
    def _styled(line: str) -> str:
        style = LEVEL_STYLES.get(level_of(line) or "")
        return style.apply(line) if style else line


def parse_bool(value: Any) -> bool:
    """Interpret device-style truthy values: 1/0, true/false, on/off, yes/no."""
    if isinstance(value, str):
        text = value.strip().lower()
        number = as_number(text)
        if number is not None:  # "0.0" is off, "2" is on, "nan" is blank: off
            return math.isfinite(number) and number != 0
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no", ""):
            return False
        raise ValueError(f"not a boolean: {value!r}")
    return bool(value)


LAMP = "●"
# How lamps and machine states are drawn in the terminal unless given a Style.
ON_STYLE = Style(fg="green", bold=True)
OFF_STYLE = Style(fg="red", bold=True)


class IndicatorLamp(Element):
    """An on/off indicator."""

    def __init__(
        self,
        id: str,
        *,
        label: str | None = None,
        on_style: Style | None = None,
        off_style: Style | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        self.on_style = on_style or ON_STYLE
        self.off_style = off_style or OFF_STYLE
        self.value = False

    def update(self, value: Any) -> None:
        self.value = parse_bool(value)

    def to_json(self) -> JSON:
        return self.value

    def render(self, width: int) -> str:
        style = self.on_style if self.value else self.off_style
        return f"{fit(self.label, self.label_width)} {style.apply(LAMP)}"


def parse_int(value: Any) -> int:
    """Parse an integer, accepting ``0x``/``0b`` prefixed strings."""
    if isinstance(value, str) and value.strip()[:2].lower() in ("0x", "0b"):
        return int(value.strip(), 0)
    return int(value)


class MachineState(Element):
    """Named on/off states packed into the bits of one integer.

    ``states[0]`` is bit 0 (least significant). The whole word is updated with
    an integer; a single state can be set via ``"<id>.<state>"``.
    """

    def __init__(
        self,
        id: str,
        *,
        states: Sequence[str],
        label: str | None = None,
        on_style: Style | None = None,
        off_style: Style | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        self.states = list(states)
        self.on_style = on_style or ON_STYLE
        self.off_style = off_style or OFF_STYLE
        self.bits = 0

    def update(self, value: Any) -> None:
        self.bits = parse_int(value)

    def update_field(self, field: str, value: Any) -> None:
        if field not in self.states:
            raise self.unknown_field(field)
        mask = 1 << self.states.index(field)
        self.bits = self.bits | mask if parse_bool(value) else self.bits & ~mask

    def as_dict(self) -> dict[str, bool]:
        return {state: bool(self.bits >> i & 1) for i, state in enumerate(self.states)}

    def to_json(self) -> JSON:
        return self.as_dict()

    def render(self, width: int) -> str:
        indent = self.label_width + 1
        lines, line = [], ""
        for state, on in self.as_dict().items():
            lamp = (self.on_style if on else self.off_style).apply(LAMP)
            item = f"{lamp} {state}"
            if line and indent + visible_len(line) + 2 + visible_len(item) > width:
                lines.append(line)
                line = ""
            line = f"{line}  {item}" if line else item
        lines.append(line)
        label = fit(self.label, self.label_width)
        return "\n".join(
            f"{label if i == 0 else ' ' * self.label_width} {text}"
            for i, text in enumerate(lines)
        )

    def describe(self) -> dict[str, JSON]:
        return {**super().describe(), "states": self.states}


class _Fields(Element):
    """An element of named values, set one by one (``"<id>.<field>"``) or by mapping."""

    def __init__(
        self,
        id: str,
        names: Sequence[str],
        *,
        label: str | None = None,
        format: TextFormat | None = None,
        border: bool = False,
    ):
        super().__init__(id, label=label, border=border)
        self.names = list(names)
        self.format = format
        self.values: dict[str, Any] = dict.fromkeys(self.names)

    def update(self, value: Any) -> None:
        if not isinstance(value, Mapping):
            raise TypeError(f"{type(self).__name__} {self.id!r} takes a mapping")
        for name, v in value.items():
            self.update_field(name, v)

    def update_field(self, field: str, value: Any) -> None:
        if field not in self.values:
            raise self.unknown_field(field)
        self.values[field] = value

    def _text(self, name: str) -> str:
        value = self.values[name]
        if value is None:
            return NO_VALUE
        return self.format.format(value) if self.format else default_text(value)

    def to_json(self) -> JSON:
        return {name: self._text(name) for name in self.names}


class Coordinate(_Fields):
    """A multi-axis position, e.g. X/Y/Z, set by a list or mapping. Axes are
    fields: ``"<id>.x"``, which is how text (curl, a pipe) sets them."""

    def __init__(
        self,
        id: str,
        *,
        axes: Sequence[str] = ("x", "y", "z"),
        label: str | None = None,
        units: str = "",
        format: TextFormat | None = None,
        style: Style | None = None,
        border: bool = False,
    ):
        super().__init__(
            id,
            axes,
            label=label,
            format=format or TextFormat(precision=4, force_sign=True),
            border=border,
        )
        self.axes = self.names
        self.units = units
        self.style = style

    def update(self, value: Any) -> None:
        if isinstance(value, Mapping):
            super().update(value)
        elif isinstance(value, (str, bytes, bytearray)):
            # list("1,2") is ["1", ",", "2"]: text would become one axis a
            # character. Text senders (curl, pipes, serial) set each axis.
            first = self.axes[0]
            raise TypeError(
                f"Coordinate {self.id!r} takes a list or a mapping, not text: "
                f"send each axis as {self.id}.{first}"
            )
        else:
            values = list(value)
            if len(values) != len(self.axes):
                raise ValueError(f"expected {len(self.axes)} values, got {len(values)}")
            self.values.update(zip(self.axes, values, strict=True))

    def _text(self, axis: str) -> str:
        text = super()._text(axis)
        if self.units and self.values[axis] is not None:
            return f"{text} {self.units}"
        return text

    def render(self, width: int) -> str:
        parts = [
            f"{axis.upper()}: {styled(self._text(axis), self.style)}"
            for axis in self.axes
        ]
        return f"{self.label} " + " ".join(parts)

    def describe(self) -> dict[str, JSON]:
        return {**super().describe(), "units": self.units, "axes": self.axes}


class Counters(_Fields):
    """A row of labelled numbers, e.g. submitted / done / failed.

    Fields are set one by one (``"<id>.done"``) or with a mapping. Integers
    show as integers unless ``format`` says otherwise.
    """

    def __init__(
        self,
        id: str,
        fields: Sequence[str],
        *,
        label: str | None = None,
        format: TextFormat | None = None,
        border: bool = False,
    ):
        super().__init__(id, fields, label=label, format=format, border=border)
        self.fields = self.names

    def render(self, width: int) -> str:
        parts = [f"{name} {self._text(name)}" for name in self.fields]
        return f"{self.label} " + "  ".join(parts)

    def describe(self) -> dict[str, JSON]:
        return {**super().describe(), "fields": self.fields}
