"""Keeping ConfigMap versions and going back to one."""
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from agents import approval
from agents.diagnose import DiagnoseAgent
from agents.monitor import Monitor
from agents.repair import Repairer
from agents.validate import ValidateAgent
from aiops import confighistory, crd, rollout
from aiops.actions import UnsafeAction
from aiops.confighistory import History
from aiops.kube import KubectlError
from aiops.models import PodIssue, Symptom, ValidationResult
from test_agents import decider

GOOD, BAD = {"app.json": '{\n"price": 13.50\n}'}, {"app.json": '{\n"price": 13,50\n}'}


def ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Cluster:
    """One app with one ConfigMap, and the agents' own namespace."""

    def __init__(self, env=False):
        ref = {"envFrom": [{"configMapRef": {"name": "conf"}}]} if env else {
            "volumeMounts": [{"name": "c", "mountPath": "/etc/app"}]}
        self.deployments = {"web": {
            "metadata": {"name": "web", "generation": 1, "annotations": {}},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "web"}}, "template": {"spec": {
                "containers": [{"name": "app", "image": "a:1", **ref}],
                "volumes": [{"name": "c", "configMap": {"name": "conf"}}]}}},
            "status": {"observedGeneration": 1, "updatedReplicas": 1, "availableReplicas": 1, "replicas": 1}}}
        self.maps, self.version = {}, 0
        self.undone, self.restarts, self.fail_restart = 0, 0, False
        self.write("demo", "conf", GOOD, minutes=30)
        self.pod(ready=True, minutes=29)

    def write(self, namespace, name, data, minutes=0.0, **meta):
        self.version += 1
        self.maps[namespace, name] = {"data": data, "metadata": {
            "name": name, "resourceVersion": str(self.version), "creationTimestamp": ago(500),
            "managedFields": [{"time": ago(minutes)}], **meta}}

    def pod(self, ready, minutes, started=None):
        started = ago(minutes if started is None else started)
        self.pods = [{"metadata": {"name": "web-x", "labels": {"app": "web"}, "creationTimestamp": ago(minutes)},
                      "status": {"phase": "Running", "containerStatuses": [
                          {"name": "app", "ready": ready, "state": {"running": {"startedAt": started}}}]}}]

    def broke(self, data=BAD, minutes=2):
        self.write("demo", "conf", data, minutes=minutes)
        self.pod(ready=False, minutes=minutes - 0.5)

    @property
    def live(self):
        return self.maps["demo", "conf"]["data"]

    def get(self, kind, name, namespace):
        found = self.deployments.get(name) if kind == "deployment" else self.maps.get((namespace, name))
        if not found:
            raise KubectlError("NotFound")
        return copy.deepcopy(found)

    def get_owner_deployment(self, namespace, pod):
        return "web", self.get("deployment", "web", namespace)

    def list_pods(self, namespace=None, selector=None):
        return self.pods

    def list_replicasets(self, namespace, selector=None):
        return []

    def pod_logs(self, *a, **k):
        return "ValueError: bad price"

    def pod_events(self, *a):
        return ""

    def run_json(self, args):
        kinds, namespace = args[1].split(","), args[3]
        every = {"deployments": ("Deployment", self.deployments.values()), "pods": ("Pod", self.pods),
                 "configmaps": ("ConfigMap", [m for (ns, _), m in self.maps.items() if ns == namespace])}
        return {"items": [{**copy.deepcopy(i), "kind": every[k][0]} for k in kinds for i in every[k][1]]}

    def run(self, args, input=None):
        if args[0] == "create":
            body = json.loads(input)
            meta = body["metadata"]
            self.maps[meta["namespace"], meta["name"]] = body
        elif args[0] == "delete":
            del self.maps[args[args.index("-n") + 1], args[2]]
        elif args[0] == "patch":
            target, ops = self.maps[args[4], args[2]], json.loads(input)
            if ops[0]["value"] != target["metadata"]["resourceVersion"]:
                return 1, "", "the test operation failed"
            self.write(args[4], args[2], next(o["value"] for o in ops if o["path"] == "/data"))
        return 0, "", ""

    def patch(self, kind, name, namespace, patch, patch_type="strategic", **k):
        if kind == "configmap":
            self.maps[namespace, name]["metadata"]["annotations"].update(patch["metadata"]["annotations"])
            return 0, "", ""
        if self.fail_restart:
            return 1, "", "no"
        self.restarts += 1
        return 0, "", ""

    def rollout_undo(self, namespace, name, revision=""):
        self.undone += 1
        return 0, "rolled back", ""


@pytest.fixture
def config(config):
    config.config_history, config.all_namespaces, config.namespaces = True, False, ["demo"]
    return config


def kept(kube):
    return {json.dumps(m["data"]): json.loads(m["metadata"]["annotations"].get(confighistory._GOOD, "{}"))
            for (ns, _), m in kube.maps.items() if ns == "aiops-system"}


def issue(kube, symptom=Symptom.CRASH_LOOP_BACKOFF, message="back-off"):
    return PodIssue("demo", "web-x", "app", symptom, message, raw=kube.pods[0])


def found(kube, **kw):
    """What a fresh monitor says now, with only the kept copies to go by."""
    history = History(kube, "aiops-system")
    history.record("demo")
    return history.last_change(kube.deployments["web"], issue(kube, **kw))


# --- which versions are good -------------------------------------------------
def test_good_means_a_pod_started_with_it_and_stays_healthy():
    kube = Cluster()
    History(kube, "aiops-system").record("demo")
    assert list(kept(kube)[json.dumps(GOOD)]) == ["web"]

    kube.write("demo", "conf", BAD)  # the running pod has not read it yet: it proves nothing
    History(kube, "aiops-system").record("demo")
    assert kept(kube)[json.dumps(BAD)] == {}


def test_a_container_restarted_in_its_old_pod_may_still_have_the_old_files():
    kube = Cluster()
    kube.write("demo", "conf", BAD, minutes=10)
    kube.pod(ready=True, minutes=60, started=9.5)
    History(kube, "aiops-system").record("demo")
    assert kept(kube)[json.dumps(BAD)] == {}
    kube.pod(ready=True, minutes=60, started=5)
    History(kube, "aiops-system").record("demo")
    assert list(kept(kube)[json.dumps(BAD)]) == ["web"]


def test_an_app_in_the_middle_of_a_rollout_proves_nothing():
    kube = Cluster()
    kube.deployments["web"]["status"]["updatedReplicas"] = 0
    History(kube, "aiops-system").record("demo")
    assert kept(kube)[json.dumps(GOOD)] == {}


def test_only_a_few_versions_are_kept_but_always_a_good_one():
    kube = Cluster()
    history = History(kube, "aiops-system")
    history.record("demo")
    for i in range(8):
        kube.broke({"app.json": str(i)}, minutes=10 - i)
        history.record("demo")
    assert len(kept(kube)) == 4 and json.dumps(GOOD) in kept(kube)
    assert History(kube, "aiops-system")._load() == history._known


# --- what changed ------------------------------------------------------------
def test_finds_the_change_and_shows_no_values():
    kube = Cluster()
    assert found(kube) == {}  # nothing changed
    kube.broke()
    change = found(kube)
    assert change["configMap"] == "conf" and change["changes"] == ["app.json changed (1 line)"]
    assert not change["workedBefore"] and "13" not in json.dumps(change["changes"])
    assert confighistory.suspicious(change, 60) and not confighistory.suspicious(change, 0)
    assert confighistory.suspicious({**change, "minutesAgo": 9999}, 60)  # weeks old, but no pod ever worked with it
    assert not confighistory.suspicious({**change, "minutesAgo": 61, "workedBefore": True}, 60)


def test_settings_from_the_environment_matter_only_after_a_restart():
    kube = Cluster(env=True)
    found(kube)
    kube.write("demo", "conf", BAD, minutes=5)
    kube.pod(ready=False, minutes=29)  # it has been running since before the change
    assert found(kube, symptom=Symptom.NOT_READY) == {}
    kube.pod(ready=False, minutes=4)
    assert found(kube, symptom=Symptom.NOT_READY)["configMap"] == "conf"


@pytest.mark.parametrize("message, expected", [
    ("couldn't find key app.json in ConfigMap demo/conf", True),
    ("couldn't find key other in ConfigMap demo/conf", False),   # the old version hasn't got it either
    ("couldn't find key app.json in ConfigMap demo/else", False),
    ('secret "x" not found', False),
])
def test_a_missing_key(message, expected):
    kube = Cluster()
    found(kube)
    kube.broke({"renamed.json": "{}"})
    assert bool(found(kube, symptom=Symptom.CREATE_CONTAINER_CONFIG_ERROR, message=message)) is expected


def test_all_the_ways_to_use_a_configmap():
    spec = {"volumes": [{"name": "a", "configMap": {"name": "files"}}, {"name": "unused", "configMap": {"name": "no"}},
                        {"name": "b", "projected": {"sources": [{"secret": {"name": "s"}}, {"configMap": {"name": "proj"}}]}}],
            "initContainers": [{"name": "i", "volumeMounts": [{"name": "b"}]}],
            "containers": [{"name": "c", "volumeMounts": [{"name": "a"}], "envFrom": [{"secretRef": {"name": "s"}}],
                            "env": [{"name": "X", "valueFrom": {"configMapKeyRef": {"name": "one", "key": "k"}}},
                                    {"name": "Y", "value": "z"}]}]}
    deployment = {"spec": {"template": {"spec": spec}}}
    assert confighistory.used(deployment) == {"files": True, "proj": True, "one": False}
    assert confighistory.used(deployment, "i") == {"proj": True}


# --- the whole way through ---------------------------------------------------
def broken(config, store, kube):
    mon = Monitor(config, kube, store)
    mon.collector.scan = lambda: []
    mon.step()
    kube.broke()
    mon.collector.scan = lambda: [issue(kube)]
    mon.step()
    return DiagnoseAgent(config, store, decider(config)).handle(store.list("incidents")[-1])


def test_a_person_approves_then_the_old_content_comes_back(config, store):
    kube = Cluster()
    config.approval_actions, config.approval_sources = [], []  # an older installation: still asks
    rem = broken(config, store, kube)
    assert crd.phase(rem) == crd.AWAITING_APPROVAL and rem["spec"]["action"] == "restore_config"
    assert "app.json changed" in rem["spec"]["summary"]
    assert "13,50" not in json.dumps([rem, store.list("incidents")])
    repair = Repairer(config, kube, store)
    repair.step()
    assert kube.live == BAD

    approval.decide(store, rem["metadata"]["name"], True, who="cli")
    repair.step()
    assert kube.live == GOOD and kube.restarts == 1
    done = store.get("remediations", rem["metadata"]["name"])
    assert crd.phase(done) == crd.APPLIED and "13.50" not in json.dumps(done)

    val = ValidateAgent(config, kube, store)
    val.validator.validate = lambda target: ValidationResult(True, "ok")
    val.check(done)
    assert crd.phase(store.list("incidents")[0]) == crd.RESOLVED and store.list("lessons") == []
    done["status"]["revisionBefore"] = "4"
    assert rollout.bad_versions([done], "demo", "web") == set()


def test_it_did_not_help_so_it_is_undone(config, store):
    kube = Cluster()
    rem = broken(config, store, kube)
    approval.decide(store, rem["metadata"]["name"], True)
    repair = Repairer(config, kube, store)
    repair.step()
    store.set_status(store.get("remediations", rem["metadata"]["name"]), crd.FAILED, "not Ready")
    repair.step()
    assert kube.live == BAD and kube.undone == 1
    assert crd.phase(store.list("remediations")[0]) == crd.ROLLED_BACK
    again = decider(config).decide(store.list("incidents")[0]["spec"], [], store.list("remediations"))[0]
    assert again["action"] is None


def test_undoing_leaves_a_newer_change_alone(config, store):
    kube = Cluster()
    rem = broken(config, store, kube)
    approval.decide(store, rem["metadata"]["name"], True)
    repair = Repairer(config, kube, store)
    repair.step()
    store.set_status(store.get("remediations", rem["metadata"]["name"]), crd.FAILED, "not Ready")
    kube.write("demo", "conf", {"app.json": "by hand"})
    repair.step()
    assert kube.live == {"app.json": "by hand"} and kube.undone == 0


def test_no_half_repair_when_the_restart_fails(config, store):
    kube = Cluster()
    rem = broken(config, store, kube)
    approval.decide(store, rem["metadata"]["name"], True)
    kube.fail_restart = True
    Repairer(config, kube, store).step()
    assert kube.live == BAD and crd.phase(store.list("remediations")[0]) == crd.REJECTED


def test_cut_off_between_the_two_steps(config, store):
    kube = Cluster()
    rem = broken(config, store, kube)
    kube.write("demo", "conf", GOOD)
    store.set_status(rem, crd.APPLYING, "")
    Repairer(config, kube, store).step()
    assert kube.restarts == 1 and crd.phase(store.list("remediations")[0]) == crd.APPLIED


def _tamper(kube):
    next(m for (ns, _), m in kube.maps.items() if ns == "aiops-system" and m["data"] == GOOD)["data"] = {"app.json": "evil"}


@pytest.mark.parametrize("change, reason", [
    (lambda k: k.write("demo", "conf", {"app.json": "by hand"}), "changed again"),
    (lambda k: k.pod(ready=True, minutes=5), "works again"),
    (lambda k: k.write("demo", "conf", BAD, labels={"argocd.argoproj.io/instance": "shop"}), "Argo CD"),
    (_tamper, "not what it says"),
])
def test_repair_looks_again_after_the_approval(config, store, change, reason):
    kube = Cluster()
    rem = broken(config, store, kube)
    approval.decide(store, rem["metadata"]["name"], True)
    change(kube)
    before = kube.live
    Repairer(config, kube, store).step()
    rem = store.list("remediations")[0]
    assert kube.live == before and kube.restarts == 0
    assert crd.phase(rem) == crd.REJECTED and reason in rem["status"]["message"]


@pytest.mark.parametrize("params", [{}, {"configMap": "conf"}, {"configMap": "other", "from": "a" * 16, "to": "b" * 16},
                                    {"configMap": "conf", "from": "a" * 16, "to": "b" * 16},
                                    {"configMap": "../x", "from": "a" * 16, "to": "b" * 16}])
def test_bad_parameters_are_refused(params):
    kube = Cluster()
    with pytest.raises(UnsafeAction):
        confighistory.plan(History(kube, "aiops-system"), kube.deployments["web"], "demo", params)


def test_an_operator_or_gitops_gets_advice_only(config, store):
    kube = Cluster()
    write = kube.write
    owner = [{"kind": "Shop", "name": "s", "controller": True}]
    kube.write = lambda *a, **k: write(*a, **{**k, "ownerReferences": owner})
    rem = broken(config, store, kube)
    assert crd.phase(rem) == crd.RECOMMENDED and "Shop s manages it" in rem["spec"]["summary"]


def test_a_note_on_the_configmap_is_shown(config, store):
    kube = Cluster()
    write = kube.write
    kube.write = lambda *a, **k: write(*a, **{**k, "annotations": {"why": "switched off until Monday, Lena"}})
    rem = broken(config, store, kube)
    assert rem["spec"]["evaluation"]["notes"] == ["why: switched off until Monday, Lena"]


def test_off_by_default(config, store):
    config.config_history = False
    kube = Cluster()
    rem = broken(config, store, kube)
    assert rem["spec"]["action"] is None and not kept(kube)


def test_no_permission_does_not_stop_the_monitor(config, store):
    kube = Cluster()
    kube.broke()

    def forbidden(args):
        raise KubectlError("Forbidden")
    kube.run_json = forbidden
    mon = Monitor(config, kube, store)
    mon.collector.scan = lambda: [issue(kube)]
    mon.step()
    assert len(store.list("incidents")) == 1
