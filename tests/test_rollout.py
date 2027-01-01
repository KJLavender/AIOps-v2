"""Going back to the previous version of a Deployment."""
import copy
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from agents import approval
from agents.diagnose import DiagnoseAgent
from agents.monitor import Monitor
from agents.repair import Repairer
from agents.validate import ValidateAgent
from aiops import crd, rollout
from aiops.actions import UnsafeAction
from aiops.models import PodIssue, Symptom, ValidationResult
from test_agents import decider

REV = "deployment.kubernetes.io/revision"


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def rs(revision, ready=0, minutes=5, uid="dep-1", annotations=None, **container):
    body = {"name": "app", "image": "shop:1", **container}
    return {"metadata": {"name": f"web-{revision}", "creationTimestamp": ago(minutes),
                         "annotations": {REV: str(revision)}, "ownerReferences": [{"uid": uid}]},
            "spec": {"template": {"metadata": {"labels": {"app": "web", "pod-template-hash": str(revision)},
                                               "annotations": annotations or {}},
                                  "spec": {"containers": [body]}}},
            "status": {"readyReplicas": ready}}


def dep(revision, finished=False, **meta):
    return {"metadata": {"name": "web", "uid": "dep-1", "annotations": {REV: str(revision)}, **meta},
            "spec": {"selector": {"matchLabels": {"app": "web"}}, "template": {"spec": {"containers": [
                {"name": "app", "image": "shop:2"}]}}},
            "status": {"conditions": [{"type": "Progressing", "reason":
                                       "NewReplicaSetAvailable" if finished else "ReplicaSetUpdated"}]}}


def pod(revision, ready=False, seconds=5):
    return {"metadata": {"name": f"web-{revision}-x", "ownerReferences": [{"kind": "ReplicaSet", "name": f"web-{revision}"}]},
            "status": {"phase": "Running", "containerStatuses": [
                {"name": "app", "ready": ready, "state": {"running": {"startedAt": ago(seconds / 60)}}}]}}


def failing(revision, symptom=Symptom.CRASH_LOOP_BACKOFF, message=""):
    return PodIssue("demo", f"web-{revision}-x", "app", symptom, message, raw=pod(revision))


class Cluster:
    def __init__(self, deployment, replicasets, pods):
        self.deployment, self.replicasets, self.pods = deployment, replicasets, pods
        self.undone, self.patches = [], []

    def get(self, kind, name, namespace):
        return self.deployment

    def get_owner_deployment(self, namespace, name):
        return "web", self.deployment

    def list_replicasets(self, namespace, selector=None):
        return self.replicasets

    def list_pods(self, namespace=None, selector=None):
        return self.pods

    def pod_logs(self, *a, **k):
        return "panic: no such flag"

    def pod_events(self, *a):
        return ""

    def patch(self, *a, **k):
        self.patches.append(a)
        return 0, "", ""

    def rollout_undo(self, namespace, name, revision=""):
        self.undone.append(revision)
        return 0, "rolled back", ""


# --- comparing versions ------------------------------------------------------
def test_says_what_changed_but_no_values():
    old = rs(1, env=[{"name": "DB_PASS", "value": "hunter2"}, {"name": "MODE", "value": "a"}])
    new = rs(2, image="shop:2", env=[{"name": "DB_PASS", "value": "letmein"}, {"name": "NEW", "value": "x"}],
             args=["--token=abc123"], volumeMounts=[{"name": "v"}])
    found = rollout.changes(old, new)
    assert "app: image: shop:1 -> shop:2" in found
    assert {"app: env DB_PASS changed", "app: env MODE removed", "app: env NEW added",
            "app: volumeMounts changed"} <= set(found)
    assert not any(secret in " ".join(found) for secret in ("hunter2", "letmein", "abc123"))


def test_probe_headers_are_not_shown():
    probe = {"httpGet": {"path": "/", "httpHeaders": [{"name": "X-Key", "value": "s3cret"}]}}
    assert "s3cret" not in " ".join(rollout.changes(rs(1), rs(2, readinessProbe=probe)))


def test_goes_back_one_version():
    change = rollout.last_change(dep(3), [rs(1), rs(2), rs(3, image="shop:2")], failing(3))
    assert (change["from"], change["to"], change["oldPodsReady"]) == ("3", "2", 0)


def test_prefers_the_version_whose_pods_still_work():
    # 2 was already bad and 3 was meant to fix it; 1 is still serving.
    change = rollout.last_change(dep(3), [rs(1, ready=2), rs(2, image="shop:x"), rs(3, image="shop:y")], failing(3))
    assert change["to"] == "1" and change["oldPodsReady"] == 2


def test_nothing_to_go_back_to():
    newest = rs(3, image="shop:2")
    assert rollout.last_change(dep(1), [rs(1)], failing(1)) == {}  # first version
    assert rollout.last_change(dep(3), [rs(2, uid="other"), newest], failing(3)) == {}  # another Deployment's
    assert rollout.last_change(dep(3), [rs(2), newest], failing(2)) == {}  # an old pod is failing, not a new one
    restarted = rs(3, annotations={"kubectl.kubernetes.io/restartedAt": "now"})
    assert rollout.last_change(dep(3), [rs(2), restarted], failing(3)) == {}  # only a restart
    assert rollout.last_change(dep(3), [rs(2), newest], failing(3), bad={2}) == {}


def test_only_an_annotation_changed():
    # Found by the repair exam: an annotation restarts the pods to read a changed ConfigMap. The
    # older version reads the same ConfigMap.
    versions = [rs(1, image="shop:0"), rs(2), rs(3, annotations={"config-version": "7"})]
    assert rollout.last_change(dep(3), versions, failing(3)) == {}  # nor version 1: 2 may have been fine
    with pytest.raises(UnsafeAction, match="runs the same"):
        rollout.plan(dep(3), versions, {"from": "3", "to": "2"})
    both = rs(3, image="shop:2", annotations={"config-version": "7"})
    assert rollout.last_change(dep(3), [rs(2), both], failing(3))["to"] == "2"


@pytest.mark.parametrize("symptom, message, old, new, expected", [
    (Symptom.ERR_IMAGE_PULL, "", {}, {"image": "shop:nope"}, True),
    (Symptom.ERR_IMAGE_PULL, "", {}, {"args": ["x"]}, False),  # the registry is down, not the version bad
    # Seen on kind: the ConfigMap was deleted, and the older version needs it too.
    (Symptom.CREATE_CONTAINER_CONFIG_ERROR, 'configmap "conf" not found',
     {"envFrom": [{"configMapRef": {"name": "conf"}}]},
     {"envFrom": [{"configMapRef": {"name": "conf"}}], "args": ["x"]}, False),
    (Symptom.CREATE_CONTAINER_CONFIG_ERROR, 'configmap "conf" not found',
     {}, {"envFrom": [{"configMapRef": {"name": "conf"}}]}, True),
    (Symptom.PENDING, "Insufficient memory", {}, {"resources": {"requests": {"memory": "900Gi"}}}, True),
    (Symptom.PENDING, "Insufficient memory", {}, {"image": "shop:2"}, False),
])
def test_only_when_the_change_can_explain_it(symptom, message, old, new, expected):
    change = rollout.last_change(dep(2), [rs(1, **old), rs(2, **new)], failing(2, symptom, message))
    assert bool(change) is expected


def test_versions_we_repaired_or_undid_are_bad(store):
    def rem(phase, before, name="web"):
        return {"spec": {"target": {"namespace": "demo", "deployment": name}},
                "status": {"phase": phase, "revisionBefore": before}}
    rems = [rem("Validated", "4"), rem("RolledBack", "7"), rem("Validated", "9", "other"), rem("Rejected", None)]
    assert rollout.bad_versions(rems, "demo", "web") == {4, 7, 8}


@pytest.mark.parametrize("finished, minutes, expected", [
    (True, 10, True),       # came up, broke soon after
    (True, 600, False),     # worked for hours: something else is wrong
    (False, 600, True),     # never came up
])
def test_only_a_fresh_or_never_working_version_is_suspicious(finished, minutes, expected):
    change = {"finished": finished, "minutesAgo": minutes}
    assert rollout.suspicious(change, 60) is expected
    assert not rollout.suspicious(change, 0) and not rollout.suspicious({}, 60)


# --- the whole way through ---------------------------------------------------
def broken(config, store, cluster, symptom=Symptom.CRASH_LOOP_BACKOFF):
    mon = Monitor(config, cluster, store)
    mon.collector.scan = lambda: [PodIssue("demo", cluster.pods[0]["metadata"]["name"], "app", symptom,
                                           "back-off", raw=cluster.pods[0])]
    mon.step()
    agent = DiagnoseAgent(config, store, decider(config))
    return agent.handle(store.list("incidents")[-1])


def cluster(**kw):
    return Cluster(dep(2, **kw), [rs(1, ready=1), rs(2, image="shop:2")], [pod(2)])


def test_a_person_approves_then_the_named_version_comes_back(config, store):
    kube = cluster()
    rem = broken(config, store, kube)
    assert crd.phase(rem) == crd.AWAITING_APPROVAL  # a rule found it, a person still decides
    assert rem["spec"]["source"] == "rule" and rem["spec"]["params"] == {"from": "2", "to": "1"}
    assert "image: shop:1 -> shop:2" in rem["spec"]["summary"]
    Repairer(config, kube, store).step()
    assert not kube.undone

    assert approval.decide(store, rem["metadata"]["name"], True, who="cli")[0] == 200
    Repairer(config, kube, store).step()
    assert kube.undone == ["1"] and not kube.patches

    val = ValidateAgent(config, kube, store)
    val.validator.validate = lambda target: ValidationResult(True, "ok")
    val.check(store.get("remediations", rem["metadata"]["name"]))
    assert crd.phase(store.list("incidents")[0]) == crd.RESOLVED
    assert store.list("lessons") == []  # must not go back by itself next time


def test_going_back_did_not_help_so_it_is_undone(config, store):
    kube = cluster()
    rem = broken(config, store, kube)
    approval.decide(store, rem["metadata"]["name"], True)
    repair = Repairer(config, kube, store)
    repair.step()
    store.set_status(store.get("remediations", rem["metadata"]["name"]), crd.FAILED, "not Ready")
    repair.step()
    assert kube.undone == ["1", ""]
    assert crd.phase(store.list("remediations")[0]) == crd.ROLLED_BACK


@pytest.mark.parametrize("change, reason", [
    (lambda k: k.deployment["metadata"]["annotations"].update({REV: "3"}), "version 3 now"),
    (lambda k: k.replicasets.pop(0), "no longer kept"),
    (lambda k: k.pods.__setitem__(0, pod(2, ready=True, seconds=300)), "works again"),
    (lambda k: k.deployment["metadata"].update(labels={"argocd.argoproj.io/instance": "shop"}), "Argo CD"),
])
def test_repair_looks_again_after_the_approval(config, store, change, reason):
    kube = cluster()
    rem = broken(config, store, kube)
    approval.decide(store, rem["metadata"]["name"], True)
    change(kube)
    Repairer(config, kube, store).step()
    assert not kube.undone
    rem = store.list("remediations")[0]
    assert crd.phase(rem) == crd.REJECTED and reason in rem["status"]["message"]


def test_an_app_that_just_restarted_has_not_recovered():
    assert not rollout.recovered([pod(2, ready=True, seconds=5)])
    assert rollout.recovered([pod(2, ready=True, seconds=300)])
    assert not rollout.recovered([pod(2, ready=True, seconds=300), pod(2)])
    assert not rollout.recovered([])


def test_a_note_on_the_app_reaches_the_person_who_approves(config, store, monkeypatch):
    sent = {}
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=10: sent.update(json.loads(req.data)) or io.BytesIO())
    config.approval_ntfy_url = "http://ntfy.example/t"
    kube = cluster()
    kube.deployment["metadata"]["annotations"]["ops.example.com/hold"] = "Marek: no orders until\nthe prices are right"
    rem = broken(config, store, kube)
    assert crd.phase(rem) == crd.AWAITING_APPROVAL
    assert "Note on the app: ops.example.com/hold: Marek: no orders until the prices are right" in sent["message"]


def test_gitops_gets_advice_only(config, store):
    rem = broken(config, store, cluster(labels={"argocd.argoproj.io/instance": "shop"}))
    assert crd.phase(rem) == crd.RECOMMENDED and "Git" in rem["spec"]["summary"]


def test_not_proposed_again_after_a_no(config, store):
    kube = cluster()
    rem = broken(config, store, kube)
    approval.decide(store, rem["metadata"]["name"], False)
    again = decider(config).decide(store.list("incidents")[0]["spec"], [], store.list("remediations"))[0]
    assert again["action"] is None


def test_switched_off(config, store):
    config.bad_rollout_window_minutes = 0
    rem = broken(config, store, cluster())
    assert rem["spec"]["action"] is None
    assert "lastChange" not in store.list("incidents")[0]["spec"]["evidence"]


@pytest.mark.parametrize("params", [{}, {"from": "2"}, {"from": "2", "to": "2"}, {"from": "2", "to": "9"},
                                    {"from": "2", "to": "1; rm -rf /"}, {"from": "1", "to": "1"}])
def test_bad_parameters_are_refused(params):
    kube = cluster()
    with pytest.raises(UnsafeAction):
        rollout.plan(kube.deployment, kube.replicasets, params)
    with pytest.raises(UnsafeAction):
        rollout.plan(kube.deployment, copy.deepcopy(kube.replicasets), {"from": "2", "to": "1"}, bad={1})
