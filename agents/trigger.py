"""Trigger: start a kagent conversation for each failing workload, and tell a person when it waits.

    python -m agents.trigger

kagent 1.x has no event trigger of its own (khook targets 0.x). This loop finds
failing pods with the monitor's Collector, asks the aiops-fixer agent to fix
each one over A2A JSON-RPC, and pushes an ntfy link when the agent stops at an
apply_fix approval. The person approves in the kagent UI, where they are signed
in; the notification carries no approve button.

It changes nothing itself: it reads pods, and talks to kagent and ntfy.

Lessons from the first runs, built in:
- Every call sends the A2A-Extensions header. A turn started without it still
  pauses for approval, but carries no request a person can answer.
- One conversation per workload and symptom, not per pod: a rollout that hangs
  leaves several broken pods of the same Deployment.
- A request nobody answers is cancelled after AIOPS_APPROVAL_TTL, as in the
  v2 approval flow.
- SendMessage asks kagent to return at once (returnImmediately). Otherwise the
  call waits for the whole turn, times out, and the turn runs on unseen.
- Each conversation's first message carries its key in metadata. After a
  restart the trigger takes open ones back through ListTasks instead of
  starting them again; kagent does not reliably dedupe a repeated messageId.

Settings (besides the usual AIOPS_* ones):
  AIOPS_KAGENT_URL      kagent controller, default http://kagent-controller.kagent.svc.cluster.local:8083
  AIOPS_KAGENT_AGENT    namespace/name of the agent, default kagent/aiops-fixer
  AIOPS_KAGENT_USER     X-User-Id sent to kagent, default admin@kagent.dev
  AIOPS_KAGENT_UI_URL   kagent UI address for links in notifications (optional)
  AIOPS_TRIGGER_MAX_ACTIVE  conversations at once, default 2
  AIOPS_TRIGGER_MAX_TRIES   conversations for one problem before leaving it to a person,
                            default 2; counted again from zero once the workload is healthy
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from aiops.collector import Collector
from aiops.config import Config
from aiops.evidence import redact
from aiops.kube import KubeClient
from aiops.models import PodIssue

log = logging.getLogger("agents.trigger")

HITL = "https://kagent.dev/extensions/hitl/v1"
KEY = "aiops.dev/trigger-key"  # message metadata: which workload and symptom a conversation is for
WAITING = {"TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED"}
DONE = {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED"}


@dataclass
class TriggerSettings:
    kagent_url: str = "http://kagent-controller.kagent.svc.cluster.local:8083"
    agent: str = "kagent/aiops-fixer"
    user: str = "admin@kagent.dev"
    ui_url: str = ""
    max_active: int = 2
    max_tries: int = 2

    @classmethod
    def from_env(cls) -> "TriggerSettings":
        d = cls()
        return cls(kagent_url=os.getenv("AIOPS_KAGENT_URL", d.kagent_url).rstrip("/"),
                   agent=os.getenv("AIOPS_KAGENT_AGENT", d.agent),
                   user=os.getenv("AIOPS_KAGENT_USER", d.user),
                   ui_url=os.getenv("AIOPS_KAGENT_UI_URL", "").rstrip("/"),
                   max_active=int(os.getenv("AIOPS_TRIGGER_MAX_ACTIVE", d.max_active)),
                   max_tries=int(os.getenv("AIOPS_TRIGGER_MAX_TRIES", d.max_tries)))


class A2AClient:
    """kagent's A2A JSON-RPC endpoint for one agent: POST /agents/{namespace}/{name}."""

    def __init__(self, settings: TriggerSettings, timeout: float = 60) -> None:
        self.url = f"{settings.kagent_url}/agents/{settings.agent}"
        self.headers = {"Content-Type": "application/json", "A2A-Version": "1.0",
                        "A2A-Extensions": HITL, "X-User-Id": settings.user}
        self.timeout = timeout

    def rpc(self, method: str, params: dict) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method,
                           "params": params}).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers=self.headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            out = json.loads(resp.read() or b"{}")
        if "error" in out:
            raise RuntimeError(f"{method}: {out['error']}")
        result = out.get("result") or {}
        return result.get("task") or result

    def send(self, text: str, key: str) -> dict:
        """Open a new conversation tagged with key, and return its task without waiting for the turn.

        Without returnImmediately kagent holds the reply until the agent's turn ends,
        which takes minutes on a local model, and the turn goes on after the caller
        gives up. A repeated messageId is not a reliable way to get the same task back.
        """
        return self.rpc("SendMessage", {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER",
                                                    "parts": [{"text": text}], "metadata": {KEY: key}},
                                        "configuration": {"returnImmediately": True}})

    def get(self, task_id: str) -> dict:
        return self.rpc("GetTask", {"id": task_id})

    def cancel(self, task_id: str) -> dict:
        return self.rpc("CancelTask", {"id": task_id})

    def list_tasks(self, pages: int = 20) -> list[dict]:
        """All of this agent's tasks, newest pages first as kagent returns them."""
        tasks: list[dict] = []
        params: dict[str, Any] = {}
        for _ in range(pages):
            result = self.rpc("ListTasks", params)
            tasks += result.get("tasks", [])
            if not result.get("nextPageToken"):
                break
            params = {"pageToken": result["nextPageToken"]}
        return tasks


@dataclass
class Job:
    key: str
    namespace: str
    workload: str
    pod: str
    task_id: str
    context_id: str
    started: float
    waiting_since: Optional[float] = None
    notified: set[str] = field(default_factory=set)  # approval request ids already pushed
    logged: set[str] = field(default_factory=set)    # approval request ids already logged


def workload_of(pod: dict) -> str:
    """Deployment name from the pod alone: the ReplicaSet name minus its pod-template-hash."""
    meta = pod.get("metadata", {})
    hash_ = (meta.get("labels") or {}).get("pod-template-hash")
    for owner in meta.get("ownerReferences", []):
        if owner.get("kind") == "ReplicaSet" and hash_ and owner.get("name", "").endswith("-" + hash_):
            return owner["name"][: -len(hash_) - 1]
    return meta.get("name", "")


def task_text(issue: PodIssue) -> str:
    detail = redact(issue.message or "")[:200]
    return (f"Pod {issue.pod} in namespace {issue.namespace} is unhealthy: {issue.symptom.value}"
            f"{f' ({detail})' if detail else ''}. Fix it.")


def approval_requests(task: dict) -> list[dict]:
    """The tool calls a paused task is waiting on, each with its approval id."""
    meta = ((task.get("status") or {}).get("message") or {}).get("metadata") or {}
    request = meta.get(HITL) or {}
    return request.get("tools", []) if request.get("type") == "tool_approval_request" else []


def last_reply(task: dict) -> str:
    """The agent's closing text, or the last tool result when it ended without one."""
    parts = [p for a in task.get("artifacts", []) for p in a.get("parts", [])]
    parts += ((task.get("status") or {}).get("message") or {}).get("parts") or []
    for part in reversed(parts):
        if (part.get("text") or "").strip():
            return part["text"].strip()
        response = (part.get("data") or {}).get("response")
        if isinstance(response, dict):  # the model stopped on a tool result (seen with qwen3.5 on kind)
            out = response.get("output", response)
            out = out if isinstance(out, dict) else {}
            what = out.get("result") or ("ok" if out.get("ok") else "")
            why = out.get("detail") or out.get("reason") or ""
            return f"(no reply) last tool {part['data'].get('name')}: {what} {why}".strip()
    return ""


def _readable(args: dict) -> dict:
    """The model often passes params as a JSON string; show it as an object in a notification."""
    params = args.get("params")
    if isinstance(params, str):
        try:
            return {**args, "params": json.loads(params)}
        except ValueError:
            pass
    return args


def ntfy_notify(config: Config, settings: TriggerSettings, job: Job, tools: list[dict]) -> bool:
    """Push a link to the conversation. False if nothing was sent."""
    if not config.approval_ntfy_url:
        return False
    base, _, topic = config.approval_ntfy_url.rstrip("/").rpartition("/")
    lines = [f"{t.get('name')} {json.dumps(_readable(t.get('args') or {}), ensure_ascii=False)}"[:300]
             for t in tools]
    lines.append("Approve or reject in the kagent conversation.")
    body: dict[str, Any] = {"topic": topic, "title": f"🔧 aiops-fixer is waiting: {job.namespace}/{job.workload}",
                            "message": "\n".join(lines), "tags": ["wrench"], "priority": 4}
    if settings.ui_url:
        link = f"{settings.ui_url}/agents/{job.context_id}/conversation"
        body["click"] = link
        body["actions"] = [{"action": "view", "label": "Open", "url": link}]
    req = urllib.request.Request(base + "/", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except OSError as exc:
        log.warning("notification for %s failed: %s", job.key, exc)
        return False


class Trigger:
    def __init__(self, config: Config, kube: KubeClient, client: A2AClient, settings: TriggerSettings,
                 notify: Callable[[Config, TriggerSettings, Job, list[dict]], bool] = ntfy_notify,
                 clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.client = client
        self.settings = settings
        self.notify = notify
        self.clock = clock
        self.collector = Collector(kube, config)
        self.jobs: dict[str, Job] = {}
        self.cooldown_until: dict[str, float] = {}
        self.adopted = False
        self.queued: set[str] = set()  # keys already logged as waiting for a free slot
        self.tries: dict[str, int] = {}  # conversations started per key while it stays broken
        self.gave_up: set[str] = set()

    def step(self) -> None:
        if not self.adopted:
            try:
                self.adopt()
            except Exception as exc:  # starting fresh now could duplicate open conversations
                log.warning("could not list open conversations, trying again next loop: %s", exc)
                return
        self.poll()
        self.start_new()

    # --- after a restart ---------------------------------------------------------
    def adopt(self) -> None:
        """Take back the conversations a previous run started and that are still open.

        Without this a restarted trigger opens a second conversation for the same
        problem while the first one is still running.
        """
        now = self.clock()
        for task in self.client.list_tasks():
            if (task.get("status") or {}).get("state") in DONE:
                continue
            key = ((task.get("history") or [{}])[0].get("metadata") or {}).get(KEY, "")
            if key.count("/") != 2:
                continue  # not ours: someone chatting in the UI
            if key in self.jobs:
                log.warning("%s has another open conversation %s; leaving it alone", key, task.get("contextId"))
                continue
            namespace, workload, _ = key.split("/")
            self.jobs[key] = Job(key, namespace, workload, "", task["id"], task.get("contextId", ""), started=now)
            self.tries[key] = 1
            log.info("conversation %s (task %s) taken back for %s", task.get("contextId"), task["id"], key)
        self.adopted = True

    # --- new problems ------------------------------------------------------------
    def start_new(self) -> None:
        now = self.clock()
        broken: set[str] = set()
        for issue in self.collector.scan():
            workload = workload_of(issue.raw)
            key = f"{issue.namespace}/{workload}/{issue.symptom.value}"
            broken.add(key)
            if key in self.jobs or self.cooldown_until.get(key, 0) > now:
                continue
            if self.tries.get(key, 0) >= self.settings.max_tries:
                if key not in self.gave_up:  # a fix that failed twice will fail again; stop asking
                    log.warning("%s is still broken after %d conversations; leaving it to a person",
                                key, self.tries[key])
                    self.gave_up.add(key)
                continue
            if len(self.jobs) >= self.settings.max_active:
                if key not in self.queued:
                    log.info("%d conversations open; %s waits", len(self.jobs), key)
                    self.queued.add(key)
                continue
            try:
                task = self.client.send(task_text(issue), key)
            except Exception as exc:  # kagent down or busy: try again next loop
                log.warning("could not start a conversation for %s: %s", key, exc)
                continue
            self.queued.discard(key)
            self.tries[key] = self.tries.get(key, 0) + 1
            self.jobs[key] = Job(key, issue.namespace, workload, issue.pod, task["id"],
                                 task.get("contextId", ""), started=now)
            log.info("conversation %s (task %s) started for %s (pod %s)",
                     task.get("contextId"), task["id"], key, issue.pod)
        for key in [k for k in self.tries if k not in broken and k not in self.jobs]:
            del self.tries[key]  # healthy again: a later failure gets the full number of tries
            self.gave_up.discard(key)

    # --- open conversations ----------------------------------------------------------
    def poll(self) -> None:
        now = self.clock()
        for key, job in list(self.jobs.items()):
            try:
                task = self.client.get(job.task_id)
            except Exception as exc:
                log.warning("could not read task %s for %s: %s", job.task_id, key, exc)
                continue
            state = (task.get("status") or {}).get("state", "")
            if state in DONE:
                log.info("%s finished %s: %s", key, state, last_reply(task)[:300])
                self._close(key, now)
            elif state in WAITING:
                job.waiting_since = job.waiting_since or now
                if now - job.waiting_since > self.config.approval_ttl_seconds:
                    self._expire(key, job, now)
                    continue
                fresh = [t for t in approval_requests(task) if t.get("id") not in job.notified]
                if not fresh:
                    continue
                if any(t.get("id") not in job.logged for t in fresh):
                    job.logged.update(t.get("id") for t in fresh)
                    log.info("%s waits for approval of %s in conversation %s", key,
                             ", ".join(f"{t.get('name')} {json.dumps(t.get('args') or {})}" for t in fresh), job.context_id)
                if self.notify(self.config, self.settings, job, fresh):
                    job.notified.update(t.get("id") for t in fresh)
            else:
                job.waiting_since = None

    def _expire(self, key: str, job: Job, now: float) -> None:
        try:
            self.client.cancel(job.task_id)
        except Exception as exc:
            log.warning("could not cancel task %s for %s: %s", job.task_id, key, exc)
        log.info("%s: nobody answered within %ss, conversation cancelled", key, self.config.approval_ttl_seconds)
        self._close(key, now)

    def _close(self, key: str, now: float) -> None:
        self.jobs.pop(key, None)
        self.cooldown_until[key] = now + self.config.incident_cooldown_seconds


def main() -> int:
    from aiops.metrics import Loop, serve

    logging.basicConfig(level=logging.INFO, datefmt="%H:%M:%S",
                        format="%(asctime)s %(levelname)-7s trigger: %(message)s")
    config = Config.from_env()
    settings = TriggerSettings.from_env()
    trigger = Trigger(config, KubeClient(config), A2AClient(settings), settings)
    loop = Loop("trigger", interval=config.poll_interval_seconds)
    serve(config.agent_port, "trigger", healthy=loop.healthy)
    log.info("trigger started: agent %s at %s", settings.agent, settings.kagent_url)
    loop.run_forever(trigger.step)
    return 0


if __name__ == "__main__":
    sys.exit(main())
