"""Casebook: how were failures like this one fixed before?

A Lesson is one verified fix for one workload and symptom, applied without
asking. It says nothing about the next app that breaks the same way. So the
monitor also writes every finished repair to an Elasticsearch index, and when a
pod fails it searches that index by error text, across all workloads.

What comes back is a hint for the LLM, never an instruction to the cluster: a
similar error does not mean the same cause. The answer still goes through the
action list, the judge, a person's approval, the pre-check and the rollback.

Lessons stay in Kubernetes. They are applied automatically, so they must be
there when Elasticsearch is not.
"""
from __future__ import annotations

import logging
import re
import urllib.error
from typing import Any, Optional

from . import crd, logsearch
from .config import Config
from .websearch import generalize

log = logging.getLogger("aiops.casebook")

BY_HAND = "fixed_by_hand"
# Only results somebody or something checked. "recommended" is an unverified
# guess: feeding it back would let the model quote itself as proof.
KNOWN = {"validated": "WORKED", BY_HAND: "WORKED", "rolled_back": "DID NOT WORK"}
MAX_CASES = 3
_ERROR = re.compile(r"error|fatal|panic|critical|exception|fail|refused|denied", re.IGNORECASE)
# kubectl's own complaints end up where the log should be, e.g. when the old container is gone
_NOT_A_LOG = re.compile(r"^(unable to retrieve container logs|Error from server)")
_PROBE = re.compile(r"(?:Readiness|Liveness|Startup) probe failed:\s*([^\n]+)")


def enabled(config: Config) -> bool:
    return bool(config.es_url and config.es_cases_index)


def app_log(evidence: dict) -> str:
    """What the app itself printed: the crashed container's log, or else the current one's."""
    for key in ("previousLogs", "logs"):
        lines = [line for line in (evidence.get(key) or "").splitlines() if line.strip() and not _NOT_A_LOG.match(line)]
        if lines:
            return "\n".join(lines)
    return ""


def error_text(evidence: dict) -> str:
    """The lines that say what is wrong, without pod names and IPs. "" when nothing does:
    "Error: exit 1" from Kubernetes fits every crash, so searching with it finds any crash."""
    probes = _PROBE.findall(evidence.get("events") or "")
    if probes:  # the shared "probe failed:" prefix would make every probe problem look alike
        return generalize(probes[-1])[:400]
    hits = [line for line in app_log(evidence).splitlines() if _ERROR.search(line)]
    # generalize() leaves timestamps alone, and they differ in every line
    text = "\n".join(dict.fromkeys(re.sub(r"\S*\d\d:\d\d:\d\d\S*\s*", "", h) for h in hits[-5:]))
    return generalize(text)[:400]


def spec_changes(before: Any, after: Any, path: str = "") -> list[str]:
    """[{a: {b: 1}}, {a: {b: 2}}] -> ["a.b: 1 -> 2"]"""
    if isinstance(before, dict) and isinstance(after, dict):
        found = []
        for key in sorted(set(before) | set(after)):
            found += spec_changes(before.get(key), after.get(key), f"{path}.{key}" if path else key)
        return found
    return [] if before == after else [f"{path}: {before} -> {after}"]


def fix_text(action: Optional[str], params: Optional[dict]) -> str:
    """set_readiness_probe_path path=/ - the same words the LLM has to answer with."""
    return " ".join([action or "none", *(f"{k}={v}" for k, v in (params or {}).items())])[:300]


def case(incident: dict, *, result: str, fix: str, root_cause: str = "", source: str = "") -> dict:
    spec = incident["spec"]
    evidence = spec.get("evidence") or {}
    return {
        "@timestamp": (incident.get("status") or {}).get("updatedAt") or crd.now(),
        "incident": incident["metadata"]["name"],
        "namespace": spec["target"]["namespace"],
        "workload": spec["target"].get("deployment") or spec["target"]["pod"],
        "symptom": spec["symptom"],
        "image": (evidence.get("container") or {}).get("image", ""),
        "error": error_text(evidence),
        "logs": "\n".join(app_log(evidence).splitlines()[-20:]),
        "rootCause": root_cause, "fix": fix, "result": result, "source": source,
    }


def save(config: Config, doc: dict) -> bool:
    """True once the case is stored. The id is fixed, so saving twice is harmless.
    One Incident can give two cases: AIOps's fix rolled back, then a person's fix."""
    try:
        logsearch.call(config, f"{config.es_cases_index}/_create/{doc['incident']}-{doc['result']}", doc)
        log.info("case saved: %s %s %s", doc["incident"], doc["workload"], doc["result"])
        return True
    except urllib.error.HTTPError as exc:
        if exc.code == 409:  # already there, e.g. after a restart
            return True
        log.warning("case %s not saved: HTTP %s", doc["incident"], exc.code)
    except Exception as exc:
        log.warning("case %s not saved: %s", doc["incident"], exc)
    return False


def build_query(symptom: str, error: str, logs: str, image: str) -> dict[str, Any]:
    should = [{"match": {field: {"query": text[-1000:], "boost": boost}}}
              for field, text, boost in (("logs", logs, 1), ("image", image, 1)) if text]
    return {
        "size": 20, "timeout": "3s",
        "query": {"bool": {
            "filter": [{"term": {"symptom": symptom}}, {"terms": {"result": list(KNOWN)}}],
            # The error has to match; similar logs and image only decide the order.
            "must": [{"match": {"error": {"query": error, "minimum_should_match": "60%", "boost": 2}}}],
            "should": should,
        }},
    }


def format_cases(hits: list[dict]) -> str:
    """Best match first; the same fix on several apps becomes one entry."""
    groups: dict[tuple, dict] = {}
    for hit in hits:
        c = hit["_source"]
        group = groups.setdefault((c.get("fix"), c["result"]), {"case": c, "apps": []})
        if c["workload"] not in group["apps"]:
            group["apps"].append(c["workload"])
    blocks = []
    for group in list(groups.values())[:MAX_CASES]:
        c, apps = group["case"], group["apps"]
        who = "changed by a person" if c["result"] == BY_HAND else "changed by AIOps"
        first_log = (c.get("logs") or "(empty)").splitlines()[0]
        blocks.append(f"[{', '.join(apps[:4])}] image {c.get('image') or 'unknown'}. {KNOWN[c['result']]}: {c['fix']} ({who}, {c['@timestamp'][:10]})\n"
                      f"  error then: {c['error'][:240]}\n"
                      f"  its log: {first_log[:200]}")
    return "\n".join(blocks)


def similar(config: Config, symptom: str, evidence: dict) -> tuple[str, str]:
    """-> (past cases with a similar error, why there are none). Never raises."""
    if not enabled(config):
        return "", ""
    error = error_text(evidence)
    if not error:
        return "", "no error text to search with"
    try:
        result = logsearch.call(config, f"{config.es_cases_index}/_search", build_query(
            symptom, error, app_log(evidence), (evidence.get("container") or {}).get("image", "")))
        text = format_cases(result["hits"]["hits"])
        return text, "" if text else "no similar case"
    except Exception as exc:  # same rule as the related logs: never stop an Incident
        log.warning("past cases skipped: %s", exc)
        return "", f"skipped: {type(exc).__name__}"
