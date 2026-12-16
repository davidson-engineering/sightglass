# sightglass

Live dashboards of values sent by programs, devices and HTTP requests, shown in
a browser or a terminal. These are the words the code, the docs and the issues
use for it.

## Values

**Id**:
A value's name, such as `plant.North.value.0.1`. Dots group ids under headings;
ids are case-sensitive.
_Avoid_: key, tag, signal name, variable (except for a PLC's own variables)

**Value**:
What is sent for an id at one moment: a number, text, a flag, or several fields.
Text is read as a number, or as on or off, by the same rules wherever it is
shown: text that reads as a number counts as that number.
_Avoid_: reading, sample, datapoint

**Blank**:
A value that shows nothing: none, empty text, or a number that is not finite. A
blank value clears what an id shows, and a plot shows a gap for it.
_Avoid_: null, empty, missing

**Id pattern**:
A text that names a set of ids, where `*` stands for any characters and every
other character stands for itself. It names whole ids, never part of one.
_Avoid_: glob, wildcard, filter, regex

**Update**:
One or more values sent together, each to its id.
_Avoid_: message, payload, event (except for an event feed's lines)

## Where values come from

**Source**:
Where values come from: a program, device or service the monitor reads, such as
a REST API, a PLC, a serial port or a ZeroMQ socket.
_Avoid_: input, feed (a feed is narrower), provider, driver

**Source option**:
One setting of a source, such as a REST URL or a polling interval. A source
option means the same thing and is checked by the same rules whether it comes
from the command line, a config file or Python.
_Avoid_: parameter, flag (a flag is the command line's spelling of one)

**Feed**:
What a polling source reads on its own schedule, such as one REST URL or one
database query, with its own record of how its polls went.
_Avoid_: endpoint (except for a REST feed's URL), job

**Write**:
A value sent through the monitor to a device, such as a PLC setpoint. Writes are
refused unless every guard allows them.
_Avoid_: command, set (`set` sends a value to the monitor, not to a device)

## What shows them

**Monitor**:
The one place every value passes through: it holds the elements, applies
updates to them and hands them to the outputs.
_Avoid_: server, hub, store

**Element**:
The monitor's display of one id or a group of ids: text, a bar, a lamp, a
sparkline, a table, a log.
_Avoid_: widget, control, panel (a panel is a config file's tile)

**Output**:
Where the monitor shows its elements: the web dashboard or the terminal.
_Avoid_: view, sink, renderer

**Page**:
What a browser shows of a dashboard: the generic page, a config file's page, or
a hand-written one.
_Avoid_: screen (the terminal's), site, UI

**Page stream**:
What keeps an open page current: the elements as they stand when it connects,
then only what changed.
_Avoid_: socket, push, sync

**Signals view**:
The dialog a page opens on `` ` ``: every id the dashboard receives, as sent,
with its last minute.
_Avoid_: debug panel, inspector

## Config dashboards

**Dashboard**:
One page and its sources, described by one config file.
_Avoid_: board, screen, site

**Section**:
A titled group of panels on a dashboard.
_Avoid_: group, row, card

**Panel**:
One tile of a dashboard's page, of a type: trend, value, lamp, gauge or log.
_Avoid_: widget, tile, element

**Plot**:
What a trend panel draws from the dashboard's history: a primary plot and,
optionally, a secondary one.
_Avoid_: chart, graph

**Range**:
The seconds of history a plot covers.
_Avoid_: span, duration

## Over time

**History**:
Every numeric id's recent values, kept for plots.
_Avoid_: archive, log, buffer

**History query**:
A request for some ids' history over a span of time, answered as at most a given
number of points per id.
_Avoid_: history request, fetch
