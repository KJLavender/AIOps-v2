import copy
import urllib.error

import pytest

from agents.diagnose import Decider
from agents.monitor import Monitor
from aiops import casebook, crd, logsearch
from aiops.config import Config
from aiops.judge import Judge
from aiops.llm import ollama
from aiops.llm.base import LLMInput
from aiops.models import PodIssue, Symptom
from aiops.websearch import WebSearch

EVENTS_404 = "10:00 Warning Unhealthy pod/x Readiness probe failed: HTTP probe failed with statuscode: 404"
CONTAINER = {"name": "app", "image": "shop:1", "readinessProbe": {"httpGet": {"path": "/healthz", "port": 8080}}, "env": []}


def incident(name="inc-1", workload="shop", evidence=None):
    return {"kind": "Incident", "metadata": {"name": name}, "spec": {
        "key": f"demo/{workload}/NotReady", "symptom": "NotReady", "message": "not Ready",
        "target": {"namespace": "demo", "pod": f"{workload}-1", "deployment": workload, "container": "app"},
        "evidence": evidence or {"events": EVENTS_404, "logs": "INFO started", "container": copy.deepcopy(CONTAINER)}}}


@pytest.fixture
def es(monkeypatch):
    """Stands in for Elasticsearch: remembers documents, answers searches with all of them."""
    class Fake:
        docs, down = {}, False

        def call(self, config, path, body):
            if self.down:
                raise OSError("refused")
            if "_create" in path:
                name = path.rsplit("/", 1)[1]
                if name in self.docs:
                    raise urllib.error.HTTPError(path, 409, "exists", {}, None)
                self.docs[name] = body
                return {}
            return {"hits": {"hits": [{"_source": d} for d in self.docs.values() if d["result"] in casebook.KNOWN]}}
    fake = Fake()
    fake.docs = {}
    monkeypatch.setattr(logsearch, "call", fake.call)
    return fake


@pytest.fixture
def config():
    return Config(es_url="http://es:9200", llm_enabled=False)


class Kube:
    def __init__(self, path="/healthz", ready=1):
        self.live = {"metadata": {"generation": 2}, "spec": {"replicas": 1, "template": {"spec": {"containers": [
            {**CONTAINER, "readinessProbe": {"httpGet": {"path": path, "port": 8080}}}]}}},
            "status": {"observedGeneration": 2, "updatedReplicas": 1, "replicas": 1, "availableReplicas": ready}}

    def get(self, *a):
        return self.live


def fill(config, store, kube):
    monitor = Monitor(config, kube, store)
    incidents = store.list("incidents")
    monitor.fill_casebook(incidents, {i["spec"]["key"]: i for i in incidents})


def unresolved(store):
    return store.create("Incident", incident()["spec"], name="inc-1", status={"phase": crd.UNRESOLVED})


def test_error_text_tells_a_404_from_a_closed_port():
    refused = 'Readiness probe failed: Get "http://10.42.0.7:8080/": dial tcp 10.42.0.7:8080: connect: connection refused'
    assert casebook.error_text({"events": EVENTS_404}) == "HTTP probe failed with statuscode: 404"
    assert "10.42.0.7" not in casebook.error_text({"events": refused})
    logs = "2026-12-29T10:00:00Z ERROR db is down\n2026-12-29T10:00:01Z ERROR db is down"
    assert casebook.error_text({"logs": logs}) == "ERROR db is down"


def test_kubectl_errors_are_not_the_apps_log():
    gone = "unable to retrieve container logs for containerd://0a78"
    assert casebook.error_text({"previousLogs": gone, "logs": "FATAL cache init failed (E1207)"}) == "FATAL cache init failed (E1207)"
    assert casebook.error_text({"previousLogs": gone}) == ""  # "exit 1" alone would match every crash


def test_a_change_by_a_person_becomes_a_case(config, store, es):
    unresolved(store)
    fill(config, store, Kube(path="/-/ready"))
    assert es.docs["inc-1-fixed_by_hand"]["fix"] == "readinessProbe.httpGet.path: /healthz -> /-/ready"
    assert crd.phase(store.get("incidents", "inc-1")) == crd.RESOLVED


@pytest.mark.parametrize("kube", [Kube(), Kube(path="/-/ready", ready=0)])
def test_nothing_is_learned_before_it_was_changed_and_works(config, store, es, kube):
    unresolved(store)
    fill(config, store, kube)
    assert not es.docs and crd.phase(store.get("incidents", "inc-1")) == crd.UNRESOLVED


def test_repairs_are_saved_with_their_result_and_guesses_are_not(config, store, es):
    for name, phase in (("a", crd.VALIDATED), ("b", crd.ROLLED_BACK), ("c", crd.RECOMMENDED), ("d", crd.REJECTED)):
        store.create("Incident", incident(workload=name)["spec"], name=name, status={"phase": crd.RESOLVED})
        store.create("Remediation", {"action": "set_readiness_probe_path", "params": {"path": "/"}, "source": "llm"},
                     name=name, status={"phase": phase})
    fill(config, store, Kube())
    assert {n: d["result"] for n, d in es.docs.items()} == {"a-validated": "validated",
                                                             "b-rolled_back": "rolled_back"}
    assert es.docs["a-validated"]["fix"] == "set_readiness_probe_path path=/"


def test_an_outage_only_delays_a_case(config, store, es):
    unresolved(store)
    es.down = True
    fill(config, store, Kube(path="/-/ready"))
    assert crd.phase(store.get("incidents", "inc-1")) == crd.UNRESOLVED
    es.down = False
    fill(config, store, Kube(path="/-/ready"))
    assert "inc-1-fixed_by_hand" in es.docs
    assert casebook.save(config, es.docs["inc-1-fixed_by_hand"])  # saving again (a restart) is fine


def test_search_never_raises_and_says_what_worked(config, es):
    evidence = incident()["spec"]["evidence"]
    assert casebook.similar(config, "NotReady", evidence) == ("", "no similar case")
    for n, result in (("a", "validated"), ("b", "validated"), ("c", "rolled_back")):
        fix = "rollout_restart" if result == "rolled_back" else "set_readiness_probe_path path=/-/ready"
        casebook.save(config, casebook.case(incident(n, n), result=result, fix=fix))
    text, note = casebook.similar(config, "NotReady", evidence)
    assert "[a, b] image shop:1. WORKED: set_readiness_probe_path path=/-/ready" in text and note == ""
    assert "[c] image shop:1. DID NOT WORK: rollout_restart" in text
    es.down = True
    assert casebook.similar(config, "NotReady", evidence) == ("", "skipped: OSError")
    assert casebook.similar(Config(), "NotReady", evidence) == ("", "")


def test_past_cases_reach_the_llm_and_the_judge(monkeypatch):
    seen = {}

    class LLM:
        def analyze(self, issue, data):
            seen["llm"] = data.past_cases
            return ollama.Diagnosis(ollama.DiagnosisSource.LLM, issue.symptom, "path", "use /-/ready", confidence=0.9,
                                    proposed_action="set_readiness_probe_path", action_params={"path": "/-/ready"})
    cfg = Config(llm_enabled=True, llm_auto_fix=True)
    judge = Judge(cfg)
    monkeypatch.setattr(judge, "_ask", lambda prompt: seen.update(judge=prompt) or {"grounded": 1, "fits": 1, "safe": 1})
    spec = incident()["spec"]
    spec["evidence"]["pastCases"] = "[other] WORKED: x"
    fix, _ = Decider(cfg, LLM(), WebSearch(cfg), judge).decide(spec, [], [])
    assert seen["llm"] == "[other] WORKED: x" and "[other] WORKED: x" in seen["judge"]
    assert fix["autoApply"] and fix["params"] == {"path": "/-/ready"}


def test_prompt_only_changes_when_there_is_a_case(monkeypatch):
    prompts = []

    def fake(req, timeout):
        prompts.append(req.data.decode())
        raise OSError("stop here")
    monkeypatch.setattr(ollama.urllib.request, "urlopen", fake)
    issue = PodIssue("demo", "web", "app", Symptom.NOT_READY, "")
    for data in (LLMInput(), LLMInput(past_cases="[a] WORKED: x")):
        ollama.OllamaAnalyzer(Config()).analyze(issue, data)
    assert "our own records" not in prompts[0] and "[a] WORKED: x" in prompts[1]
