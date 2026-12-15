"""``sightglass``: show live values without writing any code.

my_program | sightglass                     # key=value or JSON lines on stdout
sightglass                                  # then: curl -d 'temp=21.5' .../update
sightglass --serial auto --csv temp,humidity
sightglass --zmq tcp://localhost:5556
sightglass --ads 5.12.34.56.1.1 --vars 'MAIN.*'
sightglass --rest http://localhost:8000/metrics
sightglass --config dashboard.toml
sightglass --demo
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import re
import sys
from collections.abc import Sequence
from importlib import resources
from typing import Any

from . import __version__
from .decoders import (
    BinaryFrameDecoder,
    CsvDecoder,
    Decoder,
    JsonDecoder,
    KeyValueDecoder,
)
from .history import History
from .monitor import (
    MAX_ELEMENTS,
    THEMES,
    TITLE,
    WRITES_ENV,
    Monitor,
    Output,
    Source,
)
from .sources.stdin import StdinSource

EXAMPLES = """\
examples:
  my_program | sightglass               pipe a program's output: lines like
                                         "progress=5 status=running" or JSON
                                         objects become values; other lines are
                                         printed as usual
  sightglass                            then POST values from anything:
                                         curl -d temp=21.5 localhost:8080/update
  sightglass --serial auto --csv temperature,humidity
  sightglass --serial /dev/ttyUSB0 --binary 1=X,2=Y,10=velocity
  sightglass --zmq tcp://localhost:5556
  sightglass --zmq tcp://*:5557 --pull  receive from PUSH sockets (none are lost)
  sightglass --ads 5.12.34.56.1.1 --vars 'MAIN.*,GVL.fTemperature'
                                        a Beckhoff PLC over ADS
  sightglass --ads plc.toml             the PLC, variables and types in a file
  sightglass --rest http://localhost:8000/metrics --rest-interval 2
                                        poll a JSON REST endpoint (repeat --rest
                                        for more); ids start with its last path
                                        segment: metrics.process.memory_mb
  sightglass --config dashboard.toml    a dashboard described by a file: where
                                        the values come from and what to plot
  sightglass --demo                     simulated data, every kind of element
  sightglass --demo launch --open       the showcase: a rocket launch, live
  sightglass --demo launch --terminal   ... drawn in the terminal too
  sightglass --demo plot --open         100 waveforms at 20 Hz, plotted against time
  sightglass --demo load --open         a fake PLC's 1000 signals over ADS, measured
"""


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sightglass",
        description="Live dashboard for values from your program, a device, or "
        "anything that can make an HTTP request.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "--guide",
        action="store_true",
        help="print a concise guide to building monitors (written for AI coding "
        "agents) and exit",
    )

    inputs = p.add_argument_group(
        "inputs (stdin is read when it's a pipe; the dashboard also accepts "
        "POST /update)"
    )
    inputs.add_argument("--serial", metavar="PORT", help='serial device, or "auto"')
    inputs.add_argument(
        "--baudrate", type=int, default=115200, help="(default: 115200)"
    )
    message_format = inputs.add_mutually_exclusive_group()
    message_format.add_argument(
        "--csv",
        metavar="FIELDS",
        help="the --serial or --zmq device sends comma-separated values, in this "
        "order (default: key=value pairs)",
    )
    message_format.add_argument(
        "--json", action="store_true", help="it sends JSON objects, one per message"
    )
    message_format.add_argument(
        "--binary",
        metavar="NAMES",
        help="it sends binary frames; NAMES gives each id byte's name, "
        "e.g. 1=X,10=velocity",
    )
    inputs.add_argument("--zmq", metavar="ENDPOINT", help="receive ZeroMQ messages")
    inputs.add_argument(
        "--pull",
        action="store_true",
        help="with --zmq: bind a PULL socket instead of SUB",
    )
    inputs.add_argument(
        "--ads",
        metavar="PLC",
        help="a Beckhoff TwinCAT PLC over ADS: its AMS net id or address, "
        "optionally :port (default 851), or an interface file (.toml)",
    )
    inputs.add_argument(
        "--vars",
        metavar="NAMES",
        help="with --ads: PLC variables to show, comma-separated; * matches any "
        "characters, e.g. 'MAIN.*,GVL.fTemperature'",
    )
    inputs.add_argument(
        "--allow-writes",
        action="store_true",
        help="with an --ads interface file: write values sent to variables marked "
        f"write = true to the PLC (needs --token, and {WRITES_ENV}=1 in the "
        "environment)",
    )
    inputs.add_argument(
        "--rest",
        metavar="URL",
        action="append",
        help="poll a URL that answers GET with JSON; repeat for several. Ids are "
        "the JSON's names, dotted, after the URL's last path segment",
    )
    inputs.add_argument(
        "--rest-interval",
        type=float,
        default=1.0,
        metavar="SECONDS",
        help="with --rest: time between polls (default: 1)",
    )
    inputs.add_argument(
        "--rest-header",
        metavar="'NAME: VALUE'",
        action="append",
        help="with --rest: send this header with every request, e.g. an API key "
        "(repeatable)",
    )
    inputs.add_argument(
        "--config",
        metavar="FILE",
        help="a dashboard described by a TOML file: its sources, and the "
        "panels that show them (see the README); replaces the other inputs",
    )
    inputs.add_argument(
        "--list",
        action="store_true",
        help="read the sources once (a --config file's too), print each id with "
        "its value, and exit: the ids to write a config file with",
    )
    inputs.add_argument(
        "--demo",
        nargs="?",
        const="elements",
        choices=["elements", "launch", "plot", "load"],
        metavar="launch|plot|load",
        help="show simulated data: every kind of element on the generic page; "
        "with 'launch', a rocket launch on a hand-built page, fed by three "
        "programs; with 'plot', 100 waveforms at 20 Hz on value-vs-time plots; "
        "with 'load', 1000 signals of a fake PLC read over ADS at 20 Hz, and what "
        "that costs (needs the ads extra)",
    )

    display = p.add_argument_group("display")
    display.add_argument("--port", type=int, default=8080, help="(default: 8080)")
    display.add_argument(
        "--host",
        default="127.0.0.1",
        help="interface to listen on; 0.0.0.0 allows other machines",
    )
    display.add_argument("--title", default=TITLE, help="page heading")
    display.add_argument(
        "--theme",
        choices=THEMES,
        default=THEMES[0],
        help="the page's look unless a viewer switches (default: classic)",
    )
    display.add_argument(
        "--open", action="store_true", help="open the dashboard in a browser"
    )
    display.add_argument("--token", help="require this token to POST /update")
    display.add_argument(
        "--stale-after",
        type=float,
        metavar="SECONDS",
        help="dim values when no data has arrived for this long",
    )
    display.add_argument(
        "--debug",
        action="store_true",
        help="in the signals view (`), show whether the sources and the page "
        "keep up: polls a second, frames a second, waits",
    )
    display.add_argument(
        "--max-elements",
        type=int,
        default=MAX_ELEMENTS,
        metavar="N",
        help=f"the most ids that get a display of their own (default: {MAX_ELEMENTS}); "
        "raise it for a PLC with more variables",
    )
    display.add_argument(
        "--history",
        type=float,
        metavar="SECONDS",
        help="keep this long of every numeric value for plots (GET /history)",
    )
    display.add_argument(
        "--terminal",
        action="store_true",
        help="draw in this terminal instead of serving a web page "
        "(log messages go to sightglass.log)",
    )
    display.add_argument("-v", "--verbose", action="store_true", help="log more detail")
    return p


def build(args: argparse.Namespace) -> tuple[Monitor, list[Source], list[Output]]:
    """The monitor, sources and outputs the arguments describe."""
    if args.config:
        return config_build(args)
    sources: list[Source] = []
    from . import demo

    if args.demo:
        sources.append(demo.source())
    if args.stale_after is not None and not (
        args.stale_after > 0 and math.isfinite(args.stale_after)
    ):
        raise ValueError("--stale-after must be a positive number of seconds")
    settings: dict[str, Any] = {"max_elements": args.max_elements}
    if args.history is not None:
        settings["history"] = History(args.history)
    try:
        monitor = demo.build_monitor(**settings) if args.demo else Monitor(**settings)
    except ValueError as error:
        raise ValueError(str(error).replace("max_elements", "--max-elements")) from None

    given = next((f for f in ("csv", "json", "binary") if getattr(args, f)), None)
    if given and not (args.serial or args.zmq):
        raise ValueError(
            "--csv, --json and --binary describe a --serial or --zmq device's messages"
        )
    if given and args.serial and args.zmq:
        raise ValueError(
            f"--{given} describes one device; with --serial and --zmq use --config, "
            "which gives each its own decoder"
        )

    if args.serial:
        from . import SerialSource

        sources.append(
            SerialSource(args.serial, baudrate=args.baudrate, decoder=decoder(args))
        )

    if args.zmq:
        from . import ZmqSource

        pattern = "pull" if args.pull else "sub"
        sources.append(ZmqSource(args.zmq, decoder=decoder(args), pattern=pattern))
    elif args.pull:
        raise ValueError("--pull goes with --zmq")

    if args.ads:
        sources.append(ads_source(args))
    elif args.vars or args.allow_writes:
        raise ValueError("--vars and --allow-writes go with --ads")

    if args.rest:
        sources.append(rest_source(args))
    elif args.rest_header or args.rest_interval != 1.0:
        raise ValueError("--rest-interval and --rest-header go with --rest")

    if (
        sys.stdin is not None
        and not sys.stdin.isatty()
        and not (args.demo or args.list)
    ):
        stdin = StdinSource(echo=not args.terminal)
        stdin.on_end = lambda: _input_ended(stdin)
        sources.append(stdin)

    outputs: list[Output] = []
    if args.terminal:
        from .terminal import TerminalDisplay

        outputs.append(TerminalDisplay())
    else:
        from . import WebDashboard

        outputs.append(
            WebDashboard(
                host=args.host,
                port=args.port,
                title=args.title,
                theme=args.theme,
                token=args.token,
                stale_after=args.stale_after,
                debug=args.debug,
                open_browser=args.open,
            )
        )
    return monitor, sources, outputs


def config_build(
    args: argparse.Namespace,
) -> tuple[Monitor, list[Source], list[Output]]:
    """The dashboard a config file describes, on the page the file's panels make."""
    from .dashboard import load

    elsewhere = {
        "--serial": args.serial,
        "--csv": args.csv,
        "--json": args.json,
        "--binary": args.binary,
        "--zmq": args.zmq,
        "--pull": args.pull,
        "--ads": args.ads,
        "--vars": args.vars,
        "--allow-writes": args.allow_writes,
        "--rest": args.rest,
        "--rest-interval": args.rest_interval != 1.0,
        "--rest-header": args.rest_header,
        "--demo": args.demo,
        "--terminal": args.terminal,
        "--title": args.title != TITLE,
        "--theme": args.theme != THEMES[0],
        "--stale-after": args.stale_after is not None,
        "--history": args.history is not None,
        "--max-elements": args.max_elements != MAX_ELEMENTS,
    }
    if given := [flag for flag, value in elsewhere.items() if value]:
        raise ValueError(
            f"--config describes the whole dashboard; drop {', '.join(given)} "
            "(the file says what the dashboard shows and how it looks; the "
            "command line only where it runs: --host, --port, --token, --open, "
            "--debug)"
        )
    dashboard = load(args.config)
    if not dashboard.sources:
        print(
            f"sightglass: {args.config} has no [[source]]; send values with "
            "POST /update, Client or curl",
            file=sys.stderr,
        )
    web = dashboard.web(
        host=args.host,
        port=args.port,
        token=args.token,
        debug=args.debug,
        open_browser=args.open,
    )
    outputs: list[Output] = [web]
    if audit := dashboard.audit():
        outputs.append(audit)
    return dashboard.monitor(), dashboard.sources, outputs


def launch(args: argparse.Namespace) -> None:
    """The launch demo: its own page and data, until Ctrl+C."""
    _own_page_demo(args)
    from .launch import run

    run(
        host=args.host,
        port=args.port,
        open_browser=args.open,
        terminal=args.terminal,
        theme=args.theme,
    )


def plot(args: argparse.Namespace) -> None:
    """The plot demo: its own page and data, until Ctrl+C."""
    _own_page_demo(args, terminal=False)
    from .plot import run

    run(host=args.host, port=args.port, open_browser=args.open, theme=args.theme)


def load(args: argparse.Namespace) -> None:
    """The load demo: a fake PLC read over ADS, until Ctrl+C."""
    _own_page_demo(args, terminal=False)
    from .load import run

    run(host=args.host, port=args.port, open_browser=args.open, theme=args.theme)


def _own_page_demo(args: argparse.Namespace, *, terminal: bool = True) -> None:
    """Refuse options that a demo with its own page and data would ignore."""
    ignored = {
        "--serial": args.serial,
        "--csv": args.csv,
        "--json": args.json,
        "--binary": args.binary,
        "--zmq": args.zmq,
        "--pull": args.pull,
        "--config": args.config,
        "--ads": args.ads,
        "--rest": args.rest,
        "--vars": args.vars,
        "--allow-writes": args.allow_writes,
        "--title": args.title != TITLE,
        "--token": args.token,
        "--stale-after": args.stale_after,
        "--debug": args.debug,
        "--history": args.history is not None,
        "--max-elements": args.max_elements != MAX_ELEMENTS,
        "--terminal": args.terminal and not terminal,
    }
    if given := [flag for flag, value in ignored.items() if value]:
        raise ValueError(
            f"--demo {args.demo} has its own page and data; drop {', '.join(given)}"
        )


def guide() -> str:
    """The agent guide shipped with the package (GUIDE.md)."""
    return resources.files("sightglass").joinpath("GUIDE.md").read_text("utf-8")


def _input_ended(stdin: StdinSource) -> None:
    if not stdin.lines_read:  # e.g. started with </dev/null: nothing to report
        return
    print(
        "sightglass: input ended; still showing the last values (Ctrl+C to quit)",
        file=sys.stderr,
        flush=True,
    )


REST_FLAGS = {
    "url": "--rest",
    "interval": "--rest-interval",
    "headers": "--rest-header",
}


def rest_source(args: argparse.Namespace) -> Source:
    from urllib.parse import urlsplit

    from . import Endpoint, RestSource

    def refused(error: ValueError) -> ValueError:
        """``error`` from a source's own checks, with the flag that set it."""
        name = str(error).partition(":")[0]
        return ValueError(f"{REST_FLAGS.get(name, '--rest')}: {error}")

    headers = {}
    for header in args.rest_header or []:
        name, sep, value = header.partition(":")
        if not sep:
            raise ValueError(f"--rest-header wants 'NAME: VALUE', not {header!r}")
        headers[name.strip()] = value.strip()
    try:
        endpoints = [
            Endpoint(url, prefix=urlsplit(url).path.rstrip("/").rpartition("/")[2])
            for url in args.rest
        ]
        return RestSource(*endpoints, interval=args.rest_interval, headers=headers)
    except ValueError as error:
        raise refused(error) from None


ADS_FLAGS = {"target": "--ads", "variables": "--vars", "allow_writes": "--allow-writes"}


def ads_source(args: argparse.Namespace) -> Source:
    interface_file = args.ads.endswith(".toml")
    if interface_file and args.vars:
        raise ValueError("--vars goes with a PLC address; list them in the file")
    # the token belongs to the web dashboard, not to AdsSource
    if interface_file and args.allow_writes and not args.token:
        raise ValueError(
            "--allow-writes needs --token, so only programs that have the token "
            "can write to the PLC"
        )

    from . import AdsSource  # needs pyads

    try:
        if interface_file:
            return AdsSource.from_file(args.ads, allow_writes=args.allow_writes)
        return AdsSource(
            args.ads, split_names(args.vars or ""), allow_writes=args.allow_writes
        )
    except ValueError as error:
        name = str(error).partition(":")[0]
        if not interface_file and name == "variables" and not args.vars:
            raise ValueError(
                "--ads needs --vars naming what to show, e.g. --vars 'MAIN.*'"
            ) from None
        if not interface_file and name == "allow_writes":
            raise ValueError(
                "--allow-writes needs an interface file marking the variables to write"
            ) from None
        raise ValueError(f"{ADS_FLAGS.get(name, '--ads')}: {error}") from None


def split_names(text: str) -> list[str]:
    """Comma-separated PLC names; commas inside [] are array indexes."""
    return [name.strip() for name in re.split(r",(?![^\[]*\])", text) if name.strip()]


def decoder(args: argparse.Namespace) -> Decoder:
    """How a --serial or --zmq device's messages become values."""
    if args.csv:
        try:
            return CsvDecoder([name.strip() for name in args.csv.split(",")])
        except ValueError as error:
            raise ValueError(f"--csv {args.csv}: {error}") from None
    if args.json:
        return JsonDecoder()
    if args.binary:
        names = {}
        for pair in args.binary.split(","):
            byte, sep, name = pair.partition("=")
            if not sep or not byte.strip().isdigit():
                raise ValueError(f"--binary expects BYTE=NAME pairs, got {pair!r}")
            names[int(byte)] = name.strip()
        try:
            return BinaryFrameDecoder(names)
        except ValueError as error:
            raise ValueError(f"--binary {args.binary}: {error}") from None
    return KeyValueDecoder()


def list_ids(sources: Sequence[Source], wait: float = 10.0) -> dict[str, object]:
    """The ids the sources make and their values, from one read of each."""
    if not sources:
        raise ValueError(
            "--list needs a source: --rest, --ads, --serial, --zmq or --config"
        )

    async def first(source: Source) -> dict[str, object]:
        snapshot = getattr(source, "snapshot", None)
        if snapshot is not None:
            return await snapshot()
        updates = source.updates()
        try:
            async with asyncio.timeout(wait):
                batch = await anext(updates)
        except TimeoutError:
            raise ValueError(f"{source!r} sent nothing in {wait:g} s") from None
        finally:
            await updates.aclose()
        found: dict[str, object] = {}
        for update in batch:
            found.update(update)
        return found

    async def every() -> dict[str, object]:
        found: dict[str, object] = {}
        for source in sources:
            found.update(await first(source))
        return found

    try:
        return asyncio.run(every())
    except Exception as error:
        if type(error).__name__ == "Failed":  # sources._poll, which needs aiohttp
            raise ValueError(str(error)) from None
        raise


def print_ids(values: dict[str, object]) -> None:
    for name, value in values.items():
        print(f"{name} = {'null' if value is None else value}")


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.guide:
        print(guide(), end="")
        return 0
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
        # The terminal display would be drawn over any log output.
        filename="sightglass.log" if args.terminal else None,
    )
    try:
        if not 0 <= args.port <= 65535:  # bind() would raise OverflowError
            raise ValueError("--port must be from 0 to 65535")
        if args.demo == "launch":
            launch(args)
        elif args.demo == "plot":
            plot(args)
        elif args.demo == "load":
            load(args)
        elif args.list:
            if args.demo:
                raise ValueError("--list reads real sources, not --demo")
            print_ids(list_ids(build(args)[1]))
        else:
            monitor, sources, outputs = build(args)
            monitor.serve(sources=sources, outputs=outputs)
    except (ImportError, OSError, ValueError) as error:
        print(error_message(error, args.port), file=sys.stderr)
        return 1
    return 0


def error_message(error: Exception, port: int) -> str:
    """A setup error as one line, with a free port to try if ``port`` is taken."""
    message = error.strerror if isinstance(error, OSError) else None
    message = message or str(error)
    if "already in use" in message:
        message += f", e.g. --port {port + 1}"
    return f"sightglass: error: {message}"


if __name__ == "__main__":
    sys.exit(main())
