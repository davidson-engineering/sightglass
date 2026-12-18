# Changelog

What changed in each release, for people who use sightglass. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions
follow [Semantic Versioning](https://semver.org/). Releases before 0.6.0 are
described on the project's GitHub releases page.

## [Unreleased]

## [0.7.0] - 2026-12-17

### Breaking

- A decoder of your own written for `docs/extending.md` must rename its methods: a `Decoder` subclass implements `_feed` in place of `feed`, and a `LineDecoder` subclass `_decode_line` in place of `decode_line`. Callers still use `feed` and `decode`, which now return the updates together with the lines they couldn't read (`.unread`).

### Added

- `JsonOrPairsDecoder`, the format a pipe into `sightglass` reads by default: a JSON object, or `key=value` pairs, per line.
- `SourceError`, which a source raises for a failure it can explain (`--list` reports it as one line), and the protocols `Declaring` (`elements`), `Polling` (`feeds`), `Listable` (`snapshot`) and `Writable` (`claims` and `write`), naming what a source may also do. A source still inherits from nothing: having the methods is enough.

### Changed

- A `Monitor`'s `max_elements` and `history` are set when it is made; setting either after `start()`, `run()` or `serve()` raises `RuntimeError` naming it, and `Monitor(max_elements=...)` below 1 raises `ValueError` (a config file's `max_elements = 0.5` is refused too). `history=` also takes a `History`.
- Pages are sent a `Sparkline`'s new points, not its whole list, each time it changes: for 1000 sparklines of 300 points, 56 KB a frame instead of 1.91 MB. Bindings and `monitor:update` still get the whole list, so pages need no change.

### Fixed

- `POST /update` with a line it can't read answers 400 naming the line's number and why, and applies nothing from that request.
- An element setting that is NaN or an infinity (`ProgressBar(total=...)`, `RangeBar(min=..., max=...)`, a `scale`, a `Sparkline`'s `interval`) raises `ValueError` naming it when the element is made. Before, every page opened afterwards froze with no error. If sending to a page fails for any other reason, the page now shows it is disconnected instead of freezing.
- A lamp or `data-mode="state"` binding reads text that is a number by its value: `"0.0"` and `" -0 "` are off, `"2"` is on. Before, any such text but `"0"` lit the lamp.
- `Table.update` given a row that isn't a mapping, or a column the table doesn't have, rejects the whole update without changing any cell. Before, it raised out of `Monitor.update` and could leave the table half updated.
- A `Client` warns once per outage that it is dropping updates, then says how many it dropped when the dashboard is back, and how many were unsent or dropped when it closes.
- A terminal box whose title is wider than the box shortens the title instead of drawing its top line past the right edge.
- `sightglass --demo launch` starts its feeder processes on Python 3.14 and later on Linux, where the new default way of starting them needs a Unix socket some sandboxes refuse.
- An ADS source's options are checked in `AdsSource` and `AdsSource.from_file`, whatever they come from: each `ValueError` starts with the option's name (`target: expected an AMS net id ...`, `variables:`, `interval:`, `timeout:`, `allow_writes: needs a variable marked write = true`). `--allow-writes` needing `--token` stays a command-line rule, and a config file never writing to a PLC stays the loader's.
- An InfluxDB source's options are checked in `InfluxSource`, whatever they come from: each `ValueError` starts with the option's name (`bucket: give a bucket, or a query (...)`), for `url`, `org`, `token`, text, list and table options and `interval`, `timeout` and `window`. A config file adds `[[source]] N:` and takes every `InfluxSource` argument as a key.
- A config file's REST `url` without `http://` or `https://` (`url = "localhost:8000"`), or an empty one, fails to load with one line naming the `[[source]]`, as `--rest` already refused it. `Endpoint` and `RestSource` raise `ValueError` for the same, and for an `accept`, `include`, `exclude`, `rate` or `headers` of the wrong kind, each message starting with the option's name (`url: wants an http:// or https:// URL`). A config file takes every `Endpoint` field as a key, and the command line adds the flag to the same messages.
- An update with an empty id, or an id with an empty part between dots (`""`, `x.`, `.y`, `a..b`), no longer stops a dashboard fed through a pipe, or makes `POST /update` answer 500. The id is rejected and counted, as an id `strict` refuses is, and the rest of the update still applies.
- A config file's `trend` panel with an id containing a space, such as `ids = ["CPU Temp"]`, fails to load with one line naming the panel. Before, it loaded and plotted nothing, because a page's `data-plot` separates ids with spaces.
- `TextFormat` with a negative `precision` or `width`, and `LogMonitor` with `lines` below 1, raise `ValueError` when made. Before, the format failed on every value it was given, and the log showed nothing.
- `--config` names a file it can't read (`can't read nope.toml: No such file or directory`), and a REST source's bad `interval` names its `[[source]]` once, not twice.
- A config file's `binary` decoder with a byte outside 0 to 255 or an empty name, or a `csv` decoder with an empty field, fails to load with one line naming the `[[source]]`, with the same message as `--binary` and `--csv`; a byte key with spaces (`" 1 "`) now works, and `names = {}` is accepted as `BinaryFrameDecoder()` accepts it. `CsvDecoder` and `BinaryFrameDecoder` check all their options (a byte that isn't a number, a non-text name, an empty `separator`, a `scale` of 0), each message starting with what is wrong, and strip spaces from names.
- Values that could never work are refused at start, in one line naming the option: `--binary` with a byte outside 0 to 255 or an empty name, `--csv` with an empty field name, and `--stale-after` of 0 or less. `CsvDecoder`, `BinaryFrameDecoder` and `WebDashboard(stale_after=...)` raise `ValueError` for the same, so config files and Python callers get the same checks.
- `sightglass --port` outside 0 to 65535 (with `--config` or `--demo` too) prints one error line instead of a traceback, and `WebDashboard(port=...)` raises `ValueError` for one.
- `LogHandler` sends a logged exception as one line ending with its error, `ERROR job 42 failed (KeyError: 'missing')`, instead of the whole traceback, which filled a log panel with stack frames and cut the error off in the terminal. A message of several lines is joined into one. The program's other log handlers still get the traceback.
- A `Client` whose dashboard comes back after an outage now delivers its backlog, in requests of up to 512 KiB, oldest first. Before, a backlog over 1 MiB was refused as too large and dropped whole, while `flush()` reported success. A dashboard that refuses a request as too large gets it in smaller parts; only a single update too large on its own is dropped, and logged.
- A `Coordinate` sent text, such as `pos=1,2` from curl, now rejects it (logged once) instead of showing each character as an axis. Set each axis on its own: `pos.x=1`.
- `Client(url)` and `send(updates, url)` raise `ValueError` at once for a URL without `http://` or `https://` and a host, such as `localhost:8080`. Before, `Client` retried it for as long as the program ran, and `send` reported it as a connection problem.
- NaN or an infinity sent to a `ProgressBar`, `RangeBar` or `Sparkline` now shows as no value (`-`), as devices mean it, and a `Sparkline` leaves it out of its chart. Before, it left every page opened afterwards blank while it said "Live", made `GET /values` answer invalid JSON, and stopped a terminal display.
- The terminal display never draws a line wider than its width, so a long value or a wide table no longer wraps and pushes the rest of the screen down. A `Table` too wide for the terminal shrinks its cells, then leaves out the columns that still don't fit and says how many.

## [0.6.0] - 2026-11-27

### Breaking

- A REST list of objects no longer makes an id of each object's key field: `sensors.s0.id` is gone, and the key is in the other ids' names (`sensors.s0.rate`).
- A `TextElement` or `Coordinate` with `units` now has them in its text, in `GET /values` and on pages; a page or script that added the units itself shows them twice, so drop its own.

### Added

- `ProcessSource` shows the program it runs in: CPU, memory, threads, open files, uptime and garbage collector counts.
- `LogHandler` sends Python log records to a `LogMonitor`, on a dashboard or through a `Client`; `data-mode="log"` binds one on a page of your own.
- `Counters`, an element for a row of labelled counts.
- REST event feeds: `events`, `cursor`, `line` and `id` show each new event as one line of a log, with no id made per event, and a config file's `log` panel shows them.
- REST counters as rates: `rate` shows a counter that only grows as its change per second.
- REST `include` and `exclude` choose which ids an endpoint makes.
- `--list` polls a source once, prints each id with its value and exits, so a config file's panels can be written from it.
- A config file needs no `[[source]]`: feed it with `POST /update`, or serve it from your own program.
- The generic page shows a trend for each numeric id when the dashboard keeps history (`--history`).
- Plots (`data-plot`) have round value ticks, `data-plot-units` and `data-plot-scale`, and a colour and legend for each of two to eight ids.
- Python 3.15 is supported and tested; sightglass runs on 3.11 to 3.15.
- Guides for monitoring your own Python app and a web service (metrics, health check, event feed), with a runnable web service example.

### Changed

- An unchanged value is sent to open pages as its id alone, which cuts their traffic (by about 30% for 915 ids polled five times a second).
- A `Sparkline` keeps a whole number whole: `36`, not `36.0`.
- Ids dropped at `max_elements` are summarised once a minute with how many ids were dropped, instead of a warning for each.
- REST failure and recovery messages say what happened in plain words, recovery is logged as a warning, and a 503 warning names `accept`.
- A config panel whose ids match nothing is warned about, and panel errors name the panel's section and title.
- A `LogMonitor` takes the full width of the generic page.

### Fixed

- The generic terminal layout no longer runs past the bottom of the screen when an element takes several lines.
- The signals view no longer clips ids, so ids that differ only at the end can be told apart on a phone.
- A config page's header no longer shows `vspike` for a version that isn't a number.
- A monitor started with no outputs keeps running until `stop()`, instead of ending at once and losing values sent from other threads.
- The project's `.gitignore` now keeps `.env` files out of commits.
