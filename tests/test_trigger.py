"""The kagent trigger: one conversation per broken workload, a push when it waits, a deadline."""
import json
from datetime import datetime, timedelta, timezone

from agents import trigger as trig
from agents.trigger import HITL, A2AClient, Trigger, TriggerSettings, workload_of


def pod(name, ready=False, deployment="web", hash_="abc123", ns="demo"):
    started = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    return {"metadata": {"name": name, "namespace": ns, "creationTimestamp": started,
                         "labels": {"app": deployment, "pod-template-hash": hash_},
                         "ownerReferences": [{"kind": "ReplicaSet", "name": f"{deployment}-{hash_}"}]},
            "status": {"phase": "Running", "podIP": "10.0.0.5",
                       "containerStatuses": [{"name": "app", "ready": ready, "restartCount": 0,
                                              "state": {"running": {"startedAt": started}}}]}}


class FakeKube:
    def __init__(self, pods):
        self.pods = pods

    def list_pods(self, namespace=None, selector=None):
        return [p for p in self.pods if namespace in (None, p["metadata"]["namespace"])]


class FakeClient:
    def __init__(self):
        self.sent, self.cancelled, self.tasks, self.fail_send = [], [], {}, False

    def send(self, text, message_id):
        if self.fail_send:
            raise OSError("kagent unreachable")
        task_id = f"task-{len(self.sent) + 1}"
        self.sent.append((text, message_id))
        self.tasks[task_id] = {"id": task_id, "contextId": f"ctx-{len(self.sent)}",
                               "status": {"state": "TASK_STATE_WORKING"}}
        return self.tasks[task_id]

    def get(self, task_id):
        return self.tasks[task_id]

    def cancel(self, task_id):
        self.cancelled.append(task_id)
        self.tasks[task_id]["status"] = {"state": "TASK_STATE_CANCELED"}

    def wait_for(self, task_id, *approval_ids):
        self.tasks[task_id]["status"] = {"state": "TASK_STATE_INPUT_REQUIRED", "message": {"metadata": {HITL: {
            "type": "tool_approval_request",
            "tools": [{"id": i, "name": "apply_fix", "args": {"action": "set_readiness_probe_path"}}
                      for i in approval_ids]}}}}

    def finish(self, task_id, text="Changed the probe path to /. Validated."):
        self.tasks[task_id].update(status={"state": "TASK_STATE_COMPLETED"},
                                   artifacts=[{"parts": [{"text": text}]}])


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def make(config, pods, **settings):
    config.all_namespaces = True
    client, notes, clock = FakeClient(), [], Clock()
    t = Trigger(config, FakeKube(pods), client, TriggerSettings(**settings),
                notify=lambda cfg, st, job, tools: notes.append((job.key, [x["id"] for x in tools])) or True,
                clock=clock)
    return t, client, notes, clock


def test_workload_name_comes_from_the_replicaset():
    assert workload_of(pod("web-abc123-x1")) == "web"
    assert workload_of({"metadata": {"name": "bare"}}) == "bare"


def test_one_conversation_per_workload_not_per_pod(config):
    t, client, _, _ = make(config, [pod("web-abc123-x1"), pod("web-def456-x2", hash_="def456")])
    t.step()
    t.step()
    assert len(client.sent) == 1
    text, _ = client.sent[0]
    assert "namespace demo" in text and "NotReady" in text and "Fix it." in text


def test_healthy_pods_start_nothing(config):
    t, client, _, _ = make(config, [pod("web-abc123-x1", ready=True)])
    t.step()
    assert client.sent == []


def test_waiting_task_is_pushed_once_per_approval_request(config):
    t, client, notes, _ = make(config, [pod("web-abc123-x1")])
    t.step()
    client.wait_for("task-1", "a1")
    t.step()
    t.step()
    assert notes == [("demo/web/NotReady", ["a1"])]
    client.wait_for("task-1", "a2")  # rejected, the model asked again
    t.step()
    assert notes[-1] == ("demo/web/NotReady", ["a2"]) and len(notes) == 2


def test_finished_task_starts_cooldown_then_a_new_conversation(config):
    config.incident_cooldown_seconds = 600
    t, client, _, clock = make(config, [pod("web-abc123-x1")])
    t.step()
    client.finish("task-1")
    t.step()                      # closes the job; the pod is still broken but cooling down
    assert len(client.sent) == 1 and t.jobs == {}
    clock.now += 601
    t.step()
    assert len(client.sent) == 2
    assert client.sent[0][1] != client.sent[1][1]  # a new message id, so kagent opens a new task


def test_unanswered_approval_is_cancelled_after_ttl(config):
    config.approval_ttl_seconds = 3600
    t, client, _, clock = make(config, [pod("web-abc123-x1")])
    t.step()
    client.wait_for("task-1", "a1")
    t.step()
    clock.now += 3601
    t.step()
    assert client.cancelled == ["task-1"] and t.jobs == {}


def test_max_active_conversations(config):
    pods = [pod(f"app{i}-h{i}-x", deployment=f"app{i}", hash_=f"h{i}") for i in range(3)]
    t, client, _, _ = make(config, pods, max_active=2)
    t.step()
    assert len(client.sent) == 2
    client.finish("task-1")
    t.step()
    assert len(client.sent) == 3


def test_kagent_down_leaves_no_half_job(config):
    t, client, _, _ = make(config, [pod("web-abc123-x1")])
    client.fail_send = True
    t.step()
    assert t.jobs == {}
    client.fail_send = False
    t.step()
    assert len(client.sent) == 1


def test_client_sends_the_hitl_header_and_user(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"result": {"task": {"id": "t1", "contextId": "c1"}}}).encode()

    def fake_urlopen(req, timeout=None):
        seen["url"], seen["headers"], seen["body"] = req.full_url, dict(req.header_items()), json.loads(req.data)
        return Resp()

    monkeypatch.setattr(trig.urllib.request, "urlopen", fake_urlopen)
    client = A2AClient(TriggerSettings(kagent_url="http://kagent:8083", agent="kagent/aiops-fixer", user="me"))
    assert client.send("fix it", "m1") == {"id": "t1", "contextId": "c1"}
    assert seen["url"] == "http://kagent:8083/agents/kagent/aiops-fixer"
    headers = {k.lower(): v for k, v in seen["headers"].items()}
    assert headers["a2a-extensions"] == HITL and headers["a2a-version"] == "1.0" and headers["x-user-id"] == "me"
    assert seen["body"]["method"] == "SendMessage" and seen["body"]["params"]["message"]["messageId"] == "m1"


def test_notification_links_the_conversation_and_has_no_approve_button(config, monkeypatch):
    sent = {}
    monkeypatch.setattr(trig.urllib.request, "urlopen",
                        lambda req, timeout=None: sent.update(url=req.full_url, body=json.loads(req.data)) or
                        type("R", (), {"read": lambda self: b""})())
    config.approval_ntfy_url = "http://ntfy.local/aiops-approvals"
    job = trig.Job("demo/web/NotReady", "demo", "web", "web-x", "task-1", "ctx-1", started=0)
    ok = trig.ntfy_notify(config, TriggerSettings(ui_url="http://127.0.0.1:18080"), job,
                          [{"id": "a1", "name": "apply_fix", "args": {"action": "set_readiness_probe_path"}}])
    body = sent["body"]
    assert ok and sent["url"] == "http://ntfy.local/" and body["topic"] == "aiops-approvals"
    assert body["click"] == "http://127.0.0.1:18080/agents/ctx-1/conversation"
    assert [a["action"] for a in body["actions"]] == ["view"]   # approving happens in kagent, signed in
    assert "apply_fix" in body["message"]
    config.approval_ntfy_url = ""
    assert trig.ntfy_notify(config, TriggerSettings(), job, []) is False
