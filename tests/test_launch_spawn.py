"""The launch demo's feeders must not depend on the platform's default start
method: Python 3.14 made "forkserver" the Linux default, and it needs a Unix
socket, which some sandboxes refuse (PermissionError)."""

import inspect

from sightglass import launch


def test_launch_feeders_use_the_spawn_context():
    source = inspect.getsource(launch.run)
    assert 'get_context("spawn")' in source
    assert "multiprocessing.Process" not in source
