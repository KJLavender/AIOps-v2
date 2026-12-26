"""The watchdog: a push when an agent stops finishing loops, and one when it is back."""
import pytest

from agents.watchdog import _LAST_LOOP, AGENTS, Watchdog
from aiops.metrics import Registry


class World:
    def __init__(self):
        self.now = 1_000_000.0
        self.loops = {a: self.now for a in AGENTS}  # None = the metric is missing
        self.working = set(AGENTS)
        self.pushes, self.ntfy_up = [], True
        self.dog = Watchdog(self.push, 600, 86400, last_loop=self.loops.get, clock=lambda: self.now)

    def push(self, title, message, urgent):
        if self.ntfy_up:
            self.pushes.append((title, message, urgent))
        return self.ntfy_up

    def run(self, seconds, step=30):
        for _ in range(int(seconds / step)):
            self.now += step
            for a in self.working:
                self.loops[a] = self.now
            self.dog.step()

    @property
    def titles(self):
        return [t for t, _, _ in self.pushes]


@pytest.fixture
def world():
    return World()


def test_quiet_while_everything_works(world):
    world.run(7200)
    assert world.pushes == []


def test_restart_loop_is_down_even_though_the_agent_answers(world):
    """What really happened: each restart cleared the metric, and no loop ever finished."""
    world.working.clear()
    world.loops = dict.fromkeys(AGENTS)
    world.dog.last_loop = world.loops.get
    world.run(590, step=10)
    assert world.pushes == []
    world.run(60)
    assert world.titles == ["AIOps is down: monitor, diagnose, repair, validate"]
    assert world.pushes[0][2] is True
    world.run(3600)
    assert len(world.pushes) == 1  # not every round


def test_one_agent_down_then_back(world):
    world.working.discard("repair")
    world.run(700)
    world.working.add("repair")
    world.run(60)
    assert world.titles == ["AIOps is down: repair", "AIOps is back: repair"]
    assert "All agents are working" in world.pushes[1][1]


def test_short_restart_is_not_reported(world):
    world.working.discard("diagnose")
    world.run(300)
    world.working.add("diagnose")
    world.run(1200)
    assert world.pushes == []


def test_reminds_once_a_day(world):
    world.working.discard("monitor")
    world.run(86400 + 1500)
    assert len(world.pushes) == 2


def test_failed_push_is_sent_later(world):
    world.working.discard("monitor")
    world.ntfy_up = False
    world.run(900)
    world.ntfy_up = True
    world.run(60)
    assert world.titles == ["AIOps is down: monitor"]


def test_computer_asleep_is_not_an_outage(world):
    world.run(300)
    world.now += 8 * 3600
    world.dog.step()  # the agents have not finished a loop since waking up
    world.run(600)
    assert world.pushes == []


def test_reads_the_metric_the_agents_publish():
    metrics = Registry()
    metrics.set("aiops_agent_last_loop_timestamp_seconds", 1798303686.4, agent="monitor")
    assert float(_LAST_LOOP.search(metrics.render()).group(1)) == 1798303686.4
