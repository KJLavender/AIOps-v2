import time

import pytest

from aiops import evidence, logsearch
from aiops.config import Config
from aiops.llm import ollama
from aiops.llm.base import LLMInput
from aiops.models import PodIssue, Symptom


def answer(pods, age=5):
    return {"aggregations": {
        "all": {"newest": {"value": (time.time() - age) * 1000 if age is not None else None}},
        "pods": {"buckets": [{"key": pod, "doc_count": count, "last": {"hits": {"hits": [
            {"_source": {"log": line}} for line in lines]}}} for pod, count, lines in pods]}}}


@pytest.fixture
def config():
    return Config(es_url="http://es:9200")


def related(config, monkeypatch, result, own_logs="ERROR db returned HTTP 500"):
    def fake(cfg, body):
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(logsearch, "_request", fake)
    return logsearch.related_errors(config, "demo", "web-7d9c5b8f4-x2x9k", "web", own_logs)


def test_off_without_a_url(monkeypatch):
    monkeypatch.setattr(logsearch, "_request", lambda *a: pytest.fail("must not be called"))
    assert logsearch.related_errors(Config(), "demo", "web-1", "web", "") == ("", "")


def test_the_pod_the_log_talks_about_comes_first(config, monkeypatch):
    text, note = related(config, monkeypatch, answer([
        ("payments-7d9c5b8f4-aaaaa", 90, ["ERROR card declined"]),
        ("db-6c8d7f9b5-bbbbb", 3, ["ERROR No space left on device", "ERROR No space left on device"])]))
    assert text.index("[db]") < text.index("[payments]")
    assert text.count("No space left on device") == 1 and note == ""


def test_only_error_lines_count_as_talking_about_a_pod(config, monkeypatch):
    """nginx prints "start worker process" on every start; there is also a pod called worker."""
    pods = answer([("payments-7d9c5b8f4-aaaaa", 9, ["ERROR a"]), ("worker-6c8d7f9b5-bbbbb", 3, ["ERROR b"])])
    text, _ = related(config, monkeypatch, pods, own_logs="[notice] 1#1: start worker process 30")
    assert "mentioned" not in text and text.index("[payments]") < text.index("[worker]")


def test_old_logs_are_not_used(config, monkeypatch):
    """Disk full: Elasticsearch still answers, but only with the past."""
    text, note = related(config, monkeypatch, answer([("db-6c8d7f9b5-bbbbb", 3, ["ERROR x"])], age=600))
    assert text == "" and "600s old" in note


@pytest.mark.parametrize("result", [TimeoutError("slow"), OSError("refused"), {"unexpected": 1}, answer([], age=None)])
def test_a_broken_elasticsearch_never_raises(config, monkeypatch, result):
    text, note = related(config, monkeypatch, result)
    assert text == "" and note


def test_query_leaves_out_the_failing_workload_only():
    query = logsearch.build_query("demo", "web", 5)["query"]["bool"]
    assert query["must_not"][0]["regexp"]["kubernetes.pod_name"] == "web-[a-z0-9]+-[a-z0-9]{5}"
    assert {"term": {"kubernetes.namespace_name": "demo"}} in query["filter"]


class Kube:
    def pod_logs(self, *a, **k):
        return "ERROR db returned HTTP 500"

    def pod_events(self, *a):
        return ""


def test_evidence_is_redacted(config, monkeypatch):
    monkeypatch.setattr(logsearch, "_request", lambda *a: answer([("db-6c8d7f9b5-bbbbb", 1, ["ERROR password=hunter2"])]))
    issue = PodIssue("demo", "web-7d9c5b8f4-x2x9k", "app", Symptom.CRASH_LOOP_BACKOFF, "")
    found = evidence.collect(Kube(), issue, "web", None, config)
    assert "[db]" in found["relatedLogs"] and "hunter2" not in found["relatedLogs"]
    assert "relatedLogs" not in evidence.collect(Kube(), issue, "web", None, Config())


def test_prompt_only_changes_when_there_is_something(monkeypatch):
    prompts = []

    def fake(req, timeout):
        prompts.append(req.data.decode())
        raise OSError("stop here")
    monkeypatch.setattr(ollama.urllib.request, "urlopen", fake)
    issue = PodIssue("demo", "web", "app", Symptom.CRASH_LOOP_BACKOFF, "")
    for data in (LLMInput(logs="x"), LLMInput(logs="x", related_logs="[db] 3 error lines")):
        ollama.OllamaAnalyzer(Config()).analyze(issue, data)
    assert "OTHER pods" not in prompts[0] and "[db] 3 error lines" in prompts[1]
