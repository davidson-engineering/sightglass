"""The page stream without a server: a snapshot, then only what changed."""

from sightglass import Monitor, Sparkline, TextElement
from sightglass.elements import Element
from sightglass.web.stream import PageStream


class Counter(Element):
    """A test element type with its own delta: it sends just the increase."""

    def __init__(self, id):
        super().__init__(id)
        self.n = 0

    def update(self, value):
        self.n = int(value)

    def to_json(self):
        return self.n

    def mark(self):
        return self.n

    def delta(self, mark):
        return {"add": self.n - mark}, self.n


def _stream(*elements):
    monitor = Monitor()
    monitor.add(*elements)
    monitor.update({e.id: 0 for e in elements if isinstance(e, Counter)})
    return monitor, PageStream(monitor, monitor.snapshot())


def test_a_sparkline_sends_its_new_points_and_an_unchanged_value_is_fresh():
    monitor, stream = _stream(Sparkline("s", points=300), TextElement("t"))
    monitor.update({"s": 1, "t": "a"})
    version = monitor.version
    values, fresh = stream.since(monitor, 0)
    assert values["s"]["values"] == [1] and values["t"] == "a" and not fresh
    monitor.update({"s": 2, "t": "a"})
    values, fresh = stream.since(monitor, version)
    assert values == {"s": {"text": "2", "values": [2], "drop": 0}}
    assert fresh == ["t"]


def test_an_element_with_its_own_delta_is_streamed_unchanged_server():
    monitor, stream = _stream(Counter("c"))
    monitor.set("c", 5)
    version = monitor.version
    assert stream.since(monitor, 0)[0] == {"c": {"add": 5}}
    monitor.set("c", 8)
    assert stream.since(monitor, version)[0] == {"c": {"add": 3}}
    version = monitor.version
    monitor.set("c", 8)
    assert stream.since(monitor, version) == ({}, ["c"])


def test_frames_of_a_thousand_sparklines_stay_small():
    from sightglass.web import dumps

    monitor = Monitor(max_elements=5000)
    ids = [f"s{i}" for i in range(1000)]
    monitor.add(*(Sparkline(i, points=300) for i in ids))
    for v in range(300):
        monitor.update({i: v for i in ids})
    stream = PageStream(monitor, monitor.snapshot())
    version = monitor.version
    monitor.update({i: 300.5 for i in ids})
    values, _ = stream.since(monitor, version)
    assert len(dumps(values)) <= 56 * 1024
