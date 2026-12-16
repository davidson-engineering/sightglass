"""Element settings must be finite, and a failing page stream closes its socket."""

import asyncio

import pytest
from aiohttp import ClientSession

from sightglass import (
    Monitor,
    ProgressBar,
    RangeBar,
    Sparkline,
    TextElement,
    WebDashboard,
)
from sightglass.elements import Element

NAN = float("nan")
INF = float("inf")


@pytest.mark.parametrize(
    "build, setting",
    [
        (lambda v: ProgressBar("p", total=v), "total"),
        (lambda v: RangeBar("r", min=v, max=1), "min"),
        (lambda v: RangeBar("r", min=0, max=v), "max"),
        (lambda v: RangeBar("r", scale=v), "scale"),
        (lambda v: Sparkline("s", scale=v), "scale"),
        (lambda v: Sparkline("s", interval=v), "interval"),
        (lambda v: TextElement("t", scale=v), "scale"),
    ],
)
@pytest.mark.parametrize("bad", [NAN, INF])
def test_a_non_finite_setting_is_refused_by_name(build, setting, bad):
    with pytest.raises(ValueError, match=setting):
        build(bad)


class Broken(Element):
    def update(self, value):
        pass

    def to_json(self):
        raise RuntimeError("cannot describe")


async def test_a_failing_element_closes_the_page_socket_not_hangs(caplog):
    monitor = Monitor()
    monitor.add(Broken("b"))
    web = WebDashboard(port=0, announce=False)
    monitor.start(outputs=[web])
    try:
        async with (
            ClientSession() as session,
            session.ws_connect(web.url.rstrip("/") + "/ws") as ws,
        ):
            msg = await asyncio.wait_for(ws.receive(), 5)
            assert msg.type.name in ("CLOSE", "CLOSING", "CLOSED")
    finally:
        monitor.stop()
    assert "cannot describe" in caplog.text
