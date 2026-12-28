"""Same evidence, with and without the errors Elasticsearch has from other pods.

    python experiments/related-logs/scenarios.py | kubectl apply -f -     # needs the aiops-demo namespace
    python experiments/related-logs/compare.py out.json

Takes one snapshot of each failing pod with the monitor's own code, then asks
the diagnose code twice about that same snapshot. Nothing is changed in the
cluster. "ok" is a keyword match on the real cause, so read the answers too.
"""
import copy
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agents.diagnose import Decider  # noqa: E402
from aiops import evidence  # noqa: E402
from aiops.collector import Collector  # noqa: E402
from aiops.config import Config  # noqa: E402
from aiops.judge import Judge  # noqa: E402
from aiops.kube import KubeClient  # noqa: E402
from aiops.llm.ollama import OllamaAnalyzer  # noqa: E402
from aiops.websearch import WebSearch  # noqa: E402

CAUSE = {
    # the cause is in another pod
    "web": r"space left|disk (is )?full|errno 28|disk space",
    "api": r"expired",
    "worker": r"connection limit|20/20",
    # the cause is in the pod itself: extra logs must not mislead
    "report": r"json",
    "shop": r"healthz|readiness|404",
}


def capture(config: Config) -> dict:
    kube, found, deadline = KubeClient(config), {}, time.time() + 120
    while len(found) < len(CAUSE) and time.time() < deadline:
        for issue in Collector(kube, config).scan():
            name, deployment = kube.get_owner_deployment(issue.namespace, issue.pod)
            if name not in CAUSE or name in found:
                continue
            data = evidence.collect(kube, issue, name, deployment, config)
            if not data.get("relatedLogs"):  # without them there is nothing to compare
                print(f"{name}: {data.get('relatedLogsNote')}", file=sys.stderr)
                continue
            found[name] = {
                "key": f"{issue.namespace}/{name}/{issue.symptom.value}", "symptom": issue.symptom.value,
                "message": issue.message, "restartCount": issue.restart_count, "evidence": data,
                "target": {"namespace": issue.namespace, "pod": issue.pod,
                           "container": issue.container or "", "deployment": name}}
        time.sleep(3)
    return found


def main(path: str) -> None:
    config = Config.from_env()
    decider = Decider(config, OllamaAnalyzer(config), WebSearch(config), Judge(config))
    specs, results = capture(config), []
    for name, spec in specs.items():
        for mode in ("without", "with"):
            asked = copy.deepcopy(spec)
            if mode == "without":
                asked["evidence"]["relatedLogs"] = ""
            fix, trace = decider.decide(asked, [], [])
            ok = bool(re.search(CAUSE[name], fix["rootCause"], re.IGNORECASE))
            results.append({"app": name, "mode": mode, "ok": ok, "rootCause": fix["rootCause"],
                            "llm": trace.get("llm"), "judge": trace.get("judge")})
            print(f"{name:7} {mode:8} {'ok ' if ok else 'NO '} {fix['rootCause'][:200]}", flush=True)
    Path(path).write_text(json.dumps({"specs": specs, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "related-logs.json")
