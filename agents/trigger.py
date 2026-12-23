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

Settings (besides the usual AIOPS_* ones):
  AIOPS_KAGENT_URL      kagent controller, default http://kagent-controller.kagent.svc.cluster.local:8083
  AIOPS_KAGENT_AGENT    namespace/name of the agent, default kagent/aiops-fixer
  AIOPS_KAGENT_USER     X-User-Id sent to kagent, default admin@kagent.dev
  AIOPS_KAGENT_UI_URL   kagent UI address for links in notifications (optional)
  AIOPS_TRIGGER_MAX_ACTIVE  conversations at once, default 2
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
WAITING = {"TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED"}
DONE = {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED"}


@dataclass
class TriggerSettings:
    kagent_url: str = "http://kagent-controller.kagent.svc.cluster.local:8083"
    agent: str = "kagent/aiops-fixer"
    user: str = "admin@kagent.dev"
    ui_url: str = ""
    max_active: int = 2

    @classmethod
    def from_env(cls) -> "TriggerSettings":
        d = cls()
        return cls(kagent_url=os.getenv("AIOPS_KAGENT_URL", d.kagent_url).rstrip("/"),
                   agent=os.getenv("AIOPS_KAGENT_AGENT", d.agent),
                   user=os.getenv("AIOPS_KAGENT_USER", d.user),
                   ui_url=os.getenv("AIOPS_KAGENT_UI_URL", "").rstrip("/"),
                   max_active=int(os.getenv("AIOPS_TRIGGER_MAX_ACTIVE", d.max_active)))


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

    def send(self, text: str, message_id: str) -> dict:
        """Open a new conversation. The same message_id returns the same task (kagent retries)."""
        return self.rpc("SendMessage", {"message": {"messageId": message_id, "role": "ROLE_USER",
                                                    "parts": [{"text": text}]}})

    def get(self, task_id: str) -> dict:
        return self.rpc("GetTask", {"id": task_id})

    def cancel(self, task_id: str) -> dict:
        return self.rpc("CancelTask", {"id": task_id})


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
    texts = [p["text"] for a in task.get("artifacts", []) for p in a.get("parts", []) if "text" in p]
    status_parts = ((task.get("status") or {}).get("message") or {}).get("parts") or []
    texts += [p["text"] for p in status_parts if "text" in p]
    return texts[-1].strip() if texts else ""


def ntfy_notify(config: Config, settings: TriggerSettings, job: Job, tools: list[dict]) -> bool:
    """Push a link to the conversation. False if nothing was sent."""
    if not config.approval_ntfy_url:
        return False
    base, _, topic = config.approval_ntfy_url.rstrip("/").rpartition("/")
    lines = [f"{t.get('name')} {json.dumps(t.get('args') or {}, ensure_ascii=False)}"[:300] for t in tools]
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

    def step(self) -> None:
        self.poll()
        self.start_new()

    # --- new problems ------------------------------------------------------------
    def start_new(self) -> None:
        now = self.clock()
        for issue in self.collector.scan():
            workload = workload_of(issue.raw)
            key = f"{issue.namespace}/{workload}/{issue.symptom.value}"
            if key in self.jobs or self.cooldown_until.get(key, 0) > now:
                continue
            if len(self.jobs) >= self.settings.max_active:
                log.info("%d conversations open; %s waits", len(self.jobs), key)
                return
            # Same id within a cooldown window: a restarted trigger gets the same task back.
            window = int(now // max(self.config.incident_cooldown_seconds, 1))
            message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"aiops-trigger/{key}/{window}"))
            try:
                task = self.client.send(task_text(issue), message_id)
            except Exception as exc:  # kagent down or busy: try again next loop
                log.warning("could not start a conversation for %s: %s", key, exc)
                continue
            self.jobs[key] = Job(key, issue.namespace, workload, issue.pod, task["id"],
                                 task.get("contextId", ""), started=now)
            log.info("conversation %s started for %s (pod %s)", task.get("contextId"), key, issue.pod)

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
                if fresh and self.notify(self.config, self.settings, job, fresh):
                    job.notified.update(t.get("id") for t in fresh)
                    log.info("%s waits for approval of %s", key, ", ".join(t.get("name", "") for t in fresh))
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
