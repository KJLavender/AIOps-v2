"""Related logs: what did the *other* pods say while this one was failing?

`kubectl logs` needs a pod name, so it only helps once you know where to look.
With every pod's log in Elasticsearch the monitor can ask the opposite: who in
this namespace logged errors in the last few minutes?

This is a bonus, never a dependency. If Elasticsearch is down, slow, or its
newest log is old, the Incident simply goes out without it. The age check
matters: with a full disk Elasticsearch still answers searches but takes no new
logs, so a search that succeeds can return a picture of the past.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import ssl
import time
import urllib.request
from typing import Any, Optional

from .config import Config

log = logging.getLogger("aiops.logsearch")

MAX_PODS = 4
LINES_PER_POD = 3
LINE_CHARS = 240
ERROR_WORDS = "error fatal panic critical exception"


def workload_of(pod: str) -> str:
    """web-7d9c5b8f4-x2x9k -> web"""
    return re.sub(r"-[a-z0-9]{6,10}-[a-z0-9]{5}$", "", pod)


def build_query(namespace: str, workload: str, minutes: int) -> dict[str, Any]:
    return {
        "size": 0,
        "timeout": "3s",
        "query": {"bool": {
            "filter": [{"range": {"@timestamp": {"gte": f"now-{minutes}m"}}},
                       {"term": {"kubernetes.namespace_name": namespace}}],
            "must": [{"match": {"log": ERROR_WORDS}}],
            # "source" marks Kubernetes events and k3s's own log; pods' logs don't have it.
            "must_not": [{"regexp": {"kubernetes.pod_name": re.escape(workload) + "-[a-z0-9]+-[a-z0-9]{5}"}},
                         {"exists": {"field": "source"}}],
        }},
        "aggs": {
            "pods": {"terms": {"field": "kubernetes.pod_name", "size": 10},
                     "aggs": {"last": {"top_hits": {"size": LINES_PER_POD, "_source": ["log"],
                                                    "sort": [{"@timestamp": "desc"}]}}}},
            "all": {"global": {}, "aggs": {"newest": {"max": {"field": "@timestamp"}}}},
        },
    }


def call(config: Config, path: str, body: dict) -> dict:
    headers = {"Content-Type": "application/json"}
    if config.es_user:
        credentials = f"{config.es_user}:{config.es_password}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(credentials).decode()
    context = ssl.create_default_context(cafile=config.es_ca or None) if config.es_url.startswith("https") else None
    req = urllib.request.Request(
        f"{config.es_url}/{path}", data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=config.es_timeout_seconds, context=context) as resp:
        return json.load(resp)


def _request(config: Config, body: dict) -> dict:
    return call(config, f"{config.es_index}/_search?allow_partial_search_results=false", body)


def format_hits(buckets: list[dict], own_logs: str, minutes: int) -> str:
    """Pods this one complains about come first, then the noisiest."""
    # Error lines only: nginx says "start worker process" on every start, and that
    # is not about a pod called worker.
    is_error = re.compile("|".join(ERROR_WORDS.split()), re.IGNORECASE)
    complaints = "\n".join(line for line in (own_logs or "").splitlines() if is_error.search(line))

    def mentioned(pod: str) -> bool:
        return bool(re.search(rf"(?<![\w-]){re.escape(workload_of(pod))}(?![\w-])", complaints))

    ranked = sorted(buckets, key=lambda b: (not mentioned(b["key"]), -b["doc_count"]))
    blocks = []
    for bucket in ranked[:MAX_PODS]:
        pod = bucket["key"]
        note = ", mentioned in the failing pod's log" if mentioned(pod) else ""
        lines = [h["_source"].get("log", "").strip()[:LINE_CHARS] for h in bucket["last"]["hits"]["hits"]]
        unique = list(dict.fromkeys(reversed(lines)))  # oldest first, repeats dropped
        blocks.append(f"[{workload_of(pod)}] {bucket['doc_count']} error lines in {minutes} min{note}\n"
                      + "\n".join(f"  {line}" for line in unique))
    return "\n".join(blocks)


def related_errors(config: Config, namespace: str, pod: str, deployment: Optional[str],
                   own_logs: str) -> tuple[str, str]:
    """-> (errors from other pods, why there are none). Never raises."""
    if not config.es_url:
        return "", ""
    try:
        result = _request(config, build_query(namespace, deployment or workload_of(pod), config.es_window_minutes))
        aggs = result["aggregations"]
        newest = aggs["all"]["newest"]["value"]
        age = time.time() - newest / 1000 if newest else None
        if age is None or age > config.es_max_age_seconds:
            note = "no logs in Elasticsearch" if age is None else f"newest log in Elasticsearch is {age:.0f}s old"
            log.warning("related logs skipped: %s", note)
            return "", f"skipped: {note}"
        text = format_hits(aggs["pods"]["buckets"], own_logs, config.es_window_minutes)
        return text, "" if text else "no errors from other pods"
    except Exception as exc:  # a bonus must never stop an Incident from opening
        log.warning("related logs skipped: %s", exc)
        return "", f"skipped: {type(exc).__name__}"
