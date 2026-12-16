"""Decoders turn raw bytes from a source into updates (``{element_id: value}``).

There are two ways in. Stream sources (serial) call :meth:`Decoder.feed` with
whatever bytes arrived; the decoder buffers partial messages between calls, and
:meth:`Decoder.reset` on (re)connecting. Message sources (ZeroMQ, stdin, ``POST
/update``) call :meth:`Decoder.decode` with one complete message. Both return a
:class:`Decoded`: the updates, a list, with the lines the decoder couldn't
read in its ``unread``.

To support a new wire format, subclass :class:`LineDecoder` (one message per
text line, implementing ``_decode_line``) or :class:`Decoder` (anything else,
implementing ``_feed``).
"""

from __future__ import annotations

import json
import logging
import shlex
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)


class DecodeError(ValueError):
    """Raised by a decoder for a message it cannot interpret."""


class Unread(NamedTuple):
    """A line (or run of bytes) a decoder couldn't read."""

    number: int  # 1-based, within the chunk or message given
    reason: str
    data: bytes | str


class Decoded(list[dict[str, Any]]):
    """The updates a decoder read: a list of ``{id: value}``, with what it
    couldn't read in ``unread``."""

    def __init__(
        self, updates: Sequence[dict[str, Any]] = (), unread: Sequence[Unread] = ()
    ) -> None:
        super().__init__(updates)
        self.unread = list(unread)


class Decoder(ABC):
    """Turns bytes into updates: :meth:`feed` for a stream, :meth:`decode` for
    one message.

    Each line it can't read is counted and logged (rate-limited), unless
    ``quiet`` is set by a caller for whom unread lines are not refusals (the
    program's own output on stdin, a bad request); either way it is returned.
    """

    quiet = False

    def __init__(self) -> None:
        self.rejected = 0
        self._joined_mid_stream = False
        self._unread: list[Unread] = []

    @abstractmethod
    def _feed(self, data: bytes) -> list[dict[str, Any]]:
        """Consume the next chunk of a byte stream.

        Returns the updates completed by this chunk; incomplete trailing data is
        kept for the next call. Calls ``_reject`` for what it can't read.
        """

    def _decode(self, message: bytes) -> list[dict[str, Any]]:
        self.clear()
        try:
            return self._feed(message)
        finally:
            self.clear()

    def feed(self, data: bytes) -> Decoded:
        """Consume the next chunk of a byte stream.

        Returns the updates completed by this chunk, and in ``unread`` what it
        couldn't read; incomplete trailing data is kept for the next call.
        """
        self._unread = []
        updates = self._feed(data)
        return Decoded(updates, self._unread)

    def decode(self, message: bytes) -> Decoded:
        """Decode one complete message (not part of a stream)."""
        self._unread = []
        updates = self._decode(message)
        return Decoded(updates, self._unread)

    def reset(self) -> None:
        """Start over, e.g. after (re)connecting: discard buffered partial data.

        A stream is usually joined mid-message, so the first message rejected
        after a reset is expected and only logged at DEBUG.
        """
        self.clear()
        self._joined_mid_stream = True

    def clear(self) -> None:  # noqa: B027 - optional hook for decoders that buffer
        """Discard buffered partial data."""

    def _reject(self, reason: str, data: bytes | str, number: int = 1) -> None:
        self._unread.append(Unread(number, reason, data))
        if self.quiet:
            return
        if self._joined_mid_stream:
            self._joined_mid_stream = False
            logger.debug(
                "%s skipped a partial first message: %.60r", type(self).__name__, data
            )
            return
        # Log the 1st, 10th, 100th, ... problem so a noisy link can't flood the log.
        self.rejected += 1
        if str(self.rejected).rstrip("0") == "1":
            logger.warning(
                "%s rejected %d message(s) so far; latest: %s (%.60r)",
                type(self).__name__,
                self.rejected,
                reason,
                data,
            )
        else:
            logger.debug("%s rejected %.60r: %s", type(self).__name__, data, reason)


class LineDecoder(Decoder):
    """Base for text protocols with one message per line."""

    max_line_length = 4096

    def __init__(self, encoding: str = "utf-8") -> None:
        super().__init__()
        self.encoding = encoding
        self._buffer = bytearray()

    @abstractmethod
    def _decode_line(self, line: str) -> dict[str, Any]:
        """Decode one line (without its line ending). Raise DecodeError if invalid."""

    def _feed(self, data: bytes) -> list[dict[str, Any]]:
        self._buffer += data
        *lines, rest = self._buffer.split(b"\n")
        if len(rest) > self.max_line_length:
            self._reject("line too long", bytes(rest[:60]), len(lines) + 1)
            rest = bytearray()
        self._buffer = rest
        return self._decode_lines(lines)

    def _decode(self, message: bytes) -> list[dict[str, Any]]:
        return self._decode_lines(message.split(b"\n"))

    def clear(self) -> None:
        self._buffer.clear()

    def _decode_lines(
        self, lines: list[bytes] | list[bytearray]
    ) -> list[dict[str, Any]]:
        updates = []
        for number, raw in enumerate(lines, 1):
            line = raw.decode(self.encoding, errors="replace").strip()
            if not line:
                continue
            try:
                update = self._decode_line(line)
            except DecodeError as error:
                self._reject(str(error), line, number)
                continue
            self._joined_mid_stream = False
            if update:
                updates.append(update)
        return updates


class CsvDecoder(LineDecoder):
    """Comma-separated values in a fixed order: ``"1.5,-2.0,OK"``.

    Lines with the wrong number of fields (typically a partial first line after
    connecting) are rejected. Empty fields leave their element unchanged.
    """

    def __init__(
        self,
        fields: Sequence[str],
        *,
        separator: str = ",",
        encoding: str = "utf-8",
    ) -> None:
        super().__init__(encoding)
        if isinstance(fields, str) or not all(isinstance(f, str) for f in fields):
            raise ValueError("fields: wants a list of names")
        self.fields = [field.strip() for field in fields]
        if not self.fields:
            raise ValueError("fields: needs at least one name")
        for number, field in enumerate(self.fields, 1):
            if not field:  # its values would go to the id ""
                raise ValueError(f"field {number} has no name")
        if not separator:
            raise ValueError("separator: must not be empty")
        self.separator = separator

    def _decode_line(self, line: str) -> dict[str, Any]:
        values = line.split(self.separator)
        if len(values) != len(self.fields):
            raise DecodeError(f"expected {len(self.fields)} fields, got {len(values)}")
        return {
            id: value.strip()
            for id, value in zip(self.fields, values, strict=True)
            if value.strip()
        }


class KeyValueDecoder(LineDecoder):
    """Values by name, one or more per line.

    - ``"X.velocity 12.5"``: the id, a space, then the rest of the line as the
      value, which may contain spaces (``"log Motor 2 stalled"``).
    - ``"speed=3"`` or several pairs, logfmt style:
      ``"progress=5 rate=18.6 status=\"two words\""``.
    """

    def _decode_line(self, line: str) -> dict[str, Any]:
        if pairs := parse_pairs(line):
            return pairs
        key, _, value = line.partition(" ")
        if not key or not value.strip():
            raise DecodeError("expected '<id> <value>' or '<id>=<value>'")
        return {key: value.strip()}


def parse_pairs(line: str) -> dict[str, str] | None:
    """Parse ``key=value`` pairs (values may be double-quoted), or return None
    unless every word on the line is such a pair."""
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""  # keep backslashes, e.g. in Windows paths
    try:
        words = list(lexer)
    except ValueError:  # unbalanced quotes: not a list of pairs
        return None
    pairs = {}
    for word in words:
        key, sep, value = word.partition("=")
        if not sep or not key or any(c.isspace() for c in key):
            return None
        pairs[key] = value
    return pairs or None


class JsonDecoder(LineDecoder):
    """One JSON object per line. Nested objects address groups and fields:
    ``{"X": {"velocity": 1.5}}`` updates ``"X.velocity"``."""

    def _decode_line(self, line: str) -> dict[str, Any]:
        try:
            data = json.loads(line)
        except json.JSONDecodeError as error:
            raise DecodeError(f"invalid JSON: {error}") from None
        if not isinstance(data, dict):
            raise DecodeError("expected a JSON object")
        return flatten(data)


class JsonOrPairsDecoder(LineDecoder):
    """A line is a JSON object (``{"progress": 5}``) or made up entirely of
    ``key=value`` pairs (``progress=5 status="loading data"``); what stdin
    reads when no other decoder is given."""

    def _decode_line(self, line: str) -> dict[str, Any]:
        if line.startswith("{"):
            return JsonDecoder()._decode_line(line)
        if pairs := parse_pairs(line):
            return pairs
        raise DecodeError("expected a JSON object or key=value pairs")


def flatten(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """``{"X": {"velocity": 1.5}}`` to ``{"X.velocity": 1.5}``."""
    flat: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if isinstance(value, Mapping) and value:
            flat.update(flatten(value, f"{path}."))
        else:
            flat[path] = value
    return flat


def _byte(key: object) -> int:
    """A frame id from a number, or text such as ``" 1"`` (a flag or TOML key)."""
    if isinstance(key, int) and not isinstance(key, bool):
        return key
    try:
        if isinstance(key, str):
            return int(key.strip())
    except ValueError:
        pass
    raise ValueError(f"byte {key!r} is not a number, as BYTE=NAME wants")


class BinaryFrameDecoder(Decoder):
    """The compact binary protocol used by microcontroller firmware::

        0xAA | id | type | value | n | param_1 ... param_n | 0xFF

    ``type`` is ``0x01`` for a little-endian int32 fixed-point number (divided
    by ``scale``) or ``0x02`` for a NUL-terminated UTF-8 string. ``id`` and the
    params are single bytes, translated to names through ``names`` (unknown
    bytes become their decimal value). The update key is the id's name followed
    by the params' names, joined with ``"."``, so params can address a field:
    id ``status`` with params ``(motor1, speed)`` updates ``"status.motor1.speed"``.

    Corrupt frames are skipped and decoding resumes at the next start byte.
    """

    START = 0xAA
    END = 0xFF
    FIXED_POINT = 0x01
    STRING = 0x02
    MAX_STRING = 255

    def __init__(
        self, names: Mapping[int, str] | None = None, scale: float = 1000
    ) -> None:
        super().__init__()
        if names is not None and not isinstance(names, Mapping):
            raise ValueError("names: wants a table of byte = name, as BYTE=NAME")
        self.names: dict[int, str] = {}
        for key, name in (names or {}).items():
            byte = _byte(key)
            if not 0 <= byte <= 255:  # a frame's id is one byte: never matched
                raise ValueError(f"byte {byte} is not from 0 to 255")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"byte {byte} has no name")
            self.names[byte] = name.strip()
        if not isinstance(scale, int | float) or isinstance(scale, bool) or not scale:
            raise ValueError("scale: must be a number other than 0")
        self.scale = scale
        self._buffer = bytearray()

    def clear(self) -> None:
        self._buffer.clear()

    def _feed(self, data: bytes) -> list[dict[str, Any]]:
        buffer = self._buffer
        buffer += data
        updates = []
        while buffer:
            start = buffer.find(self.START)
            if start < 0:
                self._reject("bytes outside a frame", bytes(buffer))
                buffer.clear()
                break
            if start > 0:
                self._reject("bytes outside a frame", bytes(buffer[:start]))
                del buffer[:start]
            try:
                frame = self._parse(buffer)
            except DecodeError as error:
                self._reject(str(error), bytes(buffer[:16]))
                del buffer[:1]  # resynchronise on the next start byte
                continue
            if frame is None:
                break  # incomplete; wait for more data
            update, length = frame
            self._joined_mid_stream = False
            updates.append(update)
            del buffer[:length]
        return updates

    def _parse(self, buf: bytearray) -> tuple[dict[str, Any], int] | None:
        """Parse the frame at the start of ``buf``: (update, frame length), or
        None if ``buf`` doesn't hold the whole frame yet."""
        if len(buf) < 3:
            return None
        element, kind, i = buf[1], buf[2], 3
        value: float | str
        if kind == self.FIXED_POINT:
            if len(buf) < i + 4:
                return None
            value = int.from_bytes(buf[i : i + 4], "little", signed=True) / self.scale
            i += 4
        elif kind == self.STRING:
            end = buf.find(0, i, i + self.MAX_STRING + 1)
            if end < 0:
                if len(buf) - i > self.MAX_STRING:
                    raise DecodeError("unterminated string")
                return None
            value = buf[i:end].decode("utf-8", errors="replace")
            i = end + 1
        else:
            raise DecodeError(f"unknown value type 0x{kind:02X}")
        if len(buf) < i + 1:
            return None
        count = buf[i]
        i += 1
        if len(buf) < i + count + 1:
            return None
        params = buf[i : i + count]
        i += count
        if buf[i] != self.END:
            raise DecodeError(f"expected end byte 0x{self.END:02X}, got 0x{buf[i]:02X}")
        key = ".".join(self._name(b) for b in (element, *params))
        return {key: value}, i + 1

    def _name(self, byte: int) -> str:
        return self.names.get(byte, str(byte))
