"""Fix tools for an outside agent (e.g. kagent) - the logic behind agents/mcp_server.py.

The caller is an LLM, so every argument is untrusted. The tools take only a
namespace, a pod, an action name and its parameters. Everything else - the
symptom, the owning Deployment, the container, the patch - is worked out here
from the live cluster, so a model can't unlock an action by lying about the
symptom or slip in a patch of its own. Each apply runs the same gates as the
v2 pipeline: the action catalog and its limits, the evidence check, the
readiness-path pre-check, then validation and rollback.

With a store (AIOPS_HANDOFF=kagent) apply_fix changes nothing itself. It writes the
approved fix as a Remediation; repair applies it, validate checks it, and the
result comes back here. Only an Incident that diagnose handed to kagent (phase
Discussing) can be fixed this way, and taking it is a compare-and-swap, so kagent
and the pipeline never work on the same problem at once.

No `mcp` import here: this module is plain Python and unit-tested on its own.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from aiops import actions, crd
from aiops.collector import Collector
from aiops.config import Config
from aiops.evidence import collect, redact
from aiops.judge import Judge
from aiops.kube import KubeClient, KubectlError
from aiops.models import Diagnosis, DiagnosisSource, PodIssue
from aiops.validation import Validator

from .diagnose import same_fix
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
                                             "look for it in the logs, it is not the failing path. "
                                             "If the logs show none, try the root path /. check_fix "
                                             "requests the path on the running pod before accepting it"},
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
                       "parameters. {others}If no action fits the evidence, reply to the user and stop.")


# A forgotten parameter is a slip, not a verdict on the fix. In the home lab run the model
# picked the right action without a path, was told not to try again, and gave up.
_REQUIRED = {"set_readiness_probe_path": "path", "set_memory_limit": "memory"}


class Refused(Exception):
    pass


class MissingParam(Refused):
    pass


@dataclass
class Target:
    namespace: str
    pod: str
    issue: Optional[PodIssue]
    deployment_name: Optional[str]
    deployment: Optional[dict]
    incident: Optional[dict] = None  # only with a store: the Incident this fix would close


class FixTools:
    def __init__(self, config: Config, kube: KubeClient, validator: Optional[Validator] = None,
                 judge: Optional[Judge] = None,
                 status_of: Callable[[str], Optional[int]] = http_status,
                 store: Optional[crd.Store] = None, wait_seconds: float = 540, poll_seconds: float = 3) -> None:
        self.config = config
        self.kube = kube
        self.validator = validator or Validator(kube, config)
        self.judge = judge or Judge(config)
        self.status_of = status_of
        self.store = store
        self.wait_seconds = wait_seconds  # below the RemoteMCPServer timeout (600s)
        self.poll_seconds = poll_seconds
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
        except MissingParam as exc:
            return {**self._refused("check", namespace, pod, exc, action=action),
                    "next": "Call check_fix again with the same action and this parameter filled in."}
        except Refused as exc:
            return {**self._refused("check", namespace, pod, exc, action=action),
                    "next": AFTER_REFUSED_CHECK.format(others=self._others(namespace, pod, action))}
        # Spelled out in full: the 4b model dropped `params` on the way from here to apply_fix,
        # so a person was asked to approve a path change that didn't say which path.
        call = {"namespace": namespace, "pod": pod, "action": action, "params": _clean_params(params)}
        return {"ok": True, "deployment": target.deployment_name, "change": plan.summary,
                "note": "apply_fix re-checks all of this against the live cluster",
                "next": f"To make this change, call apply_fix with {json.dumps(call)} and your reason."}

    def apply_fix(self, namespace: str, pod: str, action: str,
                  params: Optional[dict] = None, reason: Optional[str] = None) -> dict[str, Any]:
        if self.store is not None:
            result = self._hand_over(namespace, pod, action, params, reason)
        else:
            result = self._apply(namespace, pod, action, params)
        if result.get("result") != "refused":
            result["next"] = AFTER_APPLY
        elif result.get("missing"):
            # Never filled in here: the person approved a request that didn't show the value.
            result["next"] = "Nothing was changed. Call check_fix with this parameter filled in, then apply_fix."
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

    # --- through the repair agent ------------------------------------------------
    def _hand_over(self, namespace: str, pod: str, action: str, params: Optional[dict],
                   reason: Optional[str]) -> dict[str, Any]:
        try:
            if not self.config.auto_fix:
                raise Refused("auto-fix is disabled (AIOPS_AUTO_FIX=false)")
            target, plan, params = self._evaluate(namespace, pod, action, params)
            incident = self._claim(target, plan)
        except Refused as exc:
            return self._refused("apply", namespace, pod, exc, action=action)
        name = incident["metadata"]["name"]
        discussion = (incident.get("status") or {}).get("discussion") or {}
        why = redact(str(reason or "")).strip()[:300]
        try:
            self.store.create("Remediation", {
                "incident": incident["spec"].get("key", ""),
                "symptom": target.issue.symptom.value,
                "target": {"namespace": namespace, "deployment": target.deployment_name,
                           "container": target.issue.container or ""},
                "source": "llm",  # repair applies the narrow LLM catalog, not the one for rules
                "rootCause": why or "not given by the model",
                "summary": f"{plan.summary} (kagent)",
                "action": action, "params": params, "autoApply": True,
                "evaluation": {"via": "kagent", "conversation": discussion.get("contextId", "")},
            }, name=name, owner=incident,
                labels={f"{crd.GROUP}/namespace": namespace, f"{crd.GROUP}/source": "llm"},
                status={"phase": crd.PROPOSED, "message": f"approved in kagent: {plan.summary}",
                        "approvedBy": "kagent", "approvedAt": crd.now()})
        except KubectlError as exc:
            self.store.set_status(incident, crd.UNRESOLVED, f"could not hand the fix to repair: {exc}")
            return {"ok": False, "result": "not_applied", "reason": f"could not record the fix: {exc}"[:300]}
        log.info("%s: %s/%s handed to repair: %s", name, namespace, target.deployment_name, plan.summary)
        return {**self._wait(name), "change": plan.summary}

    def _incident(self, target: Target) -> dict:
        """The Incident waiting for exactly this workload and symptom, or Refused."""
        for inc in self.store.list("incidents"):
            t = inc["spec"]["target"]
            if (crd.phase(inc) == crd.DISCUSSING and inc["spec"]["symptom"] == target.issue.symptom.value
                    and t.get("namespace") == target.namespace and t.get("deployment") == target.deployment_name):
                return inc
        raise Refused("no incident of this workload is waiting for a fix from here; "
                      "the pipeline is already handling it or has closed it")

    def _claim(self, target: Target, plan: actions.ActionPlan) -> dict:
        """Move the Incident Discussing -> Proposed. Whoever does it first owns the fix."""
        incident = target.incident
        for _ in range(3):
            try:
                return self.store.set_status(incident, crd.PROPOSED, f"approved in kagent: {plan.summary}",
                                             if_unchanged=True)
            except crd.Conflict:  # often just diagnose noting that the conversation waits
                incident = self._incident(target)
        raise Refused("the incident keeps changing; try again")

    def _wait(self, name: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.wait_seconds
        while time.monotonic() < deadline:
            rem = self.store.get("remediations", name) or {}
            phase, status = crd.phase(rem), rem.get("status") or {}
            message = status.get("message", "")
            if phase == crd.VALIDATED:
                return {"ok": True, "result": "validated", "detail": message}
            if phase == crd.ROLLED_BACK:
                failed = [h["message"] for h in status.get("history", []) if h["phase"] == crd.FAILED]
                return {"ok": False, "result": "rolled_back", "detail": failed[-1] if failed else "",
                        "rollback": message}
            if phase == crd.REJECTED:
                applied = any(h["phase"] == crd.APPLIED for h in status.get("history", []))
                return {"ok": False, "result": "rollback_failed" if applied else "not_applied", "reason": message}
            time.sleep(self.poll_seconds)
        return {"ok": False, "result": "pending", "reason": "repair or validate has not finished; "
                f"see `kubectl get remediation {name} -n {self.config.system_namespace}`"}

    def _others(self, namespace: str, pod: str, action: str) -> str:
        """The allowed actions that were not tried yet, for a model that would give up after one."""
        try:
            issue = self._target(namespace, pod).issue
        except Refused:
            return ""
        others = [a for a in actions.allowed_for(issue.symptom, "llm") if a != action] if issue else []
        return f"Not tried yet for this symptom: {', '.join(others)}. " if others else ""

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
        needed = _REQUIRED.get(action)
        if needed and not params.get(needed, "").strip():
            raise MissingParam(f'params needs "{needed}": {params_help(self.config)[action][needed]}')
        target = self._target(namespace, pod)
        issue = target.issue
        if issue is None:
            raise Refused("the pod looks healthy; there is nothing to fix")
        if not target.deployment:
            raise Refused("the pod has no owning Deployment to change")
        if self.store is not None:
            target.incident = self._incident(target)
        try:
            plan = actions.build_plan(action, params, issue.symptom, target.deployment,
                                      issue.container, self.config, source="llm")
        except actions.UnsafeAction as exc:
            raise Refused(str(exc)) from None
        evidence = collect(self.kube, issue, target.deployment_name, target.deployment, self.config, related=False)
        problem = self.judge.evidence_problem(issue, action, evidence["events"],
                                              evidence["previousLogs"] or evidence["logs"])
        if problem:
            raise Refused(problem)
        if (self._key(namespace, target.deployment_name, action, params) in self._rolled_back
                or self._failed_before(target, action, params)):
            raise Refused("this exact fix failed validation and was rolled back before")
        problem = precheck(self.config, self.kube, self.status_of, plan, target.deployment,
                           namespace, issue.container, params)
        if problem:
            raise Refused(problem)
        return target, plan, params

    def _failed_before(self, target: Target, action: str, params: dict) -> bool:
        where = {"namespace": target.namespace, "deployment": target.deployment_name}
        return self.store is not None and any(
            crd.phase(r) in (crd.ROLLED_BACK, crd.FAILED) and same_fix(r, where, action, params)
            for r in self.store.list("remediations"))

    @staticmethod
    def _key(namespace: str, deployment: Optional[str], action: str, params: Optional[dict]) -> str:
        return json.dumps([namespace, deployment, action, params or {}], sort_keys=True)

    @staticmethod
    def _refused(tool: str, namespace: Any, pod: Any, exc: Refused, action: Any = None) -> dict[str, Any]:
        log.info("%s %s/%s %s refused: %s", tool, namespace, pod, action or "", exc)
        return {"ok": False, "result": "refused", "reason": str(exc),
                **({"missing": True} if isinstance(exc, MissingParam) else {})}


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
