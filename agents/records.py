"""Read-only tools over what the pipeline already did - for people asking questions in kagent.

Most problems never reach a kagent conversation: a rule or a Lesson fixes them while
nobody is looking. These tools make that work visible there ("what broke last night,
and who fixed it?"). They read Incidents, Remediations and Lessons, and change nothing.

Text in these objects can come from the workload or from an LLM, so it is redacted
and cut short. Raw logs stay out; inspect_workload has them for a pod that is broken now.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

from aiops import crd
from aiops.config import Config
from aiops.evidence import redact
from aiops.kube import KubeClient, KubectlError

_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,120}[a-z0-9])?$")
_MAX_PROBLEMS = 20
_MAX_TIMES = 5
_MAX_NAMES = 5

_HOW = {
    "rule": "fixed automatically by a built-in rule, nobody was asked",
    "kb": "fixed automatically from a Lesson (this fix worked here before), nobody was asked",
    "llm": "the LLM proposed the fix and a person approved it",
}


def _text(value: Any, limit: int = 300) -> str:
    return redact(str(value or "")).strip()[:limit]


def _time(timestamp: Optional[str]) -> str:
    """In the server's time zone (TZ), so the model has nothing to convert."""
    if not timestamp:
        return ""
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _seconds_to_fix(incident: dict) -> Optional[int]:
    done = [h["time"] for h in (incident.get("status") or {}).get("history") or [] if h["phase"] == crd.RESOLVED]
    if not done:
        return None
    return round(crd.age_seconds(incident["metadata"]["creationTimestamp"]) - crd.age_seconds(done[-1]))


def _change(remediation: Optional[dict]) -> str:
    """What was changed (or would have been), in words."""
    if not remediation or not remediation["spec"].get("action"):
        return ""
    applied = [h["message"] for h in (remediation.get("status") or {}).get("history") or []
               if h["phase"] == crd.APPLIED]
    return _text(applied[-1] if applied else remediation["spec"].get("summary"))


def _asked(remediation: Optional[dict]) -> bool:
    """Did a person approve it? Going back to an older version is a rule's idea, and still waits for one."""
    rem = remediation or {}
    return (rem.get("spec") or {}).get("source") == "llm" or bool((rem.get("status") or {}).get("approvedBy"))


def _result(incident: dict, remediation: Optional[dict]) -> dict[str, Any]:
    phase, fix = crd.phase(incident), crd.phase(remediation or {})
    if phase == crd.RESOLVED:
        source = (remediation or {}).get("spec", {}).get("source")
        how = _HOW.get(source, "recovered without a fix from here")
        if source in ("rule", "kb") and _asked(remediation):
            how = "a built-in rule proposed the fix and a person approved it"
        out = {"result": "fixed", "how": how,
               "secondsToFix": _seconds_to_fix(incident)}
    elif phase in crd.ACTIVE_INCIDENT:
        waiting = phase == crd.DISCUSSING or fix == crd.AWAITING_APPROVAL
        return {"result": "in progress", "how": "with the LLM, or waiting for a person to approve" if waiting
                else "being handled automatically"}
    elif fix == crd.REJECTED and "already" in (incident.get("status") or {}).get("message", ""):
        # e.g. ErrImagePull and ImagePullBackOff are two incidents of one bad image
        return {"result": "duplicate", "how": "another incident had already fixed it"}
    elif fix == crd.ROLLED_BACK:
        out = {"result": "not fixed", "how": "a fix was tried, did not help and was rolled back"}
    else:
        out = {"result": "not fixed", "how": "nothing was changed; a person has to look at it"}
    change = _change(remediation)
    return {**out, "change": change} if change else out


def _names(apps: Optional[dict]) -> str:
    names = list(apps or {})
    more = f" and {len(names) - _MAX_NAMES} more" if len(names) > _MAX_NAMES else ""
    return f" ({', '.join(names[:_MAX_NAMES])}{more})" if names else ""


class RecordTools:
    def __init__(self, config: Config, store: crd.Store, kube: Optional[KubeClient] = None) -> None:
        self.config = config
        self.store = store
        self.kube = kube

    def _deleted(self, target: dict) -> bool:
        kind = "deployment" if target.get("deployment") else "pod"
        try:
            if self.kube:
                self.kube.get(kind, target.get(kind) or "", target.get("namespace") or "")
        except KubectlError as exc:
            return "NotFound" in str(exc)  # any other error: we don't know, so keep reporting it
        return False

    def list_incidents(self, hours: int = 24) -> dict[str, Any]:
        hours = max(1, min(int(hours), self.config.retention_days * 24))
        remediations = {r["metadata"]["name"]: r for r in self.store.list("remediations")}
        recent = sorted((i for i in self.store.list("incidents")
                         if crd.age_seconds(i["metadata"]["creationTimestamp"]) <= hours * 3600),
                        key=lambda i: i["metadata"]["creationTimestamp"], reverse=True)
        counts = {"fixedWithoutAsking": 0, "fixedAfterApproval": 0, "notFixed": 0, "inProgress": 0, "duplicates": 0}
        targets = {i["spec"]["key"]: i["spec"]["target"] for i in reversed(recent)}  # the newest wins
        fixed: dict[str, dict] = {}
        problems: dict[str, dict] = {}  # the same problem is re-checked now and then: one entry each
        for inc in recent:
            name, rem = inc["metadata"]["name"], remediations.get(inc["metadata"]["name"])
            result = _result(inc, rem)
            count = {"in progress": "inProgress", "not fixed": "notFixed", "duplicate": "duplicates"}.get(
                result["result"], "fixedAfterApproval" if _asked(rem) else "fixedWithoutAsking")
            counts[count] += 1
            target = inc["spec"]["target"]
            fixed.setdefault(count, {})[target.get("deployment") or target.get("pod")] = True  # keeps the order
            problem = problems.setdefault(inc["spec"]["key"], {
                "namespace": target.get("namespace"), "app": target.get("deployment") or target.get("pod"),
                "symptom": inc["spec"]["symptom"], "times": 0, "latestFirst": []})
            problem["times"] += 1
            if len(problem["latestFirst"]) < _MAX_TIMES:
                problem["latestFirst"].append(
                    {"incident": name, "openedAt": _time(inc["metadata"]["creationTimestamp"]), **result})
        # notFixed counts incidents, and an app nobody repairs gets a new one every few hours
        broken, deleted = set(), set()
        for key, p in problems.items():
            if p["latestFirst"][0]["result"] == "not fixed":
                (deleted if self._deleted(targets[key]) else broken).add(p["app"])
        # The 4b model put fixed apps in the list of broken ones when it had to pick them out of a
        # long answer itself. So the answer to the usual question comes first, in words.
        summary = (f"Last {hours} hours: {counts['fixedWithoutAsking']} times fixed without asking anybody"
                   f"{_names(fixed.get('fixedWithoutAsking'))}, {counts['fixedAfterApproval']} times fixed after "
                   f"a person approved{_names(fixed.get('fixedAfterApproval'))}. "
                   f"Apps still not fixed ({len(broken)}): {', '.join(sorted(broken)) or 'none'}.")
        return {"ok": True, "summary": summary, "hours": hours, "now": _time(crd.now()),
                "incidents": len(recent), **counts,
                "appsStillNotFixed": sorted(broken), "notFixedButDeletedSince": sorted(deleted - broken),
                "problems": list(problems.values())[:_MAX_PROBLEMS],
                "notShown": max(0, len(problems) - _MAX_PROBLEMS)}

    def get_incident(self, name: str) -> dict[str, Any]:
        if not isinstance(name, str) or not _NAME_RE.match(name):
            return {"ok": False, "reason": f"invalid incident name {str(name)[:60]!r}"}
        inc = self.store.get("incidents", name)
        if inc is None:
            return {"ok": False, "reason": f"no incident {name}; finished ones are deleted after "
                                           f"{self.config.retention_days} days. Call list_incidents for the names"}
        rem = self.store.get("remediations", name)
        steps = [(h["time"], who, h["phase"], _text(h.get("message"), 200))
                 for who, obj in (("incident", inc), ("fix", rem or {}))
                 for h in (obj.get("status") or {}).get("history") or []]
        spec = (rem or {}).get("spec") or {}
        return {"ok": True, "incident": name, "app": inc["spec"]["target"].get("deployment"),
                "namespace": inc["spec"]["target"].get("namespace"), "pod": inc["spec"]["target"].get("pod"),
                "symptom": inc["spec"]["symptom"], "message": _text(inc["spec"].get("message")),
                **_result(inc, rem),
                "causeAsProposed": _text(spec.get("rootCause")), "advice": _text(spec.get("summary"), 600),
                "timeline": [{"at": _time(t), "what": who, "phase": phase, "message": message}
                             for t, who, phase, message in sorted(steps, key=lambda s: s[0])]}

    def list_lessons(self) -> dict[str, Any]:
        lessons = []
        for lesson in self.store.list("lessons"):
            s = lesson["spec"]
            lessons.append({"namespace": s["target"].get("namespace"), "app": s["target"].get("deployment"),
                            "symptom": s.get("symptom"), "action": s.get("action"), "params": s.get("params") or {},
                            "cause": _text(s.get("rootCause"), 200), "verifiedAt": _time(s.get("verifiedAt"))})
        return {"ok": True, "meaning": "the next time one of these apps breaks the same way, this fix is applied "
                "without asking anybody", "lessons": lessons[:50]}
