"""Hand an Incident to a kagent conversation, and take it back when that goes nowhere.

Used by the diagnose agent with AIOPS_HANDOFF=kagent. Rules and Lessons still
come first; only what neither can fix ends up here, in phase Discussing.

    Discussing -> Proposed    apply_fix was approved in kagent; the MCP server took the
                              Incident and repair / validate carry on (agents/fixer.py)
               -> Unresolved  the conversation ended without a fix, or nobody answered
               -> Diagnosing  kagent is down, or the turn failed: our own LLM and the
                              phone approval take over

Everything about a conversation is kept in the Incident's status.discussion, so a
restart needs no recovery. Every write here is conditional on the Incident being
unchanged: if apply_fix took it a moment ago, that wins.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Callable, Optional

from aiops import crd
from aiops.config import Config
from aiops.kube import KubectlError

from .trigger import (DONE, WAITING, A2AClient, Job, TriggerSettings, approval_requests, last_reply,
                      ntfy_notify, readable)

log = logging.getLogger("agents.discuss")

KAGENT_DOWN_SECONDS = 60  # unreachable for this long: stop waiting for it


def task_text(spec: dict) -> str:
    target, detail = spec["target"], (spec.get("message") or "")[:200]
    return (f"Pod {target['pod']} in namespace {target['namespace']} is unhealthy: {spec['symptom']}"
            f"{f' ({detail})' if detail else ''}. Fix it.")


class Discussions:
    def __init__(self, config: Config, store: crd.Store, client: A2AClient, settings: TriggerSettings,
                 notify: Callable[..., bool] = ntfy_notify, clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.store = store
        self.client = client
        self.settings = settings
        self.notify = notify
        self.clock = clock
        self._down_since: Optional[float] = None
        self._last_failure = 0.0

    @classmethod
    def from_env(cls, config: Config, store: crd.Store) -> "Discussions":
        settings = TriggerSettings.from_env()
        return cls(config, store, A2AClient(settings, timeout=15), settings)

    def step(self, incidents: list[dict]) -> list[dict]:
        """Move every Discussing Incident along -> the ones our own LLM should take over."""
        ours = sorted((i for i in incidents if crd.phase(i) == crd.DISCUSSING),
                      key=lambda i: i["metadata"]["creationTimestamp"])
        active = sum(1 for i in ours if _discussion(i))
        take_back = []
        for inc in ours:
            try:
                if _discussion(inc):
                    done = self._follow(inc, _discussion(inc))
                elif active < self.settings.max_active:
                    active += 1
                    done = self._start(inc)
                else:
                    continue  # waits for a free conversation
            except crd.Conflict:
                continue  # apply_fix took it; repair and validate finish it
            if not done:
                take_back.append(inc)
        return take_back

    # Both return False when kagent can't do it and the Incident should be taken back.
    def _start(self, inc: dict) -> bool:
        name = inc["metadata"]["name"]
        try:
            task = self.client.send(task_text(inc["spec"]), name)
        except Exception as exc:
            return self._unreachable(name, exc)
        self._down_since = None
        context = task.get("contextId", "")
        try:
            self._save(inc, {"taskId": task["id"], "contextId": context, "state": "working",
                             "since": crd.now(), "notified": []}, f"kagent conversation {context} opened")
        except KubectlError:
            self._cancel(name, task["id"])  # nobody would follow it
            raise
        log.info("%s: conversation %s (task %s) opened for %s", name, context, task["id"], inc["spec"]["key"])
        return True

    def _follow(self, inc: dict, d: dict) -> bool:
        name = inc["metadata"]["name"]
        try:
            task = self.client.get(d["taskId"])
        except Exception as exc:
            return self._unreachable(name, exc)
        self._down_since = None
        state = (task.get("status") or {}).get("state", "")
        if state in DONE:
            return self._finished(inc, d, task, state)
        now_state = "waiting" if state in WAITING else "working"
        if now_state == d["state"] and crd.age_seconds(d["since"]) > self.config.approval_ttl_seconds:
            if now_state == "working":
                log.warning("%s: conversation %s is stuck", name, d["contextId"])
                self._cancel(name, d["taskId"])
                return False
            self._close(inc, d, "nobody answered the approval in kagent")
            self._cancel(name, d["taskId"])
            return True

        requests = approval_requests(task) if now_state == "waiting" else []
        fresh = [t for t in requests if t.get("id") not in d["notified"]]
        new = {**d, "state": now_state}
        if fresh and self.notify(self.config, self.settings, self._job(inc, d), fresh):
            new["notified"] = d["notified"] + [t.get("id") for t in fresh]
        if now_state != d["state"]:
            new["since"] = crd.now()
        if new != d:
            asked = "; ".join(f"{t.get('name')} {json.dumps(readable(t.get('args') or {}), ensure_ascii=False)}"
                              for t in requests)
            self._save(inc, new, f"waiting for approval in kagent: {asked}" if now_state == "waiting"
                       else "kagent agent is working")
            if now_state != d["state"]:
                log.info("%s: %s %s", name, now_state, asked)
        return True

    def _finished(self, inc: dict, d: dict, task: dict, state: str) -> bool:
        """The turn ended while the Incident was still ours: no fix was applied."""
        if state == "TASK_STATE_FAILED":
            log.warning("%s: conversation %s failed: %s", inc["metadata"]["name"], d["contextId"],
                        last_reply(task)[:300])
            return False
        reply = last_reply(task) if state == "TASK_STATE_COMPLETED" else "the conversation was cancelled"
        self._close(inc, d, reply or "kagent agent ended without an answer")
        return True

    def _close(self, inc: dict, d: dict, reason: str) -> None:
        """Unresolved, with the agent's answer kept as a recommendation for a person."""
        inc = self._save(inc, d, f"no fix from kagent: {reason}", phase=crd.UNRESOLVED)
        name, spec = inc["metadata"]["name"], inc["spec"]
        self.store.create(
            "Remediation",
            {"incident": spec.get("key", ""), "symptom": spec["symptom"],
             "target": {k: spec["target"].get(k, "") for k in ("namespace", "deployment", "container")},
             "source": "llm", "rootCause": "see summary", "summary": reason[:1000], "action": None,
             "params": {}, "autoApply": False,
             "evaluation": {"via": "kagent", "conversation": d["contextId"]}},
            name=name, owner=inc,
            labels={f"{crd.GROUP}/namespace": spec["target"]["namespace"], f"{crd.GROUP}/source": "llm"},
            status={"phase": crd.RECOMMENDED, "message": reason[:300]})
        log.info("%s: closed without a fix: %s", name, reason[:300])

    def _save(self, inc: dict, d: dict, message: str, phase: str = crd.DISCUSSING) -> dict:
        return self.store.set_status(inc, phase, message, if_unchanged=True, discussion=d)

    def _unreachable(self, name: str, exc: Exception) -> bool:
        now = self.clock()
        if self._down_since is None or now - self._last_failure > KAGENT_DOWN_SECONDS:
            self._down_since = now  # an old failure says nothing about this one
        self._last_failure = now
        down = now - self._down_since
        log.warning("%s: kagent unreachable for %.0fs: %s", name, down, exc)
        return down < KAGENT_DOWN_SECONDS

    def _cancel(self, name: str, task_id: str) -> None:
        try:
            self.client.cancel(task_id)
        except Exception as exc:
            log.warning("%s: could not cancel task %s: %s", name, task_id, exc)

    @staticmethod
    def _job(inc: dict, d: dict) -> Job:
        t = inc["spec"]["target"]
        return Job(inc["spec"]["key"], t["namespace"], t.get("deployment") or t["pod"], t["pod"],
                   d["taskId"], d["contextId"], started=0)


def _discussion(inc: dict) -> dict:
    return (inc.get("status") or {}).get("discussion") or {}
