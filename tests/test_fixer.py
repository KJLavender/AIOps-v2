"""The MCP fix tools: an LLM picks the action, the gates stay ours."""
from datetime import datetime, timedelta, timezone

import pytest

from agents.fixer import FixTools
from aiops.kube import KubectlError
from aiops.models import ValidationResult

PROBE_404 = "Warning  Unhealthy  pod/web-abc  Readiness probe failed: HTTP probe failed with statuscode: 404"
PROBE_REFUSED = ("Warning  Unhealthy  pod/web-abc  Readiness probe failed: Get \"http://10.0.0.5:8080/healthz\": "
                 "dial tcp 10.0.0.5:8080: connect: connection refused")


def deployment(path="/healthz"):
    c = {"name": "app", "image": "nginx:1.27", "ports": [{"containerPort": 8080}],
         "readinessProbe": {"httpGet": {"path": path, "port": 8080}}}
    return {"metadata": {"name": "web", "annotations": {"deployment.kubernetes.io/revision": "2"}},
            "spec": {"selector": {"matchLabels": {"app": "web"}}, "template": {"spec": {"containers": [c]}}}}


def pod(ready=False, name="web-abc"):
    started = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    return {"metadata": {"name": name, "namespace": "demo", "creationTimestamp": started},
            "status": {"phase": "Running", "podIP": "10.0.0.5",
                       "containerStatuses": [{"name": "app", "ready": ready, "restartCount": 0,
                                              "state": {"running": {"startedAt": started}}}]}}


class FakeKube:
    def __init__(self, pod_obj=None, events=PROBE_404, logs=""):
        self.pod = pod_obj or pod()
        self.dep = deployment()
        self.events, self.logs = events, logs
        self.calls, self.patches, self.undone = [], [], []

    def get(self, kind, name, namespace):
        self.calls.append(("get", kind, name, namespace))
        if kind == "pod":
            if name != self.pod["metadata"]["name"]:
                raise KubectlError(f'pods "{name}" not found')
            return self.pod
        return self.dep

    def get_owner_deployment(self, namespace, pod_name):
        return "web", self.dep

    def list_pods(self, namespace=None, selector=None):
        return [self.pod]

    def pod_logs(self, namespace, pod_name, container=None, previous=False):
        return "" if previous else self.logs

    def pod_events(self, namespace, pod_name):
        return self.events

    def patch(self, kind, name, namespace, patch, **kw):
        self.patches.append((name, patch))
        return 0, "patched", ""

    def rollout_undo(self, namespace, name):
        self.undone.append(name)
        return 0, "rolled back", ""


class FakeValidator:
    def __init__(self, success=True):
        self.success, self.calls = success, []

    def validate(self, diagnosis):
        self.calls.append((diagnosis.target_namespace, diagnosis.target_name))
        return ValidationResult(self.success, "Running & Ready & stable" if self.success else "pods not Ready")


def tools(config, kube=None, validator=None, status=200):
    return FixTools(config, kube or FakeKube(), validator=validator or FakeValidator(),
                    status_of=lambda url: status)


# --- inspect -----------------------------------------------------------------
def test_inspect_healthy_pod(config):
    t = tools(config, FakeKube(pod(ready=True)))
    out = t.inspect_workload("demo", "web-abc")
    assert out["ok"] and out["healthy"] and "evidence" not in out


def test_inspect_reports_symptom_allowed_actions_and_redacted_evidence(config):
    t = tools(config, FakeKube(logs="db password=hunter2\nGET /healthz 404"))
    out = t.inspect_workload("demo", "web-abc")
    assert out["symptom"] == "NotReady" and out["deployment"] == "web"
    assert set(out["allowedActions"]) == {"set_readiness_probe_path", "rollout_restart"}
    assert "hunter2" not in out["evidence"]["logs"] and "<redacted>" in out["evidence"]["logs"]


@pytest.mark.parametrize("namespace,pod_name", [
    ("demo", "--all-namespaces"),          # would be read as a kubectl flag
    ("demo", "web abc"),
    ("-n", "web-abc"),
    ("kube-system", "coredns-1"),          # protected
    ("aiops-system", "monitor-1"),         # our own namespace
    ("kagent", "agent-1"),                 # the platform calling us
])
def test_bad_or_protected_targets_never_reach_kubectl(config, namespace, pod_name):
    kube = FakeKube()
    out = tools(config, kube).inspect_workload(namespace, pod_name)
    assert out == {"ok": False, "result": "refused", "reason": out["reason"]}
    assert kube.calls == []


def test_unwatched_namespace_refused(config):
    config.all_namespaces, config.namespaces = False, ["demo"]
    kube = FakeKube()
    assert not tools(config, kube).inspect_workload("other", "web-abc")["ok"]
    assert kube.calls == []
    assert tools(config, kube).inspect_workload("demo", "web-abc")["ok"]


def test_missing_pod_refused(config):
    out = tools(config).inspect_workload("demo", "nope")
    assert not out["ok"] and "not found" in out["reason"]


# --- check -------------------------------------------------------------------
@pytest.mark.parametrize("params", [None, {}, {"path": " "}])
def test_a_forgotten_parameter_is_asked_for_instead_of_ending_the_talk(config, params):
    out = tools(config).check_fix("demo", "web-abc", "set_readiness_probe_path", params)
    assert not out["ok"] and '"path"' in out["reason"]
    assert "again" in out["next"] and "do not call" not in out["next"]
    refused = tools(config).check_fix("demo", "web-abc", "rollout_restart")
    assert "do not call" in refused["next"]
    assert "set_readiness_probe_path" in refused["next"]   # what it can still try
    assert "Not tried" not in tools(config).check_fix("kube-system", "x", "rollout_restart")["next"]


def test_check_fix_describes_change_without_patching(config):
    kube = FakeKube()
    out = tools(config, kube).check_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert out["ok"] and "/healthz -> /" in out["change"]
    assert '"params": {"path": "/"}' in out["next"]   # the whole call, so nothing gets lost
    assert kube.patches == []


def test_apply_without_the_parameter_changes_nothing_and_says_what_is_missing(config):
    kube = FakeKube()
    out = tools(config, kube).apply_fix("demo", "web-abc", "set_readiness_probe_path", {})
    assert out["result"] == "refused" and '"path"' in out["reason"] and "check_fix" in out["next"]
    assert kube.patches == []


@pytest.mark.parametrize("action,params", [
    ("set_image", {"image": "evil/miner"}),            # not in the LLM catalog at all
    ("set_env", {"name": "DB_HOST", "value": "db.local"}),
    ("set_memory_limit", {"memory": "1Gi"}),          # an OOM fix: the pod isn't OOMKilled
    ("set_readiness_probe_path", {"path": "/x; rm -rf /"}),
    ("set_readiness_probe_path", {"path": "/healthz"}),  # no change
    ("delete_namespace", {}),
    ("set_readiness_probe_path", {"path": ["/"]}),
    ("set_readiness_probe_path", "/"),
])
def test_unsafe_proposals_refused(config, action, params):
    kube = FakeKube()
    t = tools(config, kube)
    assert not t.check_fix("demo", "web-abc", action, params)["ok"]
    assert not t.apply_fix("demo", "web-abc", action, params)["ok"]
    assert kube.patches == []


def test_healthy_pod_has_nothing_to_fix(config):
    out = tools(config, FakeKube(pod(ready=True))).check_fix("demo", "web-abc", "rollout_restart")
    assert not out["ok"] and "healthy" in out["reason"]


def test_restart_refused_when_latest_probe_failure_is_connection_refused(config):
    kube = FakeKube(events=PROBE_REFUSED)
    out = tools(config, kube).apply_fix("demo", "web-abc", "rollout_restart")
    assert not out["ok"] and "connection refused" in out["reason"]
    assert kube.patches == []


def test_probe_path_change_refused_without_probe_failure_evidence(config):
    kube = FakeKube(events="Normal  Pulled  pod/web-abc  image pulled")
    out = tools(config, kube).apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert not out["ok"] and "no evidence" in out["reason"]
    assert kube.patches == []


def test_precheck_blocks_path_the_pod_does_not_serve(config):
    kube = FakeKube()
    out = tools(config, kube, status=404).apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert not out["ok"] and "answered 404" in out["reason"]
    assert kube.patches == []


# --- apply -------------------------------------------------------------------
def test_apply_patches_rebuilt_change_and_validates(config):
    kube, validator = FakeKube(), FakeValidator()
    out = tools(config, kube, validator).apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert out["ok"] and out["result"] == "validated"
    assert kube.patches == [("web", {"spec": {"template": {"spec": {"containers": [
        {"name": "app", "readinessProbe": {"httpGet": {"path": "/"}}}]}}}})]
    assert validator.calls == [("demo", "web")]
    assert kube.undone == []


def test_failed_validation_rolls_back_and_is_never_retried(config):
    kube = FakeKube()
    t = tools(config, kube, FakeValidator(success=False))
    out = t.apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert out["result"] == "rolled_back" and kube.undone == ["web"]
    again = t.apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert not again["ok"] and "rolled back before" in again["reason"]
    assert len(kube.patches) == 1


def test_dry_run_and_disabled_auto_fix_change_nothing(config):
    kube = FakeKube()
    config.dry_run = True
    assert tools(config, kube).apply_fix("demo", "web-abc", "set_readiness_probe_path",
                                         {"path": "/"})["result"] == "dry_run"
    config.dry_run, config.auto_fix = False, False
    out = tools(config, kube).apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert not out["ok"] and "disabled" in out["reason"]
    assert kube.patches == []


def test_patch_failure_reported(config):
    kube = FakeKube()
    kube.patch = lambda *a, **kw: (1, "", "forbidden")
    out = tools(config, kube).apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert out["result"] == "patch_failed" and "forbidden" in out["reason"]


# --- lessons from the kagent run -----------------------------------------------
def test_restart_refused_when_latest_probe_failure_is_4xx(config):
    kube = FakeKube(events=PROBE_REFUSED + "\n" + PROBE_404)   # startup refusal, then 404s
    out = tools(config, kube).check_fix("demo", "web-abc", "rollout_restart")
    assert not out["ok"] and "statuscode: 404" in out["reason"]
    assert "do not call it" in out["next"]   # the model asked for approval of a refused restart on kind


def test_restart_allowed_for_exec_probe_then_rolled_back(config):
    # case-exec-probe: a restart is a fair try, validation decides, rollback undoes it.
    kube = FakeKube(events="Warning  Unhealthy  pod/web-abc  Readiness probe failed: cat: can't open '/tmp/ready'")
    kube.dep["spec"]["template"]["spec"]["containers"][0]["readinessProbe"] = {"exec": {"command": ["cat", "/tmp/ready"]}}
    t = tools(config, kube, FakeValidator(success=False))
    assert not t.check_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})["ok"]  # no HTTP probe
    out = t.apply_fix("demo", "web-abc", "rollout_restart")
    assert out["result"] == "rolled_back" and kube.undone == ["web"]


def test_params_help_has_no_sample_values_to_copy(config):
    out = tools(config).inspect_workload("demo", "web-abc")
    path_help = out["allowedActions"]["set_readiness_probe_path"]["path"]
    assert not path_help.startswith("/") and "2xx" in path_help


def test_apply_result_tells_the_model_to_report(config):
    out = tools(config).apply_fix("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert out["result"] == "validated" and "Reply to the user" in out["next"]
    rolled = tools(config, validator=FakeValidator(success=False)).apply_fix(
        "demo", "web-abc", "set_readiness_probe_path", {"path": "/"})
    assert rolled["result"] == "rolled_back" and "next" in rolled
    refused = tools(config).apply_fix("demo", "web-abc", "set_image", {"image": "evil/miner"})
    assert refused["result"] == "refused" and "next" not in refused
