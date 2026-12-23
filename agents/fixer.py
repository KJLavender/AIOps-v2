"""Fix tools for an outside agent (e.g. kagent) - the logic behind agents/mcp_server.py.

The caller is an LLM, so every argument is untrusted. The tools take only a
namespace, a pod, an action name and its parameters. Everything else - the
symptom, the owning Deployment, the container, the patch - is worked out here
from the live cluster, so a model can't unlock an action by lying about the
symptom or slip in a patch of its own. Each apply runs the same gates as the
v2 pipeline: the action catalog and its limits, the evidence check, the
readiness-path pre-check, then validation and rollback.

No `mcp` import here: this module is plain Python and unit-tested on its own.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

from aiops import actions
from aiops.collector import Collector
from aiops.config import Config
from aiops.evidence import collect, redact
from aiops.judge import Judge
from aiops.kube import KubeClient, KubectlError
from aiops.models import Diagnosis, DiagnosisSource, PodIssue
from aiops.validation import Validator

from .repair import http_status, precheck

log = logging.getLogger("agents.fixer")

_NAMESPACE_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_POD_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_ACTION_RE = re.compile(r"^[a-z_]{1,40}$")
# Never touched, whatever AIOPS_NAMESPACES says: the cluster itself, this
# project and the agent platform calling us.
_PROTECTED = frozenset({"kube-system", "kube-public", "kube-node-lease", "kagent", "ate-system", "monitoring"})


def params_help(config: Config) -> dict[str, dict[str, str]]:
    """What each action's params mean. Descriptions, not sample values: a model
    copies a sample verbatim (it sent "/ready" to an app that only serves "/")."""
    return {
        "set_readiness_probe_path": {"path": "a URL path the app already answers with 2xx; "
                                             "look for it in the logs, it is not the failing path"},
        "rollout_restart": {},
        "lower_requests": {"cpu": "optional, lower than the current cpu request",
                           "memory": "optional, lower than the current memory request"},
        "set_memory_limit": {"memory": f"higher than the current limit, at most {config.max_memory_limit}"},
    }


# Sent back with every apply_fix that ran. Models (qwen3.5 in the kagent run)
# often ended the turn on the tool result without telling anyone; a line in the
# result itself is harder to miss than one in the system prompt.
AFTER_APPLY = ("This was the final step for this pod. Do not call more tools. Reply to the user "
               "now in one or two sentences: what changed, and whether it was validated or rolled back.")

# Sent back with a refused check_fix. In the trigger run on kind the model called
# apply_fix with an action check_fix had just refused, which asks a person to
# approve something apply_fix will refuse anyway.
AFTER_REFUSED_CHECK = ("apply_fix would refuse this too, so do not call it with this action and "
                       "parameters. Try a different action only if the evidence supports it; "
                       "otherwise reply to the user and stop.")


class Refused(Exception):
    pass


@dataclass
class Target:
    namespace: str
    pod: str
    issue: Optional[PodIssue]
    deployment_name: Optional[str]
    deployment: Optional[dict]


class FixTools:
    def __init__(self, config: Config, kube: KubeClient, validator: Optional[Validator] = None,
                 judge: Optional[Judge] = None,
                 status_of: Callable[[str], Optional[int]] = http_status) -> None:
        self.config = config
        self.kube = kube
        self.validator = validator or Validator(kube, config)
        self.judge = judge or Judge(config)
        self.status_of = status_of
        self.collector = Collector(kube, config)
        self._rolled_back: set[str] = set()  # in memory: forgotten on restart
        self._apply_lock = threading.Lock()  # one change at a time

    # --- tools -----------------------------------------------------------------
    def inspect_workload(self, namespace: str, pod: str) -> dict[str, Any]:
        try:
            target = self._target(namespace, pod)
        except Refused as exc:
            return self._refused("inspect", namespace, pod, exc)
        issue = target.issue
        if issue is None:
            return {"ok": True, "healthy": True, "pod": pod,
                    "message": "no problem detected (a pod NotReady for less than "
                               f"{self.config.not_ready_grace_seconds}s is not flagged yet)"}
        allowed = actions.allowed_for(issue.symptom, "llm")
        help_ = params_help(self.config)
        return {
            "ok": True, "healthy": False, "pod": pod, "symptom": issue.symptom.value,
            "message": redact(issue.message), "deployment": target.deployment_name,
            "container": issue.container,
            "allowedActions": {a: help_[a] for a in allowed},
            "evidence": collect(self.kube, issue, target.deployment_name, target.deployment, self.config),
        }

    def check_fix(self, namespace: str, pod: str, action: str,
                  params: Optional[dict] = None) -> dict[str, Any]:
        try:
            target, plan, _ = self._evaluate(namespace, pod, action, params)
        except Refused as exc:
            return {**self._refused("check", namespace, pod, exc, action=action), "next": AFTER_REFUSED_CHECK}
        return {"ok": True, "deployment": target.deployment_name, "change": plan.summary,
                "note": "apply_fix re-checks all of this against the live cluster"}

    def apply_fix(self, namespace: str, pod: str, action: str,
                  params: Optional[dict] = None) -> dict[str, Any]:
        result = self._apply(namespace, pod, action, params)
        if result.get("result") != "refused":
            result["next"] = AFTER_APPLY
        return result

    def _apply(self, namespace: str, pod: str, action: str, params: Optional[dict]) -> dict[str, Any]:
        with self._apply_lock:
            try:
                if not self.config.auto_fix:
                    raise Refused("auto-fix is disabled (AIOPS_AUTO_FIX=false)")
                target, plan, params = self._evaluate(namespace, pod, action, params)
            except Refused as exc:
                return self._refused("apply", namespace, pod, exc, action=action)
            dep = target.deployment_name
            if self.config.dry_run:
                log.info("dry-run %s/%s: %s", namespace, dep, plan.summary)
                return {"ok": False, "result": "dry_run", "change": plan.summary}

            rc, out, err = self.kube.patch("deployment", dep, namespace, plan.patch)
            if rc != 0:
                reason = f"patch failed: {(err or out).strip()}"[:300]
                log.warning("apply %s/%s: %s", namespace, dep, reason)
                return {"ok": False, "result": "patch_failed", "reason": reason}
            log.info("applied %s/%s: %s", namespace, dep, plan.summary)

            check = self.validator.validate(Diagnosis(
                DiagnosisSource.LLM, target.issue.symptom, "", plan.summary,
                target_kind="Deployment", target_name=dep, target_namespace=namespace))
            if check.success:
                log.info("validated %s/%s", namespace, dep)
                return {"ok": True, "result": "validated", "change": plan.summary, "detail": check.detail}

            self._rolled_back.add(self._key(namespace, dep, action, params))
            if not self.config.rollback_on_failure:
                return {"ok": False, "result": "failed", "change": plan.summary, "detail": check.detail}
            rc, out, err = self.kube.rollout_undo(namespace, dep)
            undo = (out if rc == 0 else err or out).strip()[:300]
            log.warning("validation failed on %s/%s (%s), rollback: %s", namespace, dep, check.detail, undo)
            return {"ok": False, "result": "rolled_back" if rc == 0 else "rollback_failed",
                    "change": plan.summary, "detail": check.detail, "rollback": undo}

    # --- checks ----------------------------------------------------------------
    def _target(self, namespace: str, pod: str) -> Target:
        if not isinstance(namespace, str) or not _NAMESPACE_RE.match(namespace):
            raise Refused(f"invalid namespace {namespace!r}")
        if not isinstance(pod, str) or not _POD_RE.match(pod):
            raise Refused(f"invalid pod name {pod!r}")
        if namespace in _PROTECTED or namespace == self.config.system_namespace:
            raise Refused(f"namespace {namespace} is off limits")
        if not self.config.all_namespaces and namespace not in self.config.namespaces:
            raise Refused(f"namespace {namespace} is not watched")
        try:
            pod_obj = self.kube.get("pod", pod, namespace)
        except KubectlError as exc:
            raise Refused(f"cannot read pod {namespace}/{pod}: {exc}") from None
        issue = self.collector.analyze(pod_obj)
        dep_name, deployment = self.kube.get_owner_deployment(namespace, pod) if issue else (None, None)
        return Target(namespace, pod, issue, dep_name, deployment)

    def _evaluate(self, namespace: str, pod: str, action: str,
                  params: Optional[dict]) -> tuple[Target, actions.ActionPlan, dict[str, str]]:
        if not isinstance(action, str) or not _ACTION_RE.match(action):
            raise Refused(f"invalid action {action!r}")
        params = _clean_params(params)
        target = self._target(namespace, pod)
        issue = target.issue
        if issue is None:
            raise Refused("the pod looks healthy; there is nothing to fix")
        if not target.deployment:
            raise Refused("the pod has no owning Deployment to change")
        try:
            plan = actions.build_plan(action, params, issue.symptom, target.deployment,
                                      issue.container, self.config, source="llm")
        except actions.UnsafeAction as exc:
            raise Refused(str(exc)) from None
        evidence = collect(self.kube, issue, target.deployment_name, target.deployment, self.config)
        problem = self.judge.evidence_problem(issue, action, evidence["events"],
                                              evidence["previousLogs"] or evidence["logs"])
        if problem:
            raise Refused(problem)
        if self._key(namespace, target.deployment_name, action, params) in self._rolled_back:
            raise Refused("this exact fix failed validation and was rolled back before")
        problem = precheck(self.config, self.kube, self.status_of, plan, target.deployment,
                           namespace, issue.container, params)
        if problem:
            raise Refused(problem)
        return target, plan, params

    @staticmethod
    def _key(namespace: str, deployment: Optional[str], action: str, params: Optional[dict]) -> str:
        return json.dumps([namespace, deployment, action, params or {}], sort_keys=True)

    @staticmethod
    def _refused(tool: str, namespace: Any, pod: Any, exc: Refused, action: Any = None) -> dict[str, Any]:
        log.info("%s %s/%s %s refused: %s", tool, namespace, pod, action or "", exc)
        return {"ok": False, "result": "refused", "reason": str(exc)}


def _clean_params(params: Any) -> dict[str, str]:
    if params in (None, ""):
        return {}
    if not isinstance(params, dict) or len(params) > 4:
        raise Refused("params must be a small object of name -> value")
    clean: dict[str, str] = {}
    for key, value in params.items():
        if not isinstance(key, str) or not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise Refused(f"invalid parameter {key!r}")
        clean[key] = str(value)[:120]
    return clean
