"""What people can ask about in kagent: past incidents, how they ended, and the Lessons."""
import pytest

from agents.records import RecordTools
from aiops import crd
from aiops.kube import KubectlError


@pytest.fixture
def records(config, store):
    return RecordTools(config, store)


def problem(store, app, *, source=None, phase=crd.RESOLVED, fix=crd.VALIDATED, opened=None, message="not ready",
            action="set_readiness_probe_path", cause="wrong path"):
    inc = store.create("Incident", {"key": f"demo/{app}/NotReady", "symptom": "NotReady", "message": message,
                                    "target": {"namespace": "demo", "deployment": app, "pod": f"{app}-1"}},
                       generate_name="inc-", status={"phase": crd.OPEN})
    name = inc["metadata"]["name"]
    if source:
        rem = store.create("Remediation", {"source": source, "action": action, "params": {"path": "/"},
                                           "rootCause": cause, "summary": "use /"}, name=name,
                           status={"phase": crd.PROPOSED})
        if fix in (crd.VALIDATED, crd.ROLLED_BACK):
            rem = store.set_status(rem, crd.APPLIED, "Change path /healthz -> /")
        store.set_status(rem, fix, "done")
    store.set_status(inc, phase, "closed")
    if opened:
        store.objs["incidents"][name]["metadata"]["creationTimestamp"] = opened
    return name


def test_says_who_was_asked(records, store):
    problem(store, "a", source="rule")
    problem(store, "b", source="kb")
    problem(store, "c", source="llm")
    problem(store, "d", source="llm", phase=crd.UNRESOLVED, fix=crd.ROLLED_BACK)
    problem(store, "e", source="llm", phase=crd.UNRESOLVED, fix=crd.RECOMMENDED, action=None)
    problem(store, "f", phase=crd.DISCUSSING)
    out = records.list_incidents()
    assert (out["incidents"], out["fixedWithoutAsking"], out["fixedAfterApproval"], out["notFixed"],
            out["inProgress"]) == (6, 2, 1, 2, 1)
    by_app = {p["app"]: p["latestFirst"][0] for p in out["problems"]}
    assert "nobody was asked" in by_app["b"]["how"] and by_app["b"]["change"] == "Change path /healthz -> /"
    assert "person approved" in by_app["c"]["how"]
    assert "rolled back" in by_app["d"]["how"]
    assert "change" not in by_app["e"] and "person has to look" in by_app["e"]["how"]


def test_an_app_nobody_repairs_counts_once_and_a_double_report_is_no_failure(records, store):
    for _ in range(3):
        problem(store, "a", source="llm", phase=crd.UNRESOLVED, fix=crd.RECOMMENDED, action=None)
    name = problem(store, "b", source="rule", phase=crd.UNRESOLVED, fix=crd.REJECTED)
    store.set_status(store.get("incidents", name), crd.UNRESOLVED, "fix refused: container already runs that image")
    out = records.list_incidents()
    assert (out["notFixed"], out["duplicates"], out["appsStillNotFixed"]) == (3, 1, ["a"])


def test_the_summary_names_only_apps_that_are_broken_and_still_there(config, store):
    problem(store, "fixed", source="llm")
    for app in ("broken", "deleted", "unknown"):
        problem(store, app, source="llm", phase=crd.UNRESOLVED, fix=crd.RECOMMENDED, action=None)

    class Kube:
        def get(self, kind, name, namespace):
            if name != "broken":
                raise KubectlError("Error from server (NotFound)" if name == "deleted" else "timeout")
    out = RecordTools(config, store, Kube()).list_incidents()
    assert out["appsStillNotFixed"] == ["broken", "unknown"] and out["notFixedButDeletedSince"] == ["deleted"]
    assert out["summary"] == ("Last 24 hours: 0 times fixed without asking anybody, 1 times fixed after "
                              "a person approved (fixed). "
                              "Apps still not fixed (2): broken, unknown.")


def test_the_summary_names_each_fixed_app_once_and_only_a_few(records, store):
    for app in ("a", "a", "b", "c", "d", "e", "f", "g"):
        problem(store, app, source="kb")
    assert "8 times fixed without asking anybody (" in records.list_incidents()["summary"]
    assert " and 2 more)" in records.list_incidents()["summary"]


def test_repeats_are_one_problem_newest_first_and_old_ones_are_left_out(records, store):
    first = problem(store, "a", source="llm", opened="2020-01-01T00:00:00Z")
    problem(store, "a", source="llm")
    last = problem(store, "a", source="kb")
    store.objs["incidents"][last]["metadata"]["creationTimestamp"] = "2999-01-01T00:00:00Z"
    out = records.list_incidents(24)
    assert len(out["problems"]) == 1 and out["problems"][0]["times"] == 2
    assert out["problems"][0]["latestFirst"][0]["incident"] == last
    assert first not in [i["incident"] for i in out["problems"][0]["latestFirst"]]


@pytest.mark.parametrize("asked,used", [(0, 1), (-5, 1), (48, 48), (10**6, 7 * 24)])
def test_hours_are_kept_in_range(records, asked, used):
    assert records.list_incidents(asked)["hours"] == used


def test_timeline_mixes_incident_and_fix_and_hides_secrets(records, store):
    name = problem(store, "a", source="llm", message="db password=hunter2", cause="token: abcdef123456")
    out = records.get_incident(name)
    assert [s["what"] for s in out["timeline"]].count("fix") == 3
    assert out["result"] == "fixed" and out["secondsToFix"] == 0
    assert "hunter2" not in str(out) and "abcdef123456" not in str(out)


@pytest.mark.parametrize("name", ["--all-namespaces", "inc 1", "", None, "a" * 200])
def test_bad_names_never_reach_kubectl(config, name):
    class NoStore:
        def get(self, *a): raise AssertionError("reached the cluster")
    assert not RecordTools(config, NoStore()).get_incident(name)["ok"]


def test_unknown_incident_points_to_the_list(records):
    out = records.get_incident("inc-gone")
    assert not out["ok"] and "list_incidents" in out["reason"]


def test_lessons(records, store):
    store.apply("Lesson", "lesson-1", {"target": {"namespace": "demo", "deployment": "a"}, "symptom": "NotReady",
                                       "action": "set_readiness_probe_path", "params": {"path": "/"},
                                       "rootCause": "wrong path", "verifiedAt": "2026-12-27T10:52:09Z"})
    lesson = records.list_lessons()["lessons"][0]
    assert (lesson["app"], lesson["params"]) == ("a", {"path": "/"}) and lesson["verifiedAt"].startswith("2026-12-")


def test_a_rule_that_had_to_ask_did_not_act_alone(records, store):
    name = problem(store, "a", source="rule", action="roll_back")
    store.set_status(store.get("remediations", name), crd.VALIDATED, "done", approvedBy="ntfy")
    out = records.list_incidents()
    assert (out["fixedWithoutAsking"], out["fixedAfterApproval"]) == (0, 1)
    assert "person approved" in out["problems"][0]["latestFirst"][0]["how"]
