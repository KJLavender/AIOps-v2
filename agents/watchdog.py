"""Push to the phone when the agents themselves stop working.

    python -m agents.watchdog

Asks each agent for the time it last finished a loop. /healthz is not enough: an
agent that can't reach the Kubernetes API is restarted every few minutes and looks
healthy right after each start, but it never finishes a loop.

It has no Kubernetes rights and never calls the API, so what stops the agents does
not stop it. It can't tell you that the whole machine, or ntfy, is down.

Environment:
  AIOPS_WATCHDOG_NTFY            ntfy topic URL (required)
  AIOPS_WATCHDOG_DOWN_SECONDS    no finished loop for this long = down (default 600)
  AIOPS_WATCHDOG_REPEAT_SECONDS  still down: push again this often (default 86400)
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import urllib.request
from typing import Callable, Optional

from aiops.metrics import Loop

log = logging.getLogger("agents.watchdog")

AGENTS = ("monitor", "diagnose", "repair", "validate")
INTERVAL = 30.0
ASLEEP = 180.0  # our own loop paused for longer than this: the whole machine did
_LAST_LOOP = re.compile(r"^aiops_agent_last_loop_timestamp_seconds\{[^}]*\} (\S+)$", re.M)


def last_loop(agent: str) -> Optional[float]:
    """When the agent last finished a loop. None: not since it started, or no answer."""
    try:
        with urllib.request.urlopen(f"http://aiops-{agent}:8080/metrics", timeout=5) as resp:
            found = _LAST_LOOP.search(resp.read().decode("utf-8", "replace"))
    except OSError as exc:
        log.info("%s does not answer: %s", agent, exc)
        return None
    return float(found.group(1)) if found else None


def ntfy(url: str) -> Callable[[str, str, bool], bool]:
    base, _, topic = url.rstrip("/").rpartition("/")

    def push(title: str, message: str, urgent: bool) -> bool:
        body = {"topic": topic, "title": title, "message": message, "priority": 5 if urgent else 3,
                "tags": ["rotating_light" if urgent else "white_check_mark"]}
        req = urllib.request.Request(base + "/", data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10).read()
            return True
        except OSError as exc:
            log.warning("push failed, trying again next round: %s", exc)
            return False
    return push


class Watchdog:
    def __init__(self, push: Callable[[str, str, bool], bool], down_seconds: float = 600,
                 repeat_seconds: float = 86400, last_loop: Callable[[str], Optional[float]] = last_loop,
                 clock: Callable[[], float] = time.time) -> None:
        self.push = push
        self.down_seconds = down_seconds
        self.repeat_seconds = repeat_seconds
        self.last_loop = last_loop
        self.clock = clock
        self._last_step = clock()
        self._last_ok = dict.fromkeys(AGENTS, self._last_step)
        self._reported: set[str] = set()
        self._pushed_at = 0.0

    def step(self) -> None:
        now = self.clock()
        if now - self._last_step > ASLEEP:  # the PC slept: give the agents time to catch up
            log.info("paused for %.0fs, starting the count again", now - self._last_step)
            self._last_ok = {a: max(t, now) if a not in self._reported else t for a, t in self._last_ok.items()}
        self._last_step = now
        for agent in AGENTS:
            seen = self.last_loop(agent)
            if seen:
                self._last_ok[agent] = max(self._last_ok[agent], min(seen, now))
        down = {a for a in AGENTS if now - self._last_ok[a] > self.down_seconds}

        if down - self._reported or (down and now - self._pushed_at > self.repeat_seconds):
            lines = [f"{a}: no finished loop for {(now - self._last_ok[a]) / 60:.0f} min" for a in AGENTS if a in down]
            lines.append("Broken apps are not being found or fixed until this works again.")
            lines.append(f"Look at: kubectl -n {os.getenv('AIOPS_SYSTEM_NAMESPACE', 'aiops-system')} logs deploy/aiops-{sorted(down)[0]}")
            log.warning("down: %s", ", ".join(sorted(down)))
            if self.push(f"AIOps is down: {', '.join(a for a in AGENTS if a in down)}", "\n".join(lines), True):
                self._reported |= down
                self._pushed_at = now
        back = self._reported - down
        if back:
            log.info("back: %s", ", ".join(sorted(back)))
            still = f"Still down: {', '.join(sorted(down))}" if down else "All agents are working."
            if self.push(f"AIOps is back: {', '.join(a for a in AGENTS if a in back)}", still, False):
                self._reported -= back


def main() -> int:
    logging.basicConfig(level=logging.INFO, datefmt="%H:%M:%S",
                        format="%(asctime)s %(levelname)-7s watchdog: %(message)s")
    url = os.getenv("AIOPS_WATCHDOG_NTFY", "")
    if not url:
        print("AIOPS_WATCHDOG_NTFY is not set", file=sys.stderr)
        return 2
    dog = Watchdog(ntfy(url), float(os.getenv("AIOPS_WATCHDOG_DOWN_SECONDS", "600")),
                   float(os.getenv("AIOPS_WATCHDOG_REPEAT_SECONDS", "86400")))
    log.info("watching %s", ", ".join(AGENTS))
    Loop("watchdog", INTERVAL).run_forever(dog.step)
    return 0


if __name__ == "__main__":
    sys.exit(main())
