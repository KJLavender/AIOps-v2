"""Older versions of ConfigMaps, and going back to one.

Kubernetes keeps no history of a ConfigMap. With AIOPS_CONFIG_HISTORY the monitor
keeps one: a copy of every version a Deployment uses, in the agents' own namespace.
A version is good for a Deployment once its pods started with it and stayed healthy.

When an app fails after such a change, the Incident says which keys changed (never
the values, diagnose talks to an LLM and the web) and diagnose may propose
`restore_config`. A person always has to approve it. repair checks the live
ConfigMap again, puts the old content back and restarts the app.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from . import rollout
from .actions import ActionPlan, UnsafeAction
from .evidence import notes, redact
from .kube import KubeClient, KubectlError
from .models import PodIssue, Symptom

log = logging.getLogger("aiops.confighistory")

ACTION = "restore_config"
SYMPTOMS = frozenset({Symptom.CRASH_LOOP_BACKOFF, Symptom.NOT_READY, Symptom.CREATE_CONTAINER_CONFIG_ERROR})

_GROUP = "aiops.homelab.dev"
_LABEL, _SOURCE = f"{_GROUP}/config-version", f"{_GROUP}/config-of"
_CHANGED, _GOOD = f"{_GROUP}/changed-at", f"{_GROUP}/good-for"
_MAX_BYTES = 200_000
_KEEP = 3
_SYNC = timedelta(seconds=120)  # a mounted ConfigMap can be this old when a container restarts in its old pod
_MISSING_KEY = re.compile(r"couldn't find key (\S+) in ConfigMap \S+?/(\S+)", re.IGNORECASE)
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_DIGEST = re.compile(r"^[0-9a-f]{16}$")


# --- one ConfigMap -----------------------------------------------------------
def content(config_map: dict) -> dict[str, dict]:
    return {part: config_map[part] for part in ("data", "binaryData") if config_map.get(part)}


def digest(config_map: dict) -> str:
    return hashlib.sha256(json.dumps(content(config_map), sort_keys=True).encode("utf-8")).hexdigest()[:16]


def copy_name(namespace: str, name: str, version: str) -> str:
    return f"config-{hashlib.sha256(f'{namespace}/{name}'.encode()).hexdigest()[:12]}-{version}"


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def changed_at(config_map: dict) -> str:
    """Kubernetes notes when each writer last changed a field. Right even if the monitor was off then."""
    meta = config_map["metadata"]
    times = [f["time"] for f in meta.get("managedFields") or [] if f.get("time")]
    return max([meta["creationTimestamp"], *times], key=_time)


def managed_by(config_map: dict) -> str:
    """Somebody who would put the new content straight back, or ""."""
    owner = next((o for o in config_map["metadata"].get("ownerReferences") or [] if o.get("controller")), None)
    return rollout.managed_by(config_map) or (f"{owner['kind']} {owner['name']}" if owner else "")


def used(deployment: dict, container: Optional[str] = None) -> dict[str, bool]:
    """ConfigMaps the pods (or only one container) read -> whether as files, which can change while it runs."""
    spec = deployment["spec"]["template"].get("spec") or {}
    volumes: dict[str, list[str]] = {}
    for volume in spec.get("volumes") or []:
        sources = [volume, *((volume.get("projected") or {}).get("sources") or [])]
        volumes[volume["name"]] = [s["configMap"]["name"] for s in sources if (s.get("configMap") or {}).get("name")]
    found: dict[str, bool] = {}
    for c in [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]:
        if container and c.get("name") != container:
            continue
        refs = [(e.get("configMapRef") or {}).get("name") for e in c.get("envFrom") or []]
        refs += [((e.get("valueFrom") or {}).get("configMapKeyRef") or {}).get("name") for e in c.get("env") or []]
        for name in filter(None, refs):
            found.setdefault(name, False)
        for mount in c.get("volumeMounts") or []:
            for name in volumes.get(mount["name"], []):
                found[name] = True
    return found


def changes(old: dict, new: dict) -> list[str]:
    """Which keys differ and by how much. No values: people do put passwords in ConfigMaps."""
    before = {**(old.get("data") or {}), **(old.get("binaryData") or {})}
    after = {**(new.get("data") or {}), **(new.get("binaryData") or {})}
    found = []
    for key in sorted(set(before) | set(after)):
        if key not in before or key not in after:
            found.append(f"{key} {'added' if key not in before else 'removed'}")
        elif before[key] != after[key]:
            a, b = before[key].splitlines(), after[key].splitlines()
            lines = max(len(set(a) - set(b)), len(set(b) - set(a)))
            found.append(f"{key} changed" + (f" ({lines} line{'s' if lines > 1 else ''})" if lines and len(a) > 1 else ""))
    return [redact(line)[:120] for line in found[:10]]


def _belongs(pod: dict, deployment: dict) -> bool:
    wanted = (deployment["spec"].get("selector") or {}).get("matchLabels") or {}
    return bool(wanted) and wanted.items() <= (pod["metadata"].get("labels") or {}).items()


def _read_it(pod: dict, since: datetime) -> bool:
    """Did every container of this pod start with the content that is there since `since`?"""
    if _time(pod["metadata"]["creationTimestamp"]) >= since:
        return True
    started = [((s.get("state") or {}).get("running") or {}).get("startedAt")
               for s in (pod.get("status") or {}).get("containerStatuses") or []]
    return bool(started) and all(s and _time(s) >= since + _SYNC for s in started)


# --- the kept versions -------------------------------------------------------
class History:
    """Copies are ConfigMaps too, marked immutable. Only the monitor writes them."""

    def __init__(self, kube: KubeClient, namespace: str) -> None:
        self.kube = kube
        self.namespace = namespace
        self._known: Optional[dict[str, dict[str, dict]]] = None  # "namespace/name" -> version -> changed, good

    # --- monitor ---
    def record(self, namespace: str) -> None:
        """Keep the current version of each ConfigMap in use, and note for whom it works."""
        known = self._load()
        found: dict[str, list[dict]] = {"Deployment": [], "ConfigMap": [], "Pod": []}
        for item in self._list("deployments,configmaps,pods", namespace, "--show-managed-fields"):
            found[item["kind"]].append(item)
        live = {c["metadata"]["name"]: c for c in found["ConfigMap"]}
        users: dict[str, list[dict]] = {}
        for deployment in found["Deployment"]:
            for name in used(deployment):
                if name in live:
                    users.setdefault(name, []).append(deployment)
        for name, apps in users.items():
            if len(json.dumps(content(live[name]))) > _MAX_BYTES:
                continue
            source, version = f"{namespace}/{name}", digest(live[name])
            versions = known.setdefault(source, {})
            if version not in versions:
                self._keep(namespace, live[name], version)
                versions[version] = {"changed": changed_at(live[name]), "good": {}}
            elif version != self._newest(versions):  # somebody went back to it
                versions[version]["changed"] = changed_at(live[name])
                self._annotate(source, version, versions[version])
            entry = versions[version]
            for app in apps:
                app_name = app["metadata"]["name"]
                if app_name in entry["good"]:
                    continue
                pods = [p for p in found["Pod"] if _belongs(p, app)]
                if (rollout.up_to_date(app) and rollout.recovered(pods)
                        and all(_read_it(p, _time(entry["changed"])) for p in pods)):
                    entry["good"][app_name] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    self._annotate(source, version, entry)
            self._prune(source, versions, version)

    def last_change(self, deployment: dict, issue: PodIssue, now: Optional[datetime] = None) -> dict[str, Any]:
        """The newest change to a ConfigMap the failing container reads, and the version to go back to."""
        app, known, found = deployment["metadata"]["name"], self._load(), []
        for name, as_files in used(deployment, issue.container).items():
            versions = known.get(f"{issue.namespace}/{name}") or {}
            good = [v for v, e in versions.items() if app in e["good"]]
            if not good:
                continue
            try:
                live = self.kube.get("configmap", name, issue.namespace)
            except KubectlError:
                continue  # deleted: there is nothing to compare
            current = digest(live)
            good = [v for v in good if v != current]
            if current not in versions or not good:
                continue
            entry, to = versions[current], max(good, key=lambda v: _time(versions[v]["changed"]))
            if _time(versions[to]["changed"]) > _time(entry["changed"]):
                continue
            # Settings in the environment are read once, at the start.
            if not as_files and not _started_after(issue, _time(entry["changed"])):
                continue
            old = self.kube.get("configmap", copy_name(issue.namespace, name, to), self.namespace)
            if not _explains(issue, name, old, live):
                continue
            minutes = lambda t: int(((now or datetime.now(timezone.utc)) - _time(t)).total_seconds() // 60)  # noqa: E731
            found.append({
                "configMap": name, "from": current, "to": to, "changedAt": entry["changed"],
                "minutesAgo": minutes(entry["changed"]), "workedBefore": app in entry["good"],
                "changes": changes(old, live), "notes": notes(live), "managedBy": managed_by(live) or rollout.managed_by(deployment),
                "alsoUsedBy": sorted(d["metadata"]["name"] for d in self._list("deployments", issue.namespace)
                                     if name in used(d) and d["metadata"]["name"] != app)})
        return max(found, key=lambda c: _time(c["changedAt"]), default={})

    # --- repair ---
    def stored(self, namespace: str, name: str, version: str) -> dict:
        """A kept version, checked (raises UnsafeAction)."""
        try:
            copy = self.kube.get("configmap", copy_name(namespace, name, version), self.namespace)
        except KubectlError:
            raise UnsafeAction(f"version {version} of {name} is no longer kept") from None
        if (copy["metadata"].get("annotations") or {}).get(_SOURCE) != f"{namespace}/{name}" or digest(copy) != version:
            raise UnsafeAction(f"the kept version {version} of {name} is not what it says")
        return copy

    def put(self, namespace: str, name: str, live: dict, wanted: dict) -> tuple[int, str, str]:
        """Replace the content, unless somebody changed the ConfigMap since `live` was read."""
        ops: list[dict] = [{"op": "test", "path": "/metadata/resourceVersion",
                            "value": live["metadata"]["resourceVersion"]}]
        for part in ("data", "binaryData"):
            if wanted.get(part):
                ops.append({"op": "add", "path": f"/{part}", "value": wanted[part]})
            elif live.get(part):
                ops.append({"op": "remove", "path": f"/{part}"})
        # Not as an argument: that is limited to 128 KB, and arguments show up in the process list.
        return self.kube.run(["patch", "configmap", name, "-n", namespace, "--type=json", "--patch-file=/dev/stdin",
                              "-o", "name"], input=json.dumps(ops))

    # --- storage ---
    def _list(self, kind: str, namespace: str, *args: str) -> list[dict]:
        return self.kube.run_json(["get", kind, "-n", namespace, "-o", "json", *args]).get("items", [])

    def _load(self) -> dict[str, dict[str, dict]]:
        if self._known is None:
            known: dict[str, dict[str, dict]] = {}
            for copy in self._list("configmaps", self.namespace, "-l", f"{_LABEL}=true"):
                notes = copy["metadata"].get("annotations") or {}
                known.setdefault(notes[_SOURCE], {})[digest(copy)] = {
                    "changed": notes[_CHANGED], "good": json.loads(notes.get(_GOOD) or "{}")}
            self._known = known
        return self._known

    @staticmethod
    def _newest(versions: dict[str, dict]) -> str:
        return max(versions, key=lambda v: _time(versions[v]["changed"]))

    def _keep(self, namespace: str, config_map: dict, version: str) -> None:
        name = config_map["metadata"]["name"]
        body = {"apiVersion": "v1", "kind": "ConfigMap", "immutable": True, **content(config_map),
                "metadata": {"name": copy_name(namespace, name, version), "namespace": self.namespace,
                             "labels": {_LABEL: "true"},
                             "annotations": {_SOURCE: f"{namespace}/{name}", _CHANGED: changed_at(config_map)}}}
        rc, out, err = self.kube.run(["create", "-f", "-", "-o", "name"], input=json.dumps(body))
        if rc != 0 and "AlreadyExists" not in err:
            raise KubectlError((err or out).strip())
        log.info("kept version %s of %s/%s", version, namespace, name)

    def _annotate(self, source: str, version: str, entry: dict) -> None:
        namespace, _, name = source.partition("/")
        notes = {_CHANGED: entry["changed"], _GOOD: json.dumps(entry["good"])}
        rc, out, err = self.kube.patch("configmap", copy_name(namespace, name, version), self.namespace,
                                       {"metadata": {"annotations": notes}}, patch_type="merge")
        if rc != 0:
            self._known = None  # read it again next time
            raise KubectlError((err or out).strip())

    def _prune(self, source: str, versions: dict[str, dict], current: str) -> None:
        """Keep the newest versions, and for every app the newest ones that worked."""
        order = sorted(versions, key=lambda v: _time(versions[v]["changed"]), reverse=True)
        keep = {current, *order[:_KEEP]}
        for app in {a for e in versions.values() for a in e["good"]}:
            keep.update([v for v in order if app in versions[v]["good"]][:_KEEP])
        namespace, _, name = source.partition("/")
        for version in set(versions) - keep:
            self.kube.run(["delete", "configmap", copy_name(namespace, name, version), "-n", self.namespace,
                           "--wait=false", "--ignore-not-found"])
            del versions[version]


def _started_after(issue: PodIssue, since: datetime) -> bool:
    raw = issue.raw or {}
    created = (raw.get("metadata") or {}).get("creationTimestamp")
    if created and _time(created) >= since:
        return True
    status = raw.get("status") or {}
    for s in [*(status.get("containerStatuses") or []), *(status.get("initContainerStatuses") or [])]:
        states = [*(s.get("state") or {}).values(), *(s.get("lastState") or {}).values()]
        if s.get("name") == issue.container and any(x.get("startedAt") and _time(x["startedAt"]) >= since for x in states):
            return True
    return False


def _explains(issue: PodIssue, name: str, old: dict, live: dict) -> bool:
    if issue.symptom != Symptom.CREATE_CONTAINER_CONFIG_ERROR:
        return True
    missing = _MISSING_KEY.search(issue.message or "")
    return bool(missing) and missing.group(2).strip("\"'.,") == name and missing.group(1) in (old.get("data") or {})


# --- repair ------------------------------------------------------------------
def plan(history: History, deployment: dict, namespace: str, params: dict) -> ActionPlan:
    """Check a proposed restore_config against the live cluster (raises UnsafeAction)."""
    name, old, new = (str(params.get(k) or "") for k in ("configMap", "to", "from"))
    if not (_NAME.match(name) and _DIGEST.match(old) and _DIGEST.match(new)) or old == new:
        raise UnsafeAction("restore_config needs configMap, from and to")
    if name not in used(deployment):
        raise UnsafeAction(f"the Deployment doesn't use the ConfigMap {name}")
    wanted = history.stored(namespace, name, old)
    history.stored(namespace, name, new)  # needed to undo this
    live = history.kube.get("configmap", name, namespace)
    if digest(live) not in (old, new):  # `old`: repair was cut off after this step, only the restart is missing
        raise UnsafeAction(f"{name} has been changed again")
    if live.get("immutable"):
        raise UnsafeAction(f"{name} is immutable")
    tool = managed_by(live) or rollout.managed_by(deployment)
    if tool:
        raise UnsafeAction(f"{tool} would undo this; revert the change there")
    restart = {"spec": {"template": {"metadata": {"annotations": {
        "kubectl.kubernetes.io/restartedAt": datetime.now(timezone.utc).isoformat()}}}}}
    return ActionPlan(ACTION, restart, f"Put back version {old} of the ConfigMap {name} and restart the app",
                      config=None if digest(live) == old else {"live": live, "wanted": wanted})


def undo(history: History, namespace: str, params: dict) -> Optional[str]:
    """Put the newer content back -> why not, or None."""
    name = params["configMap"]
    try:
        live = history.kube.get("configmap", name, namespace)
        if digest(live) != params["to"]:
            return f"{name} has been changed since, left alone"
        rc, out, err = history.put(namespace, name, live, history.stored(namespace, name, params["from"]))
    except (KubectlError, UnsafeAction) as exc:
        return str(exc)
    return None if rc == 0 else (err or out).strip()


def suspicious(change: dict, window_minutes: int) -> bool:
    """No pod of this app has worked with it yet, or it is new enough to be the likely cause."""
    return bool(change) and window_minutes > 0 and (not change["workedBefore"] or change["minutesAgo"] <= window_minutes)


def is_ours(action: Optional[str]) -> bool:
    """Going back is no recipe for next time and says nothing about another app."""
    return action in (ACTION, rollout.ACTION)
