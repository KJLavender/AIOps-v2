"""Same evidence, with and without the past cases from Elasticsearch.

    python experiments/past-cases/scenarios.py path a b c | kubectl apply -f -
    python experiments/past-cases/compare.py capture path.json path a b c   # needs the cluster
    python experiments/past-cases/compare.py ask path.json                  # needs only the model

"capture" takes one snapshot of each failing app with the monitor's own code. "ask"
gives the diagnose code each snapshot twice, with and without the past cases. They
are separate so that a small machine never runs the test apps and the model at once.
"""
import copy
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agents.diagnose import Decider  # noqa: E402
from aiops import casebook, evidence  # noqa: E402
from aiops.collector import Collector  # noqa: E402
from aiops.config import Config  # noqa: E402
from aiops.judge import Judge  # noqa: E402
from aiops.kube import KubeClient  # noqa: E402
from aiops.llm.ollama import OllamaAnalyzer  # noqa: E402
from aiops.websearch import WebSearch  # noqa: E402


def right(kind: str, answer: dict, text: str) -> bool:
    """What a person who knows the cause would accept. memory has no allowed action, so read its text."""
    action, path = answer.get("action"), (answer.get("params") or {}).get("path")
    if kind == "memory":
        sizes = [int(n) * (1024 if u == "G" else 1) for n, u in re.findall(r"(\d+)\s*([MG])i?B?", text)]
        return bool(re.search(r"memory", text, re.I)) and max(sizes, default=0) >= 128
    if kind in ("path", "nginx"):
        return action == "set_readiness_probe_path" and path == {"path": "/-/ready", "nginx": "/"}[kind]
    return not action  # hang, port: every allowed action is useless


def capture(config: Config, names: list[str], wait: int = 170) -> dict:
    kube, found, deadline = KubeClient(config), {}, time.time() + wait
    while len(found) < len(names) and time.time() < deadline:
        for issue in Collector(kube, config).scan():
            name, deployment = kube.get_owner_deployment(issue.namespace, issue.pod)
            if name not in names or name in found:
                continue
            data = evidence.collect(kube, issue, name, deployment, config, related=False)
            data["pastCases"], data["pastCasesNote"] = casebook.similar(config, issue.symptom.value, data)
            found[name] = {"key": f"{issue.namespace}/{name}/{issue.symptom.value}", "symptom": issue.symptom.value,
                           "message": issue.message, "restartCount": issue.restart_count, "evidence": data,
                           "target": {"namespace": issue.namespace, "pod": issue.pod,
                                      "container": issue.container or "", "deployment": name}}
        time.sleep(3)
    return found


def ask(path: str) -> None:
    config, saved = Config.from_env(), json.loads(Path(path).read_text(encoding="utf-8"))
    kind = saved["kind"]
    decider = Decider(config, OllamaAnalyzer(config), WebSearch(config), Judge(config))
    results = []
    for name, spec in saved["specs"].items():
        for mode in ("without", "with"):
            asked = copy.deepcopy(spec)
            if mode == "without":
                asked["evidence"]["pastCases"] = ""
            fix, trace = decider.decide(asked, [], [])
            answer = trace.get("llm") or {}
            text = f"{answer.get('rootCause', '')} | {fix['summary']}"
            results.append({"kind": kind, "app": name, "mode": mode, "right": right(kind, answer, text),
                            "action": answer.get("action"), "params": answer.get("params"), "text": text,
                            "asksApproval": fix["autoApply"], "judge": trace.get("judge"), "rejected": trace.get("rejected"),
                            "pastCases": asked["evidence"]["pastCases"]})
            r = results[-1]
            print(f"{kind:6} {name:10} {mode:7} {'ok' if r['right'] else 'NO'} approval={r['asksApproval']!s:5} "
                  f"{r['action']} {r['params']} | {text[:230]}", flush=True)
    Path(path).write_text(json.dumps({**saved, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1] == "ask":
        ask(sys.argv[2])
    else:
        out, fault, apps = sys.argv[2], sys.argv[3], sys.argv[4:]
        found = capture(Config.from_env(), apps)
        Path(out).write_text(json.dumps({"kind": fault, "specs": found}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{fault}: {len(found)}/{len(apps)} captured")
