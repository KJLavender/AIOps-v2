"""Monitor agent: notices failing pods and opens Incidents.

Permissions: read pods / logs / events / Deployments in the watched
namespaces; create Incidents. It never changes a workload.
"""
from __future__ import annotations

import logging
from typing import Optional

from aiops import casebook, confighistory, crd, evidence, rollout
from aiops.collector import Collector
from aiops.config import Config
from aiops.kube import KubeClient, KubectlError, container_from_deployment, deployment_selector
from aiops.metrics import METRICS
from aiops.models import PodIssue

from . import approval, outcomes

log = logging.getLogger("agents.monitor")


def issue_key(namespace: str, workload: str, symptom: str) -> str:
    return f"{namespace}/{workload}/{symptom}"


def fingerprint(issue: PodIssue, deployment: Optional[dict]) -> str:
    """Changes when someone changes the workload (Deployment generation), not on every restart."""
    generation = (deployment or {}).get("metadata", {}).get("generation", issue.pod)
    return crd.short_hash(f"{issue.namespace}/{generation}/{issue.symptom.value}")


class Monitor:
    def __init__(self, config: Config, kube: KubeClient, store: crd.Store) -> None:
        self.config = config
        self.kube = kube
        self.store = store
        self.collector = Collector(kube, config)
        self._in_casebook: set[str] = set()
        self.history = confighistory.History(kube, config.system_namespace) if config.config_history else None

    def step(self) -> None:
        incidents = self.store.list("incidents")
        latest: dict[str, dict] = {}
        for inc in sorted(incidents, key=lambda i: i["metadata"]["creationTimestamp"]):
            latest[inc["spec"]["key"]] = inc
        # A pod that can't pull its image alternates between two symptoms. One problem, one Incident:
        # nothing new is opened for a Deployment while something is being done about it.
        busy = {(i["spec"]["target"]["namespace"], i["spec"]["target"]["deployment"])
                for i in incidents if crd.phase(i) in crd.ACTIVE_INCIDENT and i["spec"]["target"].get("deployment")}
        open_count = sum(1 for i in incidents if crd.phase(i) in crd.ACTIVE_INCIDENT)
        METRICS.set("aiops_incidents_open", open_count)
        METRICS.set("aiops_lessons", len(self.store.list("lessons")))

        self.record_configs()
        for issue in self.collector.scan():
            deployment_name, deployment = self.kube.get_owner_deployment(issue.namespace, issue.pod)
            if not deployment_name and self._gone(issue):
                continue
            workload = deployment_name or issue.pod
            key = issue_key(issue.namespace, workload, issue.symptom.value)
            fp = fingerprint(issue, deployment)
            if (issue.namespace, deployment_name) in busy or not self._should_open(latest.get(key), fp):
                continue
            # Remember it now: another broken pod of the same Deployment may come next in this scan.
            latest[key] = self.open_incident(issue, key, deployment_name, deployment, fp)
            if deployment_name:
                busy.add((issue.namespace, deployment_name))
        self.prune(incidents)
        self.bookkeeping()
        if casebook.enabled(self.config):
            self.fill_casebook(incidents, latest)

    def record_configs(self) -> None:
        for namespace in self.config.namespaces if self.history else []:
            try:
                self.history.record(namespace)
            except KubectlError as exc:  # finding broken pods matters more
                log.warning("cannot keep the ConfigMap versions of %s: %s", namespace, exc)

    def _gone(self, issue: PodIssue) -> bool:
        """A pod replaced since the scan has no owner to look up. Without this check it got an
        Incident of its own, under the pod's name, while the Deployment was being fixed."""
        try:
            self.kube.get("pod", issue.pod, issue.namespace)
            return False
        except KubectlError:
            return True  # gone, or the API didn't answer: the next scan is seconds away

    def bookkeeping(self) -> None:
        """Reject unanswered approval requests; copy finished Remediations into Outcomes."""
        remediations = self.store.list("remediations")
        if approval.expire_stale(self.store, remediations):
            remediations = self.store.list("remediations")
        stored = self.store.list("outcomes")
        known = {o["metadata"]["name"] for o in stored}
        outcomes.record(self.store, remediations, known)
        outcomes.prune(self.store, stored, self.config.outcome_retention_days)
        METRICS.set("aiops_outcomes", len(known))

    def fill_casebook(self, incidents: list[dict], latest: dict[str, dict]) -> None:
        """Copy finished repairs to Elasticsearch. What fails to save is tried again next loop,
        so an Elasticsearch outage shorter than the Incident retention loses nothing."""
        by_name = {i["metadata"]["name"]: i for i in incidents}
        for rem in self.store.list("remediations"):
            name = rem["metadata"]["name"]
            outcome = outcomes.outcome_spec(rem)
            if outcome is None or name in self._in_casebook or name not in by_name:
                continue
            if outcome["result"] not in casebook.KNOWN:  # never tried, so it proves nothing
                continue
            if confighistory.is_ours(outcome["action"]):  # version numbers say nothing about another app
                continue
            doc = casebook.case(by_name[name], result=outcome["result"], source=outcome["source"],
                                fix=casebook.fix_text(outcome["action"], outcome["params"]),
                                root_cause=rem["spec"].get("rootCause", ""))
            if not casebook.save(self.config, doc):
                return
            self._in_casebook.add(name)
        for inc in latest.values():
            if crd.phase(inc) == crd.UNRESOLVED and not self._learn_from_person(inc):
                return

    def _learn_from_person(self, inc: dict) -> bool:
        """AIOps gave up, then somebody changed the Deployment and it is healthy now: remember what
        they changed. -> False when Elasticsearch did not take it."""
        target = inc["spec"]["target"]
        before = (inc["spec"].get("evidence") or {}).get("container")
        if not target.get("deployment") or not before:
            return True
        try:
            live = self.kube.get("deployment", target["deployment"], target["namespace"])
        except KubectlError:
            return True
        container = container_from_deployment(live, target.get("container") or None)
        if container is None:  # renamed or removed: nothing to compare
            return True
        changes = casebook.spec_changes(before, evidence.container_summary(container))
        if not changes or not rollout.up_to_date(live):
            return True
        fix = "; ".join(changes)[:300]
        if not casebook.save(self.config, casebook.case(inc, result=casebook.BY_HAND, fix=fix, source="person")):
            return False
        self.store.set_status(inc, crd.RESOLVED, f"fixed by hand: {fix}")
        return True

    def _should_open(self, last: Optional[dict], fp: str = "") -> bool:
        if last is None:
            return True
        if crd.phase(last) in crd.ACTIVE_INCIDENT or crd.phase(last) == "":
            return False  # someone is already on it (or about to be)
        updated = (last.get("status") or {}).get("updatedAt") or last["metadata"]["creationTimestamp"]
        age = crd.age_seconds(updated)
        if age < self.config.incident_cooldown_seconds:
            return False
        # Unresolved and nothing changed since (same Deployment generation):
        # the same diagnosis would come out, so only look again rarely.
        if crd.phase(last) == crd.UNRESOLVED and last["spec"].get("fingerprint") == fp:
            return age >= self.config.unresolved_recheck_hours * 3600
        return True

    def open_incident(self, issue: PodIssue, key: str, deployment_name: Optional[str],
                      deployment: Optional[dict], fp: str = "") -> dict:
        found = evidence.collect(self.kube, issue, deployment_name, deployment, self.config)
        change = self._last_change(issue, deployment_name, deployment)
        if change:
            found["lastChange"] = change
        if self.history and deployment and issue.symptom in confighistory.SYMPTOMS:
            try:
                config_change = self.history.last_change(deployment, issue)
            except KubectlError as exc:
                log.warning("cannot compare the ConfigMaps of %s/%s: %s", issue.namespace, deployment_name, exc)
                config_change = {}
            if config_change:
                written = config_change.pop("notes") + found.get("notes", [])
                found.update(configChange=config_change, **({"notes": written[:2]} if written else {}))
        if casebook.enabled(self.config):
            found["pastCases"], found["pastCasesNote"] = casebook.similar(
                self.config, issue.symptom.value, found)
        spec = {
            "key": key,
            "fingerprint": fp,
            "symptom": issue.symptom.value,
            "message": evidence.redact(issue.message)[:500],
            "restartCount": issue.restart_count,
            "target": {"namespace": issue.namespace, "pod": issue.pod,
                       "container": issue.container or "", "deployment": deployment_name or ""},
            "evidence": found,
        }
        labels = {f"{crd.GROUP}/namespace": issue.namespace,
                  f"{crd.GROUP}/symptom": issue.symptom.value,
                  f"{crd.GROUP}/key": crd.short_hash(key)}
        inc = self.store.create("Incident", spec, generate_name="inc-", labels=labels,
                                status={"phase": crd.OPEN, "message": spec["message"][:200]})
        METRICS.inc("aiops_incidents_created_total", namespace=issue.namespace, symptom=issue.symptom.value)
        log.info("opened %s for %s (%s)", inc["metadata"]["name"], key, spec["message"][:80])
        return inc

    def _last_change(self, issue: PodIssue, name: Optional[str], deployment: Optional[dict]) -> dict:
        """What the newest version changed, if the failing pod belongs to it (rollout.py)."""
        if not deployment or issue.symptom not in rollout.SYMPTOMS or not self.config.bad_rollout_window_minutes:
            return {}
        try:
            replicasets = self.kube.list_replicasets(issue.namespace, deployment_selector(deployment))
        except KubectlError as exc:
            log.warning("cannot read the versions of %s/%s: %s", issue.namespace, name, exc)
            return {}
        return rollout.last_change(deployment, replicasets, issue,
                                   rollout.bad_versions(self.store.list("remediations"), issue.namespace, name))

    def prune(self, incidents: list[dict]) -> None:
        """Finished Incidents older than the retention go (Remediations follow via ownerRefs)."""
        limit = self.config.retention_days * 86400
        for inc in incidents:
            if crd.phase(inc) in crd.ACTIVE_INCIDENT:
                continue
            if crd.age_seconds((inc.get("status") or {}).get("updatedAt")) > limit:
                self.store.delete("incidents", inc["metadata"]["name"])
