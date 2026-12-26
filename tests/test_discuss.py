"""AIOPS_HANDOFF=kagent: rules and Lessons first, a kagent conversation for the rest, one owner per problem."""
import json
import threading
import time

import pytest

from agents.diagnose import Decider, DiagnoseAgent
from agents.discuss import Discussions
from agents.fixer import FixTools
from agents.outcomes import outcome_spec
from agents.repair import Repairer
from agents.trigger import TriggerSettings
from agents.validate import ValidateAgent
from aiops import crd
from aiops.judge import Judge
from aiops.kube import KubectlError
from aiops.llm import LLMAnalyzer, NullAnalyzer
from aiops.models import Diagnosis, DiagnosisSource, Symptom, ValidationResult
from test_fixer import FakeKube
from test_fixer import deployment as probe_deployment
from test_agents import incident_spec, web_search_stub
from test_trigger import Clock, FakeClient

FIX = ("demo", "web-abc", "set_readiness_probe_path", {"path": "/"})


class PathLLM(LLMAnalyzer):
    """Our own LLM: proposes the path change, and counts how often it was asked."""

    def __init__(self):
        self.asked = 0

    def analyze(self, issue, inputs):
        self.asked += 1
        return Diagnosis(DiagnosisSource.LLM, Symptom.NOT_READY, "wrong path", "use /", confidence=0.9,
                         proposed_action="set_readiness_probe_path", action_params={"path": "/"})


class World:
    def __init__(self, config, store, llm=None):
        config.handoff, config.llm_auto_fix, config.llm_enabled = "kagent", True, llm is not None
        config.judge_enabled = False
        self.config, self.store, self.kube = config, store, FakeKube()
        self.client, self.clock, self.notes = FakeClient(), Clock(), []
        self.talk = Discussions(config, store, self.client, TriggerSettings(), clock=self.clock,
                                notify=lambda cfg, st, job, tools: self.notes.append(job.key) or True)
        self.agent = DiagnoseAgent(config, store, Decider(config, llm or NullAnalyzer(), web_search_stub(),
                                                          Judge(config)), self.talk)
        self.agent.pool = type("Now", (), {"submit": lambda s, fn, *a: fn(*a)})()
        self.tools = FixTools(config, self.kube, status_of=lambda url: 200, store=store,
                              wait_seconds=5, poll_seconds=0.01)

    def incident(self, name="web", symptom="NotReady", message="not ready", **kw):
        kw.setdefault("dep", probe_deployment())
        kw.setdefault("events", "Readiness probe failed: HTTP probe failed with statuscode: 404")
        return self.store.create("Incident", incident_spec(symptom, message, name=name, **kw),
                                 generate_name="inc-", status={"phase": crd.OPEN})["metadata"]["name"]

    def phase(self, name, plural="incidents"):
        return crd.phase(self.store.get(plural, name))

    def pipeline(self, works=True):
        """repair and validate, running until the test ends."""
        repair, validate = Repairer(self.config, self.kube, self.store), ValidateAgent(self.config, self.kube, self.store)
        repair.http_status = lambda url: 200
        validate.validator.validate = lambda target: ValidationResult(works, "stable" if works else "pods not Ready")
        stop = threading.Event()

        def run():
            while not stop.is_set():
                repair.step()
                for rem in self.store.list("remediations"):
                    if crd.phase(rem) == crd.APPLIED:
                        validate.check(rem)
                time.sleep(0.005)
        threading.Thread(target=run, daemon=True).start()
        return stop


@pytest.fixture
def world(config, store):
    return World(config, store)


# --- who gets the problem ----------------------------------------------------
def test_unknown_problem_goes_to_kagent_not_to_our_llm(config, store):
    llm = PathLLM()
    w = World(config, store, llm)
    name = w.incident()
    w.agent.step()   # Open -> Discussing
    w.agent.step()   # conversation opened
    inc = store.get("incidents", name)
    assert crd.phase(inc) == crd.DISCUSSING and inc["status"]["discussion"]["taskId"] == "task-1"
    assert llm.asked == 0 and store.list("remediations") == []
    assert "web-x" in w.client.sent[0][0]


def test_rule_fix_never_reaches_kagent(world):
    name = world.incident(symptom="ErrImagePull", message="nginx:nope: not found", dep=None, events="")
    world.agent.step()
    world.agent.step()
    assert world.client.sent == [] and world.phase(name, "remediations") == crd.PROPOSED


def test_symptom_without_an_allowed_fix_is_not_discussed(world):
    name = world.incident(symptom="CrashLoopBackOff", events="", logs="panic")
    world.agent.step()
    world.agent.step()
    assert world.client.sent == [] and world.phase(name) == crd.UNRESOLVED


def test_conversations_are_limited_and_the_rest_wait(world):
    for i in range(3):
        world.incident(name=f"web{i}")
    for _ in range(3):
        world.agent.step()
    assert len(world.client.sent) == 2
    assert [world.phase(n) for n in world.store.objs["incidents"]] == [crd.DISCUSSING] * 3


# --- approved in kagent ----------------------------------------------------------
def discussed(world):
    name = world.incident()
    world.agent.step()
    world.agent.step()
    return name


def test_approved_fix_runs_through_repair_and_becomes_a_lesson(world):
    name = discussed(world)
    stop = world.pipeline()
    out = world.tools.apply_fix(*FIX, reason="nginx answers 404 on /healthz; token=abc123")
    stop.set()
    assert out["ok"] and out["result"] == "validated" and "Reply to the user" in out["next"]
    assert len(world.kube.patches) == 1
    rem = world.store.get("remediations", name)
    assert rem["spec"]["source"] == "llm" and "abc123" not in rem["spec"]["rootCause"]
    assert world.phase(name) == crd.RESOLVED
    assert outcome_spec(rem)["approval"] == "approved" and outcome_spec(rem)["worked"]

    # the same problem again: the Lesson fixes it, nobody is asked
    again = world.incident()
    world.agent.step()
    world.agent.step()
    fix = world.store.get("remediations", again)
    assert fix["spec"]["source"] == "kb" and crd.phase(fix) == crd.PROPOSED
    assert len(world.client.sent) == 1


def test_the_server_itself_never_patches(world):
    discussed(world)
    world.tools.wait_seconds = 0.05
    out = world.tools.apply_fix(*FIX)   # no repair agent running
    assert out["result"] == "pending" and world.kube.patches == []


def test_failed_fix_is_rolled_back_and_not_offered_again(world):
    discussed(world)
    stop = world.pipeline(works=False)
    out = world.tools.apply_fix(*FIX)
    stop.set()
    assert out["result"] == "rolled_back" and out["detail"] == "pods not Ready" and world.kube.undone == ["web"]
    discussed(world)
    again = world.tools.check_fix(*FIX)
    assert not again["ok"] and "rolled back before" in again["reason"]


# --- one owner per problem ----------------------------------------------------------
def test_apply_refused_without_a_waiting_incident(world):
    for out in (world.tools.check_fix(*FIX), world.tools.apply_fix(*FIX)):
        assert out["result"] == "refused" and "no incident" in out["reason"]
    assert world.store.list("remediations") == []


def test_only_the_first_of_two_approvals_applies(world):
    name = discussed(world)
    world.tools.wait_seconds = 0.05
    assert world.tools.apply_fix(*FIX)["result"] == "pending"
    assert world.tools.apply_fix(*FIX)["result"] == "refused"
    assert list(world.store.objs["remediations"]) == [name]


def test_claim_survives_a_status_note_but_not_a_takeover(world):
    name = discussed(world)
    target, plan, _ = world.tools._evaluate(*FIX)
    world.store.set_status(world.store.get("incidents", name), crd.DISCUSSING, "waiting for approval")
    assert crd.phase(world.tools._claim(target, plan)) == crd.PROPOSED
    with pytest.raises(Exception, match="no incident"):
        world.tools._claim(target, plan)


def test_stale_follow_up_never_undoes_a_claim(world):
    name = discussed(world)
    stale = world.store.list("incidents")
    world.tools.wait_seconds = 0.05
    world.tools.apply_fix(*FIX)
    world.client.finish("task-1")
    assert world.talk.step(stale) == []
    assert world.phase(name) == crd.PROPOSED


# --- conversations that go nowhere ------------------------------------------------
def test_waiting_is_recorded_and_pushed_once(world):
    name = discussed(world)
    world.client.wait_for("task-1", "a1")
    world.agent.step()
    world.agent.step()
    inc = world.store.get("incidents", name)
    assert world.notes == ["demo/web/NotReady"] and inc["status"]["discussion"]["state"] == "waiting"
    assert "set_readiness_probe_path" in inc["status"]["message"]


def test_ended_without_a_fix_keeps_the_answer_as_a_recommendation(world):
    name = discussed(world)
    world.client.finish("task-1", "The probe uses port 8080, nginx listens on 80. A person must fix it.")
    world.agent.step()
    rem = world.store.get("remediations", name)
    assert world.phase(name) == crd.UNRESOLVED and crd.phase(rem) == crd.RECOMMENDED
    assert "port 8080" in rem["spec"]["summary"] and rem["spec"]["action"] is None


def test_unanswered_approval_is_closed_and_cancelled(world):
    name = discussed(world)
    world.client.wait_for("task-1", "a1")
    world.agent.step()
    world.config.approval_ttl_seconds = -1
    world.agent.step()
    assert world.phase(name) == crd.UNRESOLVED and world.client.cancelled == ["task-1"]
    assert world.tools.apply_fix(*FIX)["result"] == "refused"   # approving too late does nothing


# --- fallback -------------------------------------------------------------------
def test_kagent_down_falls_back_to_our_llm_and_phone_approval(config, store):
    llm = PathLLM()
    w = World(config, store, llm)
    w.client.fail_send = True
    name = w.incident()
    w.agent.step()
    w.agent.step()
    assert w.phase(name) == crd.DISCUSSING and llm.asked == 0   # a short outage is waited out
    w.clock.now += 45
    w.agent.step()
    w.clock.now += 45
    w.agent.step()
    assert llm.asked == 1 and w.phase(name, "remediations") == crd.AWAITING_APPROVAL


def test_an_old_failure_does_not_count_as_an_outage(world):
    world.client.fail_send = True
    name = world.incident()
    world.agent.step()
    world.agent.step()
    world.clock.now += 3600
    world.agent.step()
    assert world.phase(name) == crd.DISCUSSING


def test_failed_turn_falls_back(config, store):
    llm = PathLLM()
    w = World(config, store, llm)
    name = discussed(w)
    w.client.tasks["task-1"]["status"] = {"state": "TASK_STATE_FAILED"}
    w.agent.step()
    assert llm.asked == 1 and w.phase(name, "remediations") == crd.AWAITING_APPROVAL


def test_conversation_nobody_would_follow_is_cancelled(world):
    name = world.incident()
    world.agent.step()
    stale = world.store.list("incidents")
    world.store.set_status(world.store.get("incidents", name), crd.DISCUSSING, "touched")
    world.talk.step(stale)
    assert world.client.cancelled == ["task-1"]


# --- the store ---------------------------------------------------------------------
def test_conditional_status_write_sends_the_version_and_reports_a_conflict():
    class Kube:
        err = ""

        def run(self, args, input=None):
            self.body = json.loads(args[args.index("-p") + 1])
            return (1, "", self.err) if self.err else (0, json.dumps(self.body), "")
    kube = Kube()
    store = crd.Store(kube, "aiops-system")
    inc = {"kind": "Incident", "metadata": {"name": "i", "resourceVersion": "7"}}
    store.set_status(inc, crd.PROPOSED, if_unchanged=True)
    assert kube.body["metadata"] == {"resourceVersion": "7"}
    store.set_status(inc, crd.PROPOSED)
    assert "metadata" not in kube.body
    kube.err = "Error from server (Conflict): Operation cannot be fulfilled"
    with pytest.raises(crd.Conflict):
        store.set_status(inc, crd.PROPOSED, if_unchanged=True)
    kube.err = "Error from server (Forbidden)"
    with pytest.raises(KubectlError) as exc:
        store.set_status(inc, crd.PROPOSED, if_unchanged=True)
    assert not isinstance(exc.value, crd.Conflict)
