"""The client's queue, with no thread, no HTTP and no timing."""

import json

from sightglass.client import _Queue


def bodies(queue):
    """Post everything, as a dashboard taking it all would."""
    sent = []
    while (post := queue.next_post()) is not None:
        body, count = post
        sent.extend(json.loads(body))
        assert len(json.loads(body)) == count
        queue.sent()
    return sent


def test_queue_gives_updates_in_order():
    queue = _Queue(max_pending=100)
    assert queue.next_post() is None
    queue.add([{"n": 0}, {"n": 1}])
    queue.add([{"n": 2}])
    assert bodies(queue) == [{"n": 0}, {"n": 1}, {"n": 2}]
    assert queue.pending == []


def test_queue_overflow_drops_the_oldest_and_says_so_once():
    queue = _Queue(max_pending=3)
    assert queue.add([{"n": n} for n in range(3)]) == (0, False)
    assert queue.add([{"n": 3}, {"n": 4}]) == (2, True)
    assert queue.add([{"n": 5}]) == (1, False)
    assert queue.dropped == 3
    assert bodies(queue) == [{"n": 3}, {"n": 4}, {"n": 5}]


def test_overflow_while_a_post_is_out_keeps_the_ones_in_flight():
    queue = _Queue(max_pending=3)
    queue.add([{"n": 0}, {"n": 1}])
    _body, count = queue.next_post()
    assert count == 2
    queue.add([{"n": n} for n in range(2, 8)])
    recovered, dropped = queue.sent()
    assert (recovered, dropped) == (False, 3)
    # The two sent went; of the six added, the newest max_pending stayed.
    assert bodies(queue) == [{"n": 5}, {"n": 6}, {"n": 7}]


def test_a_post_that_failed_is_sent_again_and_the_outage_ends_when_it_goes():
    queue = _Queue(max_pending=10)
    queue.add([{"n": 0}])
    first_body, _ = queue.next_post()
    assert queue.failed()[0] is True
    first, delay = queue.failed()
    assert first is False and delay > 0
    assert queue.next_post()[0] == first_body
    assert queue.sent() == (True, 0)
    assert queue.failures == 0


def test_the_warning_comes_once_per_outage():
    queue = _Queue(max_pending=2)
    for _outage in range(2):
        firsts = [queue.add([{"n": n}])[1] for n in range(10)]
        assert firsts.count(True) == 1
        queue.next_post()
        assert queue.sent() == (False, 8)  # what that outage dropped, reported once
        bodies(queue)


def test_a_post_refused_as_too_large_is_split_not_dropped():
    queue = _Queue(max_pending=1000, max_body=100)
    queue.add([{"n": n} for n in range(30)])
    body, count = queue.next_post()
    assert count < 30 and len(body) <= 100
    assert queue.backlog
    # The dashboard takes less than that: the next post is smaller.
    assert queue.too_large() is True
    _body2, count2 = queue.next_post()
    assert count2 < count
    assert queue.sent() == (False, 0)
    assert bodies(queue) == [{"n": n} for n in range(count2, 30)]


def test_one_update_too_large_alone_is_refused_not_split():
    queue = _Queue(max_pending=10, max_body=100)
    queue.add([{"n": 0}, {"huge": "x" * 400}, {"n": 2}])
    assert queue.next_post()[1] == 1
    queue.sent()
    assert queue.next_post()[1] == 1  # the huge one, alone
    assert queue.too_large() is False  # it can't be split
    assert queue.sent() == (False, 0)  # the client drops it as refused
    assert bodies(queue) == [{"n": 2}]


def test_an_update_added_while_a_full_post_is_out_is_kept():
    # The post in flight holds max_pending updates: a new one must not be
    # the one dropped (#176).
    queue = _Queue(max_pending=2)
    queue.add([{"n": 0}, {"n": 1}])
    _body, count = queue.next_post()
    assert count == 2
    assert queue.add([{"n": 2}]) == (0, False)
    assert queue.sent() == (False, 0)
    assert bodies(queue) == [{"n": 2}]
