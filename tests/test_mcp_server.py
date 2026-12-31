"""The MCP wiring: the tools, arguments passed through, results returned as data.

Skipped unless the `mcp` package is installed (pip install -r requirements-mcp.txt).
"""
import pytest

pytest.importorskip("mcp")

import anyio  # noqa: E402  (comes with mcp)
from agents.mcp_server import build  # noqa: E402


class RecordingTools:
    def __init__(self):
        self.calls = []

    def inspect_workload(self, namespace, pod):
        self.calls.append(("inspect_workload", namespace, pod))
        return {"ok": True, "healthy": True, "pod": pod}

    def check_fix(self, namespace, pod, action, params=None):
        self.calls.append(("check_fix", namespace, pod, action, params))
        return {"ok": False, "result": "refused", "reason": "nope"}

    def apply_fix(self, namespace, pod, action, params=None, reason=None):
        self.calls.append(("apply_fix", namespace, pod, action, params, reason))
        return {"ok": True, "result": "validated", "change": "x"}


def run(coro_fn, *args):
    return anyio.run(coro_fn, *args)


def test_exposes_exactly_three_tools():
    server = build(RecordingTools())
    names = {t.name for t in run(server.list_tools)}
    assert names == {"inspect_workload", "check_fix", "apply_fix"}


def test_record_tools_only_with_a_store_and_calls_reach_them():
    class Records:
        def list_incidents(self, hours=24): return {"ok": True, "hours": hours}
        def get_incident(self, name): return {"ok": True, "incident": name}
        def list_lessons(self): return {"ok": True, "lessons": []}
    server = build(RecordingTools(), Records())
    assert {t.name for t in run(server.list_tools)} == {"inspect_workload", "check_fix", "apply_fix",
                                                        "list_incidents", "get_incident", "list_lessons"}
    assert run(server.call_tool, "list_incidents", {}).structured_content == {"ok": True, "hours": 24}
    assert run(server.call_tool, "get_incident", {"name": "inc-1"}).structured_content["incident"] == "inc-1"


def test_apply_fix_schema_has_no_symptom_or_patch_argument():
    server = build(RecordingTools())
    tool = next(t for t in run(server.list_tools) if t.name == "apply_fix")
    assert set(tool.input_schema["properties"]) == {"namespace", "pod", "action", "params", "reason"}
    assert set(tool.input_schema["required"]) == {"namespace", "pod", "action", "params"}


def test_a_call_without_params_still_gets_our_answer():
    # The schema says required; the answer to a model that forgets it should say what is missing.
    tools = RecordingTools()
    result = run(build(tools).call_tool, "apply_fix", {"namespace": "demo", "pod": "web-abc", "action": "x"})
    assert not result.is_error and tools.calls == [("apply_fix", "demo", "web-abc", "x", None, None)]


def test_calls_reach_fix_tools_and_return_structured_results():
    tools = RecordingTools()
    server = build(tools)
    result = run(server.call_tool, "apply_fix",
                 {"namespace": "demo", "pod": "web-abc", "action": "set_readiness_probe_path",
                  "params": {"path": "/"}, "reason": "404 on /healthz"})
    assert tools.calls == [("apply_fix", "demo", "web-abc", "set_readiness_probe_path", {"path": "/"}, "404 on /healthz")]
    assert not result.is_error
    assert result.structured_content == {"ok": True, "result": "validated", "change": "x"}

    refused = run(server.call_tool, "check_fix", {"namespace": "demo", "pod": "web-abc", "action": "set_image"})
    assert refused.structured_content["result"] == "refused"
    assert tools.calls[-1] == ("check_fix", "demo", "web-abc", "set_image", None)
