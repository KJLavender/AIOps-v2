"""Did the newest version break it? What changed, and which version to go back to.

Kubernetes keeps the older versions of a Deployment as ReplicaSets. The monitor
compares the newest one with the one before and writes the result into the
Incident (`lastChange`). diagnose may then propose `roll_back`, which a person
has to approve. repair works everything out again from the live cluster before
it changes anything.

Only the Deployment itself has versions. A changed ConfigMap, Secret or database
doesn't show up here and isn't undone.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from .actions import ActionPlan, UnsafeAction
from .casebook import spec_changes
from .evidence import redact
from .models import PodIssue, Symptom

ACTION = "roll_back"
# Not OOMKilled: a rule raises the limit for that. A version that needs more memory is not a bad version.
SYMPTOMS = frozenset({Symptom.CRASH_LOOP_BACKOFF, Symptom.IMAGE_PULL_BACKOFF, Symptom.ERR_IMAGE_PULL,
                      Symptom.CREATE_CONTAINER_CONFIG_ERROR, Symptom.NOT_READY, Symptom.PENDING})

_REVISION = "deployment.kubernetes.io/revision"
_RESTARTED = "kubectl.kubernetes.io/restartedAt"  # a restart makes a new version with nothing changed in it
_SHOWN = ("image", "command", "args", "resources", "ports", "readinessProbe", "livenessProbe", "startupProbe")
_GITOPS = {"argocd.argoproj.io/instance": "Argo CD", "argocd.argoproj.io/tracking-id": "Argo CD",
           "kustomize.toolkit.fluxcd.io/name": "Flux", "helm.toolkit.fluxcd.io/name": "Flux"}


_SCHEDULING = ("nodeSelector", "nodeName", "affinity", "tolerations", "topologySpreadConstraints",
               "priorityClassName", "volumes", "hostNetwork")
_MISSING_REF = re.compile(r'(?:configmap|secret) "([^"]+)" not found', re.IGNORECASE)


def _revision(obj: dict) -> int:
    value = (obj.get("metadata", {}).get("annotations") or {}).get(_REVISION, "")
    return int(value) if value.isdigit() else 0


def _versions(deployment: dict, replicasets: list[dict]) -> dict[int, dict]:
    uid = deployment["metadata"].get("uid")
    return {_revision(rs): rs for rs in replicasets if _revision(rs)
            and any(o.get("uid") == uid for o in rs["metadata"].get("ownerReferences") or [])}


def _template(rs: dict) -> dict:
    template = rs["spec"]["template"]
    meta = template.get("metadata") or {}
    return {"labels": {k: v for k, v in (meta.get("labels") or {}).items() if k != "pod-template-hash"},
            "annotations": {k: v for k, v in (meta.get("annotations") or {}).items() if k != _RESTARTED},
            "spec": template.get("spec") or {}}


def _by_name(items: Optional[list[dict]]) -> dict[str, dict]:
    return {i.get("name", ""): i for i in items or []}


def _container_changes(name: str, old: dict, new: dict) -> list[str]:
    found = []
    for field in sorted(set(old) | set(new)):
        a, b = old.get(field), new.get(field)
        if a == b:
            continue
        if field == "env":  # names only: the values may be secrets
            before, after = _by_name(a), _by_name(b)
            for var in sorted(set(before) | set(after)):
                if before.get(var) != after.get(var):
                    word = "added" if var not in before else "removed" if var not in after else "changed"
                    found.append(f"{name}: env {var} {word}")
            if before == after:  # the order or a duplicate
                found.append(f"{name}: env changed")
        elif field in _SHOWN:
            found += [f"{name}: {line}" if "httpHeaders" not in line else f"{name}: {field} headers changed"
                      for line in spec_changes(a, b, field)]
        else:
            found.append(f"{name}: {field} changed")
    return found


def changes(old_rs: dict, new_rs: dict) -> list[str]:
    """What the newer version changed, one line each, without values that may be secret."""
    old, new = _template(old_rs), _template(new_rs)
    found = [f"pod {part} changed" for part in ("labels", "annotations") if old[part] != new[part]]
    for field in sorted(set(old["spec"]) | set(new["spec"])):
        a, b = old["spec"].get(field), new["spec"].get(field)
        if a == b:
            continue
        if field not in ("containers", "initContainers"):
            found.append(f"{field} changed")
            continue
        before, after = _by_name(a), _by_name(b)
        for name in sorted(set(before) | set(after)):
            if name not in before or name not in after:
                found.append(f"container {name} {'added' if name not in before else 'removed'}")
            else:
                found += _container_changes(name, before[name], after[name])
    return [redact(line)[:200] for line in found[:12]]


def _explains(issue: PodIssue, old_rs: dict, new_rs: dict) -> bool:
    """Could what changed cause this symptom? If the older version has the same flaw, going back is pointless."""
    old, new = _template(old_rs)["spec"], _template(new_rs)["spec"]
    if old == new:
        # Only labels or annotations differ. Often an annotation that restarts the pods because a
        # ConfigMap changed: the older version would read the same new ConfigMap.
        return False

    def containers(spec: dict, *fields: str) -> dict:
        return {c.get("name"): [c.get(f) for f in fields]
                for kind in ("initContainers", "containers") for c in spec.get(kind) or []}

    if issue.symptom in (Symptom.IMAGE_PULL_BACKOFF, Symptom.ERR_IMAGE_PULL):
        before, after = containers(old, "image"), containers(new, "image")
        return before.get(issue.container) != after.get(issue.container)
    if issue.symptom == Symptom.CREATE_CONTAINER_CONFIG_ERROR:
        missing = _MISSING_REF.search(issue.message or "")
        return not (missing and json.dumps(missing.group(1)) in json.dumps(old))
    if issue.symptom == Symptom.PENDING:
        return (containers(old, "resources", "ports") != containers(new, "resources", "ports")
                or any(old.get(f) != new.get(f) for f in _SCHEDULING))
    return True


def managed_by(deployment: dict) -> str:
    """A GitOps tool that would put the new version straight back, or ""."""
    meta = deployment["metadata"]
    marks = {**(meta.get("labels") or {}), **(meta.get("annotations") or {})}
    return next((tool for key, tool in _GITOPS.items() if key in marks), "")


def bad_versions(remediations: Iterable[dict], namespace: str, deployment: str) -> set[int]:
    """Versions our own history speaks against: the ones we repaired, and fixes that were undone."""
    bad = set()
    for rem in remediations:
        target, status = rem["spec"]["target"], rem.get("status") or {}
        before = str(status.get("revisionBefore") or "")
        if rem["spec"].get("action") == "restore_config":  # the ConfigMap was bad, not the version
            continue
        if (target.get("namespace"), target.get("deployment")) != (namespace, deployment) or not before.isdigit():
            continue
        bad.add(int(before))
        if status.get("phase") == "RolledBack":
            bad.add(int(before) + 1)
    return bad


def last_change(deployment: dict, replicasets: list[dict], issue: PodIssue, bad: Iterable[int] = (),
                now: Optional[datetime] = None) -> dict[str, Any]:
    """The newest version compared with the one to go back to. {} when there is nothing to go back to."""
    versions, newest = _versions(deployment, replicasets), _revision(deployment)
    current = versions.get(newest)
    owners = [o.get("name") for o in ((issue.raw or {}).get("metadata") or {}).get("ownerReferences") or []]
    if current is None or current["metadata"]["name"] not in owners:
        return {}  # the failing pod is from an older version, so the newest one didn't break it
    known_bad = set(bad)
    older = [r for r, rs in versions.items()
             if r < newest and r not in known_bad and _template(rs) != _template(current)]
    if not older:
        return {}
    # During a rolling update the old pods stay until new ones are ready. Those prove their version works.
    to = max([r for r in older if (versions[r].get("status") or {}).get("readyReplicas")] or older)
    if not _explains(issue, versions[to], current):
        return {}
    created = datetime.fromisoformat(current["metadata"]["creationTimestamp"].replace("Z", "+00:00"))
    progress = next((c for c in (deployment.get("status") or {}).get("conditions") or []
                     if c.get("type") == "Progressing"), {})
    return {
        "from": str(newest), "to": str(to),
        "minutesAgo": int(((now or datetime.now(timezone.utc)) - created).total_seconds() // 60),
        "finished": progress.get("reason") == "NewReplicaSetAvailable",  # it was fully up at least once
        "oldPodsReady": (versions[to].get("status") or {}).get("readyReplicas") or 0,
        "changes": changes(versions[to], current),
        "managedBy": managed_by(deployment),
    }


def suspicious(change: dict, window_minutes: int) -> bool:
    """New enough to be the likely cause, or never worked at all."""
    return bool(change) and window_minutes > 0 and (not change["finished"] or change["minutesAgo"] <= window_minutes)


def up_to_date(deployment: dict) -> bool:
    """Every replica runs the newest spec and is available."""
    status, wanted = deployment.get("status") or {}, (deployment.get("spec") or {}).get("replicas", 1)
    return (wanted > 0 and status.get("observedGeneration") == deployment["metadata"].get("generation")
            and status.get("updatedReplicas") == status.get("availableReplicas") == status.get("replicas") == wanted)


def recovered(pods: list[dict], seconds: int = 60, now: Optional[datetime] = None) -> bool:
    """Every pod ready and running for a while. A crashing app also looks fine for a few seconds."""
    now = now or datetime.now(timezone.utc)
    pods = [p for p in pods if not p.get("metadata", {}).get("deletionTimestamp")]
    for pod in pods:
        statuses = (pod.get("status") or {}).get("containerStatuses") or []
        if not statuses:
            return False
        for status in statuses:
            started = ((status.get("state") or {}).get("running") or {}).get("startedAt")
            if (not status.get("ready") or not started
                    or (now - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds() < seconds):
                return False
    return bool(pods)


def plan(deployment: dict, replicasets: list[dict], params: dict, bad: Iterable[int] = ()) -> ActionPlan:
    """Check a proposed roll_back against the live Deployment (raises UnsafeAction)."""
    versions, newest = _versions(deployment, replicasets), _revision(deployment)
    old, new = str(params.get("to") or ""), str(params.get("from") or "")
    if not (old.isdigit() and new.isdigit()):
        raise UnsafeAction("roll_back needs the version numbers from and to")
    if int(new) != newest or newest not in versions:
        raise UnsafeAction(f"the Deployment is at version {newest} now, not {new}")
    if int(old) >= newest or int(old) not in versions:
        raise UnsafeAction(f"version {old} is no longer kept")
    if int(old) in set(bad):
        raise UnsafeAction(f"version {old} was broken before")
    tool = managed_by(deployment)
    if tool:
        raise UnsafeAction(f"{tool} would undo this; revert the change in Git")
    if _template(versions[int(old)])["spec"] == _template(versions[newest])["spec"]:
        raise UnsafeAction(f"version {old} runs the same as version {new}")
    return ActionPlan(ACTION, {}, f"Roll back from version {new} to version {old}", undo_to=old)
