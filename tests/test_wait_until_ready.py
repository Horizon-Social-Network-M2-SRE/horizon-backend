"""The test fixture waits for slow services instead of failing on the first slow ping (#32)."""

from tests.conftest import wait_until_ready


class _Clock:
    """A fake clock: ``sleep`` moves it forward, nothing really waits."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds


def _answers(*results):
    it = iter(results)
    calls = []

    def ready():
        calls.append(None)
        return next(it)

    return ready, calls


def test_ready_at_once_does_not_wait():
    clock = _Clock()
    ready, calls = _answers(True)
    assert wait_until_ready(ready, wait=15, retry=0.25, clock=clock, sleep=clock.sleep)
    assert len(calls) == 1 and clock.sleeps == 0


def test_a_slow_first_ping_is_retried():
    clock = _Clock()
    ready, calls = _answers(False, False, True)
    assert wait_until_ready(ready, wait=15, retry=0.25, clock=clock, sleep=clock.sleep)
    assert len(calls) == 3


def test_gives_up_after_the_wait():
    clock = _Clock()
    ready, calls = _answers(*[False] * 100)
    assert not wait_until_ready(ready, wait=1, retry=0.25, clock=clock, sleep=clock.sleep)
    assert clock.now == 1.0 and len(calls) == 5  # at 0, 0.25, 0.5, 0.75 and 1.0


def test_no_wait_still_checks_once():
    clock = _Clock()
    ready, calls = _answers(True)
    assert wait_until_ready(ready, wait=0, clock=clock, sleep=clock.sleep)
    assert len(calls) == 1
