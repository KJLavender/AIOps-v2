"""Evidence: what the monitor captures so nobody else needs cluster access.

The diagnose agent reads untrusted web pages and talks to an LLM, so it gets
no Kubernetes permissions at all. Everything it may look at - log tails,
events, the container spec - is copied into the Incident by the monitor,
with secrets redacted (log lines can carry tokens, and anything handed to the
diagnose agent may end up in a web-search query).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from . import logsearch
from .config import Config
from .kube import KubeClient, container_from_deployment
from .models import PodIssue

_REDACTIONS = [
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|"
                r"client[_-]?secret|auth)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"), r"\1\2<redacted>"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 <redacted>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted-aws-key>"),
    (re.compile(r"\b(ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}\b"), "<redacted-github-token>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "<redacted-jwt>"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s:/@]+:[^\s@/]+@"), r"\1<redacted>@"),  # user:pass@host
]

_SPEC_FIELDS = ("name", "image", "resources", "readinessProbe", "livenessProbe", "startupProbe", "ports")

_TOOL_DOMAIN = re.compile(r"(^|\.)(kubernetes\.io|k8s\.io|helm\.sh|argoproj\.io|fluxcd\.io|istio\.io)$")
_WRITTEN_BY_PEOPLE = ("description", "change-cause")  # kubernetes.io/...
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_NOTES, _NOTE_CHARS = 2, 300  # an ntfy message holds 4096 bytes


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text or "")
    return text


def _tail(text: str, lines: int, chars: int = 6000) -> str:
    text = "\n".join((text or "").splitlines()[-lines:])
    return text[-chars:]


def notes(deployment: Optional[dict]) -> list[str]:
    """What people wrote on the Deployment in annotations, e.g. "on hold until Monday". Shown to
    whoever approves a fix: a program can't tell a fault from something done on purpose."""
    found = []
    template = ((deployment or {}).get("spec") or {}).get("template") or {}
    for meta in ((deployment or {}).get("metadata") or {}, template.get("metadata") or {}):
        for key, value in sorted((meta.get("annotations") or {}).items()):
            text = " ".join(str(value).split())
            domain, _, name = key.rpartition("/")
            if _TOOL_DOMAIN.search(domain) and name not in _WRITTEN_BY_PEOPLE:
                continue
            # Words, not a checksum, a number or JSON. Chinese and Japanese have no spaces to count.
            if text[:1] in ("{", "[") or (text.count(" ") < 2 and len(_CJK.findall(text)) < 4):
                continue
            line = redact(f"{key}: {text}")[:_NOTE_CHARS]
            if line not in found:
                found.append(line)
    return found[:_NOTES]


def container_summary(container: Optional[dict]) -> dict:
    """The container spec minus env values (names only, plus whether one is set)."""
    if not container:
        return {}
    summary = {k: container[k] for k in _SPEC_FIELDS if k in container}
    summary["env"] = [{"name": e.get("name"), "set": bool(e.get("value") or e.get("valueFrom"))}
                      for e in container.get("env", [])]
    return summary


def collect(kube: KubeClient, issue: PodIssue, deployment_name: Optional[str],
            deployment: Optional[dict], config: Config, related: bool = True) -> dict[str, Any]:
    needs_logs = issue.symptom.value in {"CrashLoopBackOff", "Failed", "NotReady"}
    logs = previous = events = ""
    if needs_logs:
        logs = kube.pod_logs(issue.namespace, issue.pod, issue.container)
        previous = kube.pod_logs(issue.namespace, issue.pod, issue.container, previous=True)
    events = kube.pod_events(issue.namespace, issue.pod)
    container = container_from_deployment(deployment, issue.container) if deployment else None
    found = {
        "logs": redact(_tail(logs, config.evidence_log_lines)),
        "previousLogs": redact(_tail(previous, config.evidence_log_lines)),
        "events": redact(_tail(events, 30)),
        "container": container_summary(container),
        "podIP": (issue.raw or {}).get("status", {}).get("podIP", ""),
    }
    written = notes(deployment)
    if written:
        found["notes"] = written
    if related and needs_logs and config.es_url:
        text, note = logsearch.related_errors(config, issue.namespace, issue.pod, deployment_name, logs or previous)
        found["relatedLogs"] = redact(text)
        found["relatedLogsNote"] = note
    return found


class EvidenceKube:
    """Read-only stand-in for KubeClient, answering from an Incident's evidence."""

    def __init__(self, spec: dict) -> None:
        self.spec = spec
        self.evidence = spec.get("evidence") or {}

    def get_owner_deployment(self, namespace, pod):
        name = (self.spec.get("target") or {}).get("deployment")
        container = dict(self.evidence.get("container") or {})
        if not name or not container:
            return None, None
        # Rules check "is this env var already set?" - give them names, never values.
        container["env"] = [{"name": e["name"], "value": "<set>"} if e.get("set") else {"name": e["name"]}
                            for e in container.get("env", [])]
        return name, {"spec": {"template": {"spec": {"containers": [container]}}}}

    def pod_logs(self, namespace, pod, container=None, previous=False):
        return self.evidence.get("previousLogs" if previous else "logs", "")

    def pod_events(self, namespace, pod):
        return self.evidence.get("events", "")

    def describe_pod(self, namespace, pod):
        return ""
