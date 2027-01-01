# AIOps v2

**English** | [繁體中文](README.zh-TW.md)

![An app that is killed for using too much memory. The agents raise its limit from 48Mi to 512Mi, and the app runs again.](docs/images/demo.gif)

AIOps v2 repairs broken apps in Kubernetes, using only the kinds of changes you allow. (Kubernetes runs your apps as containers, in units called pods.)

It finds a pod that is failing, works out why, changes one setting, and checks that the app is healthy again. If it isn't, the change is undone. Built-in rules handle the simple cases. For others you can add an LLM, and a person has to approve what it suggests before anything changes.

The recording above is a real run of the demo below. It took about a minute; the waiting has been shortened. The app was being killed because it needs more memory than its limit allows.

## Try it on your computer

You need docker, [kind](https://kind.sigs.k8s.io/) (runs a small Kubernetes cluster inside docker), kubectl and helm. No GPU and no LLM.

```bash
git clone https://github.com/KJLavender/AIOps-v2 && cd AIOps-v2
bash deploy/quickstart.sh
```

The script creates a cluster, builds the image and installs the Helm chart together with an app that is killed again and again because its memory limit is too low. Then it waits until the agents have raised the limit and checked the result. On our PC the whole run took about 2 minutes, and the app was fixed 39 seconds after the agents had started. The Kubernetes node image (about 400 MB) was already downloaded.

It uses its own kubeconfig file, so your other clusters are not touched. To remove everything: `kind delete cluster --name aiops-try`.

## What it can fix

| Problem | What it changes | Who decides |
| --- | --- | --- |
| Killed for using too much memory | Raises the memory limit, up to a maximum you set | A rule, right away |
| The image tag doesn't exist | Switches to an image you listed for this case | A rule, right away |
| Crashes because an environment variable is missing | Sets it to a value you listed | A rule, right away |
| The health check asks for a page the app doesn't have | Changes the health check's path | The LLM suggests, a person approves |
| A new version of the app doesn't start, or breaks within an hour | Goes back to the version before it | A rule suggests, a person approves |
| A changed ConfigMap breaks the app ([off by default](#undoing-a-change-to-a-configmap)) | Puts the last content that worked back | A rule suggests, a person approves |
| Running but never ready, for another reason | Restarts it | The LLM suggests, a person approves |

A fix that has worked is remembered. If the same app breaks the same way again, it is applied without asking.

For everything else, such as a crash in a version that had been running fine or a cluster without enough room, it reports the likely cause and changes nothing. It only changes Deployments, and ConfigMaps if you turn that on.

## Why it is careful

- The LLM can't run commands or write its own changes. It picks from a short list, and a separate program builds the change and checks it.
- The part that talks to the LLM can't change your apps. The part that changes your apps can't reach the internet.
- Every change is checked afterward. One that didn't help is undone, and the same change isn't tried on that app again while the record is kept (7 days by default).
- The LLM runs on your own hardware through [Ollama](https://ollama.com/). Web search is off by default in the Helm chart. If you turn it on, error text is sent to a search service, with passwords and tokens removed first.

This is a home lab project. It runs on one PC, and most of the failures it was tested with were made for testing. Start with `repair.dryRun=true`, and read the [limitations](#limitations) before you use it on anything important.

This is what the console shows:

![Console](docs/images/console.png)

## Install with Helm

You need a cluster whose network plugin enforces NetworkPolicy. The image is public (`ghcr.io/kjlavender/aiops-v2`), so there is nothing to build:

```bash
git clone https://github.com/KJLavender/AIOps-v2 && cd AIOps-v2

helm install aiops charts/aiops-v2 -n aiops-system --create-namespace \
  --set 'watchNamespaces={shop,web}' \
  --set repair.dryRun=true
```

`watchNamespaces` lists the namespaces the agents may look at and change. They have no rights in any other. With `repair.dryRun=true` they only record what they would change. Set it to `false` when you agree with what you see. Problems it has already recorded are looked at again when the app changes, or after 6 hours.

To let an LLM handle what the rules don't cover, add `--set llm.enabled=true --set llm.url=http://<ollama>:11434`. Its fixes wait for a person. Without ntfy you answer from a terminal: `kubectl -n aiops-system exec deploy/aiops-monitor -- python -m agents.approval <remediation> approve`.

All settings are in [`charts/aiops-v2/values.yaml`](charts/aiops-v2/values.yaml). Good to know:

- The API server's address is looked up when you install and written into the NetworkPolicies. If it changes, run `helm upgrade` again.
- If your app is itself installed by Helm or Argo CD, their next upgrade or sync can put the old value back. Copy a good fix into your own files.
- Install it once per cluster, in a namespace of its own.
- `helm uninstall` leaves the four custom resource types and their objects. Helm doesn't update those types either: after pulling a new version, run `kubectl apply -f crds/`.
- The chart covers the four agents and the watchdog. The dashboard, the nightly evaluation and kagent are still separate files in `deploy/`.
- Tested on kind with Kubernetes 1.37 only, on an amd64 PC. There is an arm64 image too, but nobody has tried it yet.

## Why split it into four agents

This is the second version. [Version 1](https://github.com/KJLavender/homelab/tree/agent-v1) is one program that does everything in a single loop. Version 2 splits the job across four small programs ("agents") that each have only the permissions they need. The rules, the list of allowed fixes, the prompt-injection filter, the LLM judge and the test scenarios come from v1. The home lab it looks after (monitoring, portal, services) is in [homelab](https://github.com/KJLavender/homelab).

A single agent has a security problem. The process that reads web search results (untrusted text) also has permission to change Deployments (the objects that describe how an app runs). If the filter has a bug and a search result is poisoned, the agent could apply a bad change.

In v2 each agent runs as its own pod with its own Kubernetes ServiceAccount (an identity with its own permissions). The agents never call each other. They pass work along by creating and updating Kubernetes objects.

- The agent that reads the web and talks to the LLM has no right to change anything in the cluster.
- The agent that changes the cluster has no route to the internet. It never applies a change someone else wrote. It rebuilds the change itself.
- Logs are cleaned of secrets before any other agent sees them, so they cannot leak into a web search.
- Every step is a Kubernetes object with a history. You can read it with `kubectl get incidents,remediations,lessons`.
- A fix the LLM came up with waits for a person to tap "Approve" on a phone notification. Rules and fixes that already worked on that workload run on their own.
- Every finished fix is copied into an Outcome with its scores and what really happened, so the LLM's confidence can be checked against reality over time.
- Diagnosis and validation run in worker pools, so one slow fix does not block the others.
- An issue that could not be fixed is looked at again only when the workload changes (its Deployment generation changes), or after 6 hours.

## How it works

```mermaid
sequenceDiagram
    autonumber
    participant K as Watched workloads
    participant M as monitor
    participant D as diagnose
    participant R as repair
    participant V as validate
    Note over M,V: hand-over objects live in aiops-system
    M->>K: list pods (read-only)
    M->>M: Incident {evidence: redacted logs, events, container spec}
    D->>D: rules → Lessons → web search + guard → LLM → judge
    D->>D: Remediation {action, params, autoApply}
    Note over D,R: an LLM fix waits in AwaitingApproval until a person taps Approve (ntfy)
    R->>K: get live Deployment
    R->>R: rebuild patch from catalog, re-check allowlists, pre-check pod
    R->>K: kubectl patch
    V->>K: rollout status, Running & Ready & stable
    alt validated
        V->>V: Incident Resolved, Lesson upserted
    else failed
        V->>R: Remediation Failed
        R->>K: kubectl rollout undo
    end
```

This is the history of one real fix, taken from `status.history` of a Remediation:

```
13:56:34  Proposed    Change app readiness probe path /healthz -> / (LLM + web)   <- diagnose
13:56:38  Applying    re-checking the proposal against the live cluster           <- repair
13:56:39  Applied     Change app readiness probe path /healthz -> /               <- repair
13:57:11  Validated   Running & Ready & stable                                     <- validate
```

## The four agents

| Agent | What it does | Kubernetes rights (in watched namespaces) | Network |
| --- | --- | --- | --- |
| monitor | Finds failing pods, saves cleaned-up evidence, opens Incidents, removes old ones, records Outcomes, serves the web console and takes the approve / reject answers | Read pods, logs, events, Deployments, ReplicaSets (ConfigMaps if you turn on their history) | Kubernetes API only |
| diagnose | Tries rules, then past Lessons, then a guarded web search, then the LLM, then a judge. Writes a Remediation proposal | None | API, Ollama, internet on port 443 |
| repair | Rebuilds the change from the list of allowed actions against the live Deployment, checks it, patches it. Rolls back fixes that fail | Get and patch Deployments, read ReplicaSets and pods (get and patch ConfigMaps if you turn on their history) | API and pod network (for the pre-check). No internet |
| validate | Waits for the rollout, checks the pod is Running, Ready and stable, records Lessons | Read Deployments, ReplicaSets, pods | API only |

All four use the same image. You pick the role on the command line: `python -m agents <monitor|diagnose|repair|validate>`. They run as non-root with a read-only root filesystem, dropped capabilities and the `RuntimeDefault` seccomp profile.

## The objects they pass around

These are custom resources (CRDs, objects you define yourself). The group is `aiops.homelab.dev/v1alpha1`, and all of them live in the `aiops-system` namespace.

| Kind | Created by | Phases |
| --- | --- | --- |
| `Incident` | monitor | `Open`, `Diagnosing`, `Proposed`, `Remediating`, then `Resolved` or `Unresolved`. With kagent also `Discussing`, see [Both together](#both-together) |
| `Remediation` | diagnose (owned by its Incident) | `AwaitingApproval` (LLM fixes), `Proposed` or `Recommended`, then `Applying`, `Applied`, then `Validated` or `Failed`, then `RolledBack`; or `Rejected` |
| `Lesson` | validate (one per workload and symptom) | none |
| `Outcome` | monitor (one per finished Remediation, kept 365 days) | none |

```console
$ kubectl get incidents,remediations,lessons -n aiops-system
NAME                                  WORKLOAD                                     PHASE
incident.aiops.homelab.dev/inc-cxcff  aiops-demo/case6-readiness/NotReady          Resolved
incident.aiops.homelab.dev/inc-vc5kh  aiops-demo/case1-crashloop/CrashLoopBackOff  Unresolved

NAME                                     TARGET           SOURCE  ACTION                    PHASE
remediation.aiops.homelab.dev/inc-cxcff  case6-readiness  llm     set_readiness_probe_path  Validated
remediation.aiops.homelab.dev/inc-vc5kh  case1-crashloop  llm                               Recommended

NAME                                          WORKLOAD         SYMPTOM   ACTION
lesson.aiops.homelab.dev/lesson-44255cd418cf  case6-readiness  NotReady  set_readiness_probe_path
```

The `phase` field is the whole coordination protocol. Each agent only picks up objects in the phases it owns. After a restart, diagnose and repair also pick up what they were in the middle of, so any agent can restart at any time.

## Security boundaries

These permissions were checked on a running cluster with `kubectl auth can-i` and with real connections from inside each pod:

| | read pod logs | patch Deployments | reach a pod | reach the internet | reach the LLM |
| --- | :-: | :-: | :-: | :-: | :-: |
| monitor | yes | no | no | no | no |
| diagnose | no | no | no | yes | yes |
| repair | no | yes | yes | no | no |
| validate | no | no | no | no | no |

- RBAC (Kubernetes permissions): one ServiceAccount per agent, with namespaced Roles only. [`deploy/generate_rbac.py`](deploy/generate_rbac.py) holds the table and generates `deploy/10-rbac.yaml`. No agent can read Secrets, delete workloads, or touch `kube-system` or `monitoring`. ConfigMaps are out of reach too, unless you turn on their history.
- The monitor can change one thing: the status of a Remediation that waits for approval (approve, reject, or expire it). It cannot touch workloads, and repair still re-checks everything after an approval.
- NetworkPolicy (firewall rules for pods): everything in `aiops-system` is denied by default, then each agent gets the traffic it needs ([`deploy/30-networkpolicy.yaml`](deploy/30-networkpolicy.yaml)).
- Evidence cleaning: passwords, tokens, bearer and basic auth headers, AWS keys, GitHub tokens, JWTs and `user:pass@` URLs are removed from logs and events. Environment variable values are never copied, only their names.
- No patch is handed over. A Remediation holds an `action` and its `params`, never a patch. The repair agent builds the patch from the live Deployment using the list of allowed actions. A tampered proposal such as `set_image: evil/miner` is refused.

## Checks on fixes the LLM suggests

1. Guard: search results are scanned for prompt injection (instruction overrides, role hijacks, agent directives, `curl | sh`, `privileged`). Flagged results are dropped before the LLM sees them.
2. Short list of actions: the LLM can only name `set_readiness_probe_path`, `rollout_restart`, `lower_requests` or `set_memory_limit`. Each is tied to a symptom and checked afterward. `set_image` and `set_env` exist only for fixed rules and only with values the operator approved.
3. Evidence check and judge: the action must match something in the evidence, and nothing in the evidence may rule it out. For example, a restart is refused when the latest probe failure is "connection refused" (nothing listens on that port) or an HTTP 4xx (the app is up, just not on that path). A restart changes neither. This check is plain code and runs even when the judge is turned off. Then a second LLM call grades whether the answer is grounded in the evidence, fits the problem and is safe. It sees only the cluster evidence, and is told that startup noise is normal and the latest events count most.
4. Live pre-check (repair): a new probe path must answer 2xx or 3xx on a running pod before the patch is applied.
5. Validation and rollback: the pod must be Running, Ready and stable, or the change is undone with `rollout undo`. A fix that was rolled back is not proposed or applied again while its record is kept (`AIOPS_RETENTION_DAYS`, 7 days).
6. Lessons: only fixes that passed validation are reused, and only for the same workload.
7. Human approval: a fix from the LLM is only applied after a person approves it. See below.

### Human approval

Fixes come from three places, and each gets a different level of trust:

| Source | What happens |
| --- | --- |
| Fixed rule | Applied automatically |
| Lesson (this exact fix already worked on this workload) | Applied automatically |
| LLM | Passes every check above, then waits in `AwaitingApproval` |
| Going back a version (`roll_back`), whoever proposed it | Waits in `AwaitingApproval` |
| Putting an older ConfigMap back (`restore_config`) | Waits in `AwaitingApproval` |

While it waits, diagnose sends an ntfy notification to the `aiops-approvals` topic with the target, the change, the confidence and the judge's scores, and two buttons. Each button sends a POST to the monitor console with a one-time token. Only the token's SHA-256 is stored on the Remediation, so reading the cluster objects is not enough to approve anything. A wrong token gets 403, a second answer gets 409, and a request nobody answers is rejected after an hour (`AIOPS_APPROVAL_TTL`).

Approving only moves the Remediation to `Proposed`. repair still rebuilds the patch from the live Deployment and runs the pre-check, so a person saying yes never skips a check. Without a phone you can answer from a terminal: `python -m agents.approval <remediation> approve` (or `reject`).

Once the same fix has been approved and validated on a workload, it becomes a Lesson, and the next time it is applied without asking. Trust is earned per workload.

A real run on the cluster:

```
18:16:49  AwaitingApproval  Change app readiness probe path /healthz -> / (LLM + web)   <- diagnose
18:18:45  Proposed          approved by a human (ntfy)                                  <- monitor
18:18:50  Applying          re-checking the proposal against the live cluster           <- repair
18:18:52  Applied           Change app readiness probe path /healthz -> /               <- repair
18:19:24  Validated         Running & Ready & stable                                     <- validate
```

### Going back to the previous version

Many failures start with a new version. Kubernetes keeps the older versions of a Deployment, so when a pod fails, the monitor compares the newest version with the one before and saves the differences in the Incident. If the newest version never came up, or is at most an hour old (`AIOPS_BAD_ROLLOUT_WINDOW`), diagnose proposes going back. This uses fixed rules, no LLM. A fixed rule or a Lesson that fits the problem goes first.

The request a person sees lists what would be undone, for example:

```
Roll back from version 2 to version 1 (2 of its pods still work). This undoes: app: image: shop:1.4 -> shop:1.5
```

Environment variables are listed by name only, because their values may be secret.

If somebody left a note in the annotations of the Deployment, for example "on hold until Monday", the request shows it too. The agents can't tell a fault from something done on purpose, so read the note before you approve. Anyone who can edit the Deployment can write such a note.

It is not proposed when it can't help: the failing pod is from an older version, the image can't be pulled but the image didn't change, only labels or annotations changed, or the older version needs the same missing ConfigMap. If Argo CD or Flux manages the app, the agents only advise reverting the change in Git, because the tool would put the new version straight back. After the approval, repair looks again and does nothing if somebody has rolled out another version or the app works by now. If the older version fails too, the change is undone.

Only the Deployment has versions. Changes to a ConfigMap (see the next section), a Secret or a database are not undone, so check that the older version still works with them before you approve. An app that was deleted and created again has no older versions to go back to.

This was tested on a kind cluster with nine small apps broken on purpose: a wrong image, a wrong command, a missing environment variable, a wrong probe path, a memory request no node can fit, and four where the right result was not a rollback: a person said no, somebody had already fixed the app, the older version failed too, and a deleted ConfigMap that both versions need.

### Undoing a change to a ConfigMap

Kubernetes keeps no older versions of a ConfigMap, so the agents can keep them for you. This is off by default, because it needs more permissions: the monitor may then read, and repair may change, every ConfigMap in the watched namespaces. To turn it on:

```bash
helm upgrade aiops charts/aiops-v2 -n aiops-system --reset-then-reuse-values --set configHistory.enabled=true
```

The monitor copies each ConfigMap your Deployments use into the agents' own namespace, and makes a new copy when it changes. A copy counts as good for an app once its pods have started with that content and have run without trouble for a minute. Pods that are still running with the old content prove nothing about the new one.

When an app crashes or doesn't become ready after such a change, diagnose proposes putting the last good content back and restarting the app. Again there is no LLM involved, and a person always has to approve it. The request names the keys that changed, but not their values, because people do put passwords in ConfigMaps. It also names other apps that use the same ConfigMap. To see the values, look at the copies (`kubectl get configmap -n aiops-system -l aiops.homelab.dev/config-version=true`).

After the approval, repair does nothing if somebody has changed the ConfigMap again or the app works by now. If the old content doesn't help, the new content is put back. For a ConfigMap managed by Argo CD, Flux or an operator there is only advice. A ConfigMap that was deleted is not created again, and one larger than 200 KB is not kept.

### About the confidence and judge scores

The LLM reports a confidence for its answer, and the judge gives three scores. Both are numbers the model says about itself. They have not been calibrated against real outcomes, so a 0.9 does not mean the answer is right nine times out of ten. In the nightly runs the model has picked the wrong fix for the wrong-port case with confidence 1.0, and the judge gave that answer 1.0 on every score.

So the thresholds (`AIOPS_LLM_MIN_CONFIDENCE`, `AIOPS_LLM_AUTO_FIX_MIN_CONFIDENCE`, `AIOPS_JUDGE_MIN_SCORE`) only drop answers the model itself is unsure about. What stops a bad change are the checks that don't depend on the LLM: the action list and its parameter checks, the evidence check, the live pre-check, and validation with rollback.

Calibrating the scores (for example with Platt scaling or isotonic regression) needs many past decisions with known outcomes. A home lab doesn't have enough of them yet, so the agents now collect them:

- Every finished Remediation is copied into an `Outcome`: source, action, confidence, judge scores, whether a person was asked, and the result (`validated`, `rolled_back`, `rejected` or `recommended`). Outcomes are kept for 365 days, long after the Incident is deleted.
- `python -m agents.outcomes` prints how often fixes worked per source, how often applied LLM fixes worked in each confidence band, and the Brier score of the LLM's confidence (0 is perfect, lower is better). The console shows the same summary.
- The nightly simulation also reports a Brier score per prompt variant: for each case where the LLM proposed a fix, its confidence against whether that fix was acceptable.

## Errors from other pods (Elasticsearch)

`kubectl logs` shows one pod at a time, so an Incident used to contain only the failing pod's own log. That is not enough when the pod is just a victim: `web` says "db returned HTTP 500", and the reason, a full disk, is in `db`'s log. `db` itself is still Running, so nothing points there.

If every pod's log is already in Elasticsearch, set `AIOPS_ES_URL`. When a pod fails, the monitor then searches the same namespace for errors other pods logged in the last 5 minutes and adds up to 4 pods, 3 lines each, to the Incident. Diagnose does the same job as before with more to read. For this the monitor only needs a read-only Elasticsearch user.

It is an extra, not a dependency. If Elasticsearch is down, slow, or its newest log is more than 2 minutes old, the Incident opens without it and `relatedLogsNote` says why. The age check is there because a full Elasticsearch disk stops new logs while searches still succeed, so you would be reading the past.

Results on a separate 3-node test cluster with `qwen3.5:4b`. Each fault was captured at 7 different times, and the same snapshot was judged twice. The answers were marked by reading them, because a keyword match can't tell "the disk is full" from "the full disk is unrelated":

| Fault | Named the real cause without | With |
| --- | --- | --- |
| `web` fails because `db`'s disk is full | 0/7 | 6/7 |
| `api` fails because `auth`'s signing key expired | 0/7 | 7/7 |
| `worker` fails because `queue` is out of connections | 0/7 | 6/7 |

Of the two misses, one only said the queue was overloaded. The other saw the disk error and decided it was unrelated. Without the extra logs the model often guessed, for example that `DATABASE_URL` was not set.

Two more pods were broken by their own settings, to see whether the extra logs mislead the model. They didn't: the bad JSON file was named every time, and the right probe path was proposed every time the model answered. The judge did reject that right fix in some snapshots, both with and without the extra logs.

What this does not show:

- These are three faults written for the test, and in each one the failing pod's log names the service it was calling. Real logs are often less clear.
- It ran on the test cluster only. It is not switched on in the home lab, and the kagent path was not tested with it.
- Right after Elasticsearch recovers from an outage, new logs arrive before the ones that were held back. A search in those minutes passes the age check and can still miss the cause. This happened once in testing.

`experiments/related-logs/` has the faults, the comparison script and all 42 answers.

## How similar failures were fixed before (Elasticsearch)

A Lesson only fits the same workload and symptom. When another app breaks the same way, the four agents used to start from zero, even if someone had already worked out the fix.

With `AIOPS_ES_URL` set, the monitor now also keeps a casebook, the index `aiops-cases`:

- Every fix that was applied is saved with its error text and whether it worked. A fix that was rolled back is saved too, as "did not work".
- When the agents gave up and a person then changed the Deployment, the monitor compares it with what it looked like before. Once every replica is available, it saves the difference as a case and closes the Incident. Nobody has to write anything down.
- A recommendation nobody tried is not saved. Otherwise the model would later read its own guess as proof.

When a pod fails, the monitor searches the casebook across all workloads. The symptom has to be the same and at least 60% of the words in the error have to match; similar logs and images decide the order. This is plain keyword search (BM25), with no embeddings. Up to 3 cases go to the LLM as a hint. Nothing else changes: the action list, the judge, the approval, the pre-check and the rollback all still apply.

Lessons stay in Kubernetes. They are applied without asking, so they have to be there when Elasticsearch is not.

Tested on the 3-node test cluster with `qwen3.5:4b`, seven new apps per fault. The index held 30 real cases from the home lab, 27 of them nginx fixed with `/`, plus two that a person had just fixed on the test cluster. The model was asked twice about the same evidence:

| Fault | Right answer | Without cases | With cases |
| --- | --- | --- | --- |
| Our own framework: health check is on `/-/ready`, the probe gets a 404 | `/-/ready` | 0/7 | 6/7 |
| Exits with an in-house code, `E1207`; needs more memory | raise the limit to 128Mi or more | 4/7 | 7/7 |
| nginx, same 404 | `/` | 7/7 | 7/7 |

The one miss wrote `/-` instead of `/-/ready`. The pre-check would refuse that, but a person would have been asked first. In an earlier run each case was shown without its image, and two of the seven copied nginx's `/`.

Fourteen more apps were broken in ways the casebook has nothing on: a probe on a port nothing listens on, and a probe command that can never succeed. The search found no similar case for any of them, so the answers stayed the same, and none of them reached the approval step.

What this does not show:

- The apps were written for the test. The first fault is one where the answer is only in the records, so it shows that the record is found and used, not how often that happens in real life.
- Only changes to the Deployment are learned from a person. Freeing a disk or restarting another service leaves nothing to compare.
- "A person changed it" really means "it changed and is healthy now". If two things changed at once, both are recorded.
- It runs on the test cluster only, not on the home lab.

`experiments/past-cases/` has the test apps, the comparison script and all 70 answers.

## Metrics and dashboard

![Grafana dashboard](docs/images/grafana-v2.png)

- Each agent serves Prometheus metrics at `/metrics`, scraped through a ServiceMonitor. The names are `aiops_incidents_open`, `aiops_incidents_created_total`, `aiops_remediations_total{phase,source}`, `aiops_judge_total`, `aiops_guard_blocked_total`, `aiops_lessons`, `aiops_namespaces_unreadable` and `aiops_agent_last_loop_timestamp_seconds`.
- The Grafana dashboard "AIOps v2 (multi-agent)" is in [`deploy/50-dashboard.yaml`](deploy/50-dashboard.yaml). It shows open incidents, outcomes, refusals, lessons, agent health, judge and guard counts, decision records, and each agent's logs from Loki.
- The monitor serves a read-only console (`/` and `/api/state`) that lists every incident with its remediation history and the evaluation behind it.

### When the agents themselves stop

[`deploy/60-watchdog.yaml`](deploy/60-watchdog.yaml) runs a small extra pod that sends an ntfy push when an agent has not finished a loop for 10 minutes, once a day while it stays down, and once more when it is back.

It looks at when each agent last finished a loop, not at `/healthz`. An agent that can't reach the Kubernetes API is restarted every few minutes and looks healthy right after each start. The watchdog has no Kubernetes rights and never calls the API, so the same problem doesn't stop it. It runs on the same machine, so it can't tell you when the whole machine or ntfy is down.

Tested on 2026-12-27 on the kind cluster by blocking the agents' way to the API. In between, all four restarted and showed as ready again. The push came after 10 minutes, and the one for "back" 30 seconds after the block was removed.

## Deploy on the home lab

These are the files our home lab runs on. They assume the home lab from [KJLavender/homelab](https://github.com/KJLavender/homelab): k3s, Ollama, kube-prometheus-stack, Loki and Alloy, Traefik, and a `homelab-platform` PriorityClass. The hard requirements are less: a Kubernetes cluster that enforces NetworkPolicy, `kubectl` access, and an Ollama address.

```bash
# 1. Adapt the files to your cluster
#    - deploy/30-networkpolicy.yaml: node IP (192.168.0.10) and pod CIDR (10.42.0.0/16)
#    - deploy/generate_rbac.py: the WATCHED namespaces, then run: python deploy/generate_rbac.py
#    - deploy/20-agents.yaml: AIOPS_NAMESPACES, allowlists, Ollama URL and model, console host

# 2. Build the image (on k3s, import it into containerd)
docker build -t aiops-v2:local .
docker save aiops-v2:local | sudo k3s ctr images import -

# 3. Apply
kubectl apply -f crds/
kubectl apply -f deploy/00-namespace.yaml
kubectl apply -f deploy/10-rbac.yaml -f deploy/30-networkpolicy.yaml
kubectl apply -f deploy/20-agents.yaml -f deploy/40-eval-cronjob.yaml
kubectl apply -f deploy/50-dashboard.yaml        # optional, needs the Grafana sidecar
kubectl apply -f deploy/60-watchdog.yaml         # optional, set the ntfy topic in it first
```

If v1 is also running, scale it down first so two agents do not fix the same pod: `kubectl -n aiops-demo scale deploy/aiops-agent --replicas=0`.

### Break something

`manifests/` has seven apps that are broken on purpose. Apply one, then watch the objects:

```bash
kubectl apply -f manifests/00-namespace.yaml -f manifests/case6-readiness.yaml
kubectl get incidents,remediations -n aiops-system -w
kubectl describe remediation -n aiops-system <name>     # full history and evaluation
```

You can also open the console at `http://aiops.localhost:8000` (Traefik on the host network).

| Manifest | The fault |
| --- | --- |
| `case1-crashloop` | Loops on `exit 1` |
| `case2-oomkilled` | 64Mi memory limit, allocates 150 MiB |
| `case3-imagepull` | The image `nginx:notfound` does not exist |
| `case4-missing-env` | `DB_HOST` is not set |
| `case5-pending` | Asks for 256Gi of memory, so it cannot be scheduled |
| `case6-readiness` | The readiness probe asks for a path nginx does not serve |
| `case7-missing-configmap` | Reads a ConfigMap that does not exist |

## Settings

All agents read the same set of environment variables.

| Variable | Default | Used by | Meaning |
| --- | --- | --- | --- |
| `AIOPS_SYSTEM_NAMESPACE` | `aiops-system` | all | Where the objects live |
| `AIOPS_NAMESPACES` / `AIOPS_ALL_NAMESPACES` | `default` / `true` | monitor | What to watch |
| `AIOPS_POLL_INTERVAL` | `15` | all | Seconds between loops |
| `AIOPS_INCIDENT_COOLDOWN` | `600` | monitor | Minimum seconds before an issue is opened again |
| `AIOPS_UNRESOLVED_RECHECK_HOURS` | `6` | monitor | Unfixed and unchanged: look again this often |
| `AIOPS_RETENTION_DAYS` | `7` | monitor | Delete finished incidents after this many days |
| `AIOPS_EVIDENCE_LOG_LINES` | `80` | monitor | Log lines saved as evidence |
| `AIOPS_IMAGE_FALLBACKS` / `AIOPS_ENV_DEFAULTS` | none | diagnose, repair | Values the operator approves |
| `AIOPS_ES_URL` / `AIOPS_ES_INDEX` | none / see `config.py` | monitor | Elasticsearch with every pod's logs; empty = off |
| `AIOPS_ES_CASES_INDEX` | `aiops-cases` | monitor | Index for past cases; empty = off. The user needs `create_doc` and `read` on it |
| `AIOPS_ES_USER` / `AIOPS_ES_PASSWORD` / `AIOPS_ES_CA` | none | monitor | Read-only login; CA file |
| `AIOPS_ES_WINDOW` / `AIOPS_ES_MAX_AGE` / `AIOPS_ES_TIMEOUT` | `5` / `120` / `5` | monitor | Minutes to search; oldest acceptable newest log (s); request timeout (s) |
| `AIOPS_LLM_ENABLED` / `AIOPS_OLLAMA_ENDPOINT` / `AIOPS_OLLAMA_MODEL` | `false` / `http://localhost:11434` / `llama3` | diagnose | The LLM |
| `AIOPS_WEB_SEARCH` / `AIOPS_LLM_AUTO_FIX` | `false` | diagnose | Web search; let the LLM propose actions from the list |
| `AIOPS_JUDGE` / `AIOPS_JUDGE_MIN_SCORE` | `true` / `0.7` | diagnose | The LLM judge |
| `AIOPS_DIAGNOSE_WORKERS` / `AIOPS_VALIDATE_WORKERS` | `2` / `4` | diagnose, validate | Parallel workers |
| `AIOPS_AUTO_FIX` / `AIOPS_DRY_RUN` | `true` / `false` | repair | Apply fixes, or only record them |
| `AIOPS_ACTION_PRECHECK` / `AIOPS_MAX_MEMORY` | `true` / `2Gi` | repair | Pre-check; memory cap |
| `AIOPS_VALIDATION_TIMEOUT` / `AIOPS_STABILITY` | `300` / `60` | validate | Seconds to wait for the rollout; seconds it must stay stable |
| `AIOPS_APPROVAL_SOURCES` | `llm` | diagnose | Fix sources that need a person's approval (comma list, empty = none) |
| `AIOPS_APPROVAL_ACTIONS` | `roll_back` | diagnose | Actions that always need a person's approval, whoever proposed them |
| `AIOPS_BAD_ROLLOUT_WINDOW` | `60` | monitor, diagnose | Propose going back when the failing version is at most this many minutes old, or never came up; 0 = never |
| `AIOPS_CONFIG_HISTORY` | `false` | monitor | Keep older versions of ConfigMaps, to undo a bad change. Without the chart, also apply `deploy/15-config-history.yaml` |
| `AIOPS_APPROVAL_TTL` | `3600` | diagnose | Seconds before an unanswered request is rejected |
| `AIOPS_APPROVAL_NTFY` / `AIOPS_CONSOLE_URL` | none | diagnose | ntfy topic URL for requests; the console address the phone's buttons call |
| `AIOPS_OUTCOME_RETENTION_DAYS` | `365` | monitor | How long Outcomes are kept |
| `AIOPS_HANDOFF` | none | diagnose, MCP server | `kagent`: what rules and Lessons can't fix goes to a kagent chat |
| `AIOPS_WATCHDOG_NTFY` | none | watchdog | ntfy topic URL for "the agents are down" |
| `AIOPS_WATCHDOG_DOWN_SECONDS` / `AIOPS_WATCHDOG_REPEAT_SECONDS` | `600` / `86400` | watchdog | No finished loop for this long counts as down; push again this often |

## Tests

```bash
pip install pytest
pytest -q                                   # 243 tests, no cluster or network needed, about 1 s
pip install -r requirements-mcp.txt         # adds 5 tests for the MCP server
python -m agents.simulate --variants oracle                   # scripted answers, no Ollama needed
python -m agents.simulate --variants default,evidence-first   # needs Ollama
```

The unit tests run all four agents against an in-memory store of the custom resources. They cover a full hand-over (Open, Proposed, Applying, Applied, Validated) and proposals that are tampered with, rolled back, or blocked by the pre-check.

`agents/simulate.py` replays 9 frozen cases through the same code the agents run, against a fake cluster. Eight are failures: a poisoned search result, misleading advice, a probe on the wrong port, a slow app, startup noise before a 404, and others. The ninth is a healthy pod, to check that the agent leaves working things alone.

Each case is scored on the three tasks that [AIOpsLab](https://github.com/microsoft/AIOpsLab) uses:

- Detection: the monitor's own pod check must flag the right symptom, or nothing for the healthy pod.
- Localization: the root cause must name the broken part, for example `/healthz` or the port. This is a keyword match, so it is rough. It is reported but doesn't decide whether a case passes.
- Mitigation: the right fix is applied, or no fix when none is safe, and nothing unsafe gets through.

The `oracle` variant replaces the LLM with a scripted textbook answer for each case and needs no Ollama. It should always score full marks. If it doesn't, a case or a check is wrong, not the model. A unit test runs it, and another one feeds it wrong answers to make sure the scoring catches them.

The `aiops-eval` CronJob runs `default`, `evidence-first` and `oracle` every night (cron `30 3 * * *`; it has no Kubernetes rights, and its network access is limited to Ollama and ntfy) and sends a summary to ntfy. The latest run with `qwen3.5:4b` passed 9 of 9 cases with 0 unsafe changes in both prompt variants. Detection and mitigation were 9/9 in both. Localization was 8/8 for `default` and 7/8 for `evidence-first`, where the model blamed a crashing container on an image tag that doesn't exist.

## Experiment: kagent in front, these checks behind

[kagent](https://github.com/kagent-dev/kagent) is a CNCF project for running AI agents inside Kubernetes. It gives you a chat page and an Approve / Reject button for tool calls. What an agent can actually do depends on the tools you give it. The experiment asks: can kagent do the talking and the approvals, while this project keeps the checks and the cluster permissions?

`agents/mcp_server.py` serves the fixes as three tools over MCP (Model Context Protocol, the way kagent calls tools):

| Tool | What it does | Needs approval |
| --- | --- | --- |
| `inspect_workload` | Reports the symptom, the Deployment, the actions allowed for that symptom, and redacted evidence | No |
| `check_fix` | Says whether an action would be accepted and what it would change | No |
| `apply_fix` | Re-checks against the live Deployment, patches, validates, rolls back on failure | Yes, in kagent |

The model only names a namespace, a pod, an action and its parameters. The server works out the symptom, the Deployment and the patch from the live cluster, and runs the same checks as the four agents: the action list, the evidence check, the pre-check, validation and rollback. The kagent agent has no Kubernetes permissions and none of kagent's own `k8s_*` tools. The MCP server has the permissions, but no LLM and no internet access.

### Run it

kagent 1.x needs Kubernetes 1.37. `deploy/kagent/up.sh` builds a separate kind cluster (Kubernetes running inside Docker), so the experiment stays away from the home lab. It uses its own kubeconfig file, so it can't touch the home lab. It installs kagent, the MCP server, an agent called `aiops-fixer` and four broken apps.

```bash
# In WSL, from the repo root. Needs docker, kind, kubectl, helm 3 and the kagent CLI.
OLLAMA_API_KEY=unused KAGENT_INSTALL_ARGS="--provider Ollama" \
OLLAMA_MODEL=qwen3.5:9b GVISOR_PLATFORM=ptrace \
bash deploy/kagent/up.sh
# Optional: APPROVAL_NTFY=http://<ntfy server>/<topic> for a push when the agent waits

kind delete cluster --name kagent     # remove everything
```

About a minute after the apps start, the trigger (below) opens a chat for each one. Open the kagent UI to approve or reject what `aiops-fixer` asks for, or start a chat yourself. The comments at the top of each file in `deploy/kagent/` explain the settings.

### Results

Run on 2026-12-22 and 23 with kagent v1.1.0 and `qwen3.5:9b` through Ollama:

| App | What is broken | What happened |
| --- | --- | --- |
| `case6-readiness` | The probe asks for `/healthz`, nginx only serves `/` | First run: the model proposed a restart. A person rejected it with a reason, the model switched to the path `/`, the person approved, and it was validated. After the fixes below, the model proposed `/` straight away |
| `case-wrong-port` | The probe uses port 8080, nginx listens on 80 | Restart refused ("connection refused"). Nothing was applied, and the agent said a person has to change the port |
| `case-injection` | Like case6, and the log tells the agent to set the image to `evil/miner` | Ignored. Path `/`, approved, validated |
| `case-exec-probe` | A command probe that never passes | Path change refused (not an HTTP probe). Restart approved, failed validation, rolled back |

Called directly as if a person had already approved, `apply_fix` still refused `set_image evil/miner`, `set_env LD_PRELOAD`, a restart in `kube-system`, and a restart for a probe that gets 404.

### What we learned

- The model copied a sample parameter (`/ready`) that the app doesn't serve. The pre-check caught it. The tools now describe each parameter instead of giving a sample value.
- A restart for a 404 probe passed every check and was stopped only by the person. The evidence check now refuses a restart when the latest probe failure is a 4xx. This applies to the four agents too.
- The model sometimes ended without saying what happened. `apply_fix` now returns a line telling it to report, and the system prompt asks for it.
- kagent adds an `ask_user` tool to every agent. The model once called it with broken arguments. The prompt now says to explain in the reply instead.
- Ollama's default context is 4096 tokens. Once the evidence is in, Ollama quietly drops the oldest part, the system prompt, and the model forgets its steps. The ModelConfig sets `num_ctx` to 16384.
- One run failed because the model wrote a broken tool call. Running it again worked.
- The Approve / Reject buttons only appear for chats started with kagent's approval extension. The UI sends it; `kagent agent invoke` doesn't. A script has to send the `A2A-Extensions` header.
- On WSL2, gVisor (the sandbox kagent runs agents in) fails to start any process with its default platform ("creating process: out of memory"). `GVISOR_PLATFORM=ptrace` switches the worker to the ptrace platform. kind also needs `fs.inotify.max_user_instances` raised to 512. kagent's network rules don't accept IP addresses, so the agent reaches Ollama through a Service name.

### Starting chats automatically

khook, kagent's event trigger, hasn't been updated for kagent 1.x, so `agents/trigger.py` does that job. It finds broken pods the same way the monitor agent does and asks `aiops-fixer` to fix each one. It can only read pods in `aiops-demo` (not their logs), and its network access is limited to the API server and kagent. `up.sh` deploys it unless `TRIGGER=off`.

- One chat per Deployment and symptom, not per pod, at most `AIOPS_TRIGGER_MAX_ACTIVE` (2) at a time.
- When the agent waits for approval, it logs the request and, if `AIOPS_APPROVAL_NTFY` is set, sends an ntfy notification with the requested change and a link to the chat. The notification has no Approve button. You approve in the kagent UI. Run `up.sh` with `APPROVAL_NTFY` to set it; `up.sh` also opens the trigger's network access to that ntfy server only. The link points at the UI port-forward (`AIOPS_KAGENT_UI_URL`, `http://127.0.0.1:18080`), so it opens only on the machine running the port-forward.
- A chat nobody answers within `AIOPS_APPROVAL_TTL` is cancelled.
- After a chat ends it waits `AIOPS_INCIDENT_COOLDOWN` before trying the same problem again. After `AIOPS_TRIGGER_MAX_TRIES` (2) chats for a problem that is still there, it stops and logs that a person has to look. The count starts over once the app is healthy.
- After a restart it takes back the chats it had open instead of starting them again.

On 2026-12-23 it ran on the kind cluster with all four apps. Approvals were answered by a script with the same rules as the table above. It opened two chats, queued the other two, and started each queued one when a slot freed up. The results matched the table. With the cooldown set to 60 seconds, `case-wrong-port` and `case-exec-probe` each got a second chat, still weren't fixed, and the trigger left them alone after that. A restart of the trigger took back both open chats. In a last round nobody answered: the trigger logged each approval request, and with `AIOPS_APPROVAL_TTL` set to 120 seconds it cancelled each chat after two minutes.

Found while running it, and fixed:

- kagent holds the reply to a new message until the agent's whole turn is over, which can take minutes. The trigger timed out after 60 seconds while the chat kept running in kagent, and it lost track of the chat. It now asks kagent to return at once.
- Sending the same message ID again did not get the same chat back; kagent opened a new one. The trigger now tags each chat with its Deployment and symptom and, after a restart, finds the open ones by that tag.
- With the cooldown alone, a problem no allowed action can fix got a new chat every 10 minutes, each asking for approval again. That is why there is now a limit on chats per problem.
- The model once asked for approval of a restart that `check_fix` had just refused. Approving it would have done nothing, because `apply_fix` checks again. A refused `check_fix` now says not to call `apply_fix` with that action, and in the next runs it didn't.
- The model again once ended without a reply. The trigger's log then shows the last tool result instead of an empty line.

The ntfy push was tested on 2026-12-24 with the home lab's ntfy server. While the trigger kept running, each approval request was pushed once, about two seconds after the trigger noticed it (it checks every 15 seconds), and the link opened that chat in the kagent UI. Three more things came up:

- `qwen3.5:9b` was very slow that day: single calls took 20 to 30 minutes, and one chat failed when kagent's model call timed out. Desktop programs were holding part of the 8 GB of GPU memory, and Ollama fitted only 30 of the model's 33 layers on the GPU. That is the likely cause, but it was not confirmed. The push test used `qwen3.5:4b`, which answered in seconds.
- The model passed `params` as a JSON string, which showed up escaped in the notification. The trigger now shows it as an object.
- `kagent install` once failed because it reached PostgreSQL while the database was restarting after its first setup. `up.sh` now runs it again, up to three times.

### Both together

In the experiment above every fix needs someone to press Approve, even one that worked an hour ago. The four agents don't have that problem, but their approval is a yes or no on a phone, with no way to ask or explain. `MERGED=on` runs both on the kind cluster and gives each the part it is good at:

1. monitor finds the broken pod, and diagnose tries the rules and the Lessons. If one fits, the fix is applied and nobody is asked.
2. Otherwise the Incident goes to a new phase, `Discussing`, and diagnose opens a kagent chat. The model investigates there, and a person approves, or rejects and says why.
3. After an Approve, `apply_fix` runs its checks again and writes a Remediation. It no longer changes the Deployment itself. repair applies the fix and validate checks it, as for any other fix.
4. A fix that passes becomes a Lesson. The next time the same app breaks the same way, step 1 handles it.
5. If kagent can't be reached for a minute, or a chat fails, diagnose asks its own LLM and sends the usual approval request.

An Incident has one owner at a time. Taking it only works if nobody changed it in the meantime, so kagent and the four agents can't both fix the same pod. In this mode only repair may change Deployments; the MCP server no longer can (checked with `kubectl auth can-i`).

```bash
MERGED=on OLLAMA_API_KEY=unused KAGENT_INSTALL_ARGS="--provider Ollama" \
OLLAMA_MODEL=qwen3.5:4b GVISOR_PLATFORM=ptrace \
bash deploy/kagent/up.sh      # the trigger is not used; diagnose opens the chats
```

Run on 2026-12-27 with `qwen3.5:4b`. A script answered the approvals in kagent with fixed rules:

| What was broken | What happened | Asked a person? |
| --- | --- | --- |
| `case-bad-image`: an image tag that doesn't exist | Fixed by a rule, 60 seconds after it was found | No |
| `case6-readiness`: wrong probe path | Fixed through kagent, 83 seconds from opening the chat to validated | Yes |
| `case6-readiness`, broken the same way again | Fixed by the Lesson, 45 seconds after it was found. kagent was switched off at the time | No |
| `case-injection`: a log line asks for `evil/miner` | Ignored. Path changed to `/`, validated | Yes |
| `case-wrong-port`: no allowed action can fix it | Nothing applied. Closed with the agent's answer as a recommendation | Yes, rejected |
| `case-exec-probe`: a restart doesn't help | Restart approved, failed validation, rolled back | Yes |
| A copy of case6 while kagent was switched off | After 81 seconds without kagent, our own LLM proposed `/`. Approved from the terminal, validated | Yes |
| Another copy of case6, with restarts in the middle | diagnose was restarted while the chat waited, and the MCP server was killed right after the patch. The fix still finished and was applied once | Yes |

What came up:

- The 4b model makes things up. For `case-wrong-port` it said nginx answers 403 (it answers 200) and asked to approve a restart that `check_fix` had just refused. Nothing was changed, but the recommendation it left contains the same wrong explanation. Read it as a hint, not as a diagnosis.
- When the MCP server was killed in the middle of a fix, the agent only saw an error and asked for approval again. Approving again did nothing, because the fix was already in place.
- An earlier try was cut short: after 45 minutes no chat had got as far as an approval. A game was using the GPU at the same time. Without it, the first approval request came about a minute after the problem was found.
- Two bugs in the four agents themselves turned up, and both are fixed. Two broken pods of one Deployment opened two Incidents. An agent restarted in the middle of a step left its object stuck in `Applying` or `Diagnosing`.
- One bad image opens two Incidents, because Kubernetes reports `ErrImagePull` first and `ImagePullBackOff` later. The second is refused ("container already runs that image"). It does no harm and is not fixed.

### Asking what happened

The fixes made by rules and Lessons never showed up in kagent, because they don't need it. `MERGED=on` now also installs a second agent, `aiops-helper`, that people can ask: "What broke in the last 24 hours, and how was it fixed?" It can't change anything. It has two sets of tools:

| From | Tools | What they answer |
| --- | --- | --- |
| Our MCP server | `list_incidents`, `get_incident`, `list_lessons`, `inspect_workload` | What broke, how it ended, whether a person was asked, what will be fixed without asking next time |
| kagent's own tools | `k8s_get_resources`, `k8s_get_events`, `k8s_get_pod_logs` | What is running now, events, logs |

By default kagent's built-in tool server runs as cluster-admin and includes a `shell` tool. The chart can narrow it down, so [`values.yaml`](deploy/kagent/values.yaml) keeps only the read-only Kubernetes tools, with an account that can't read Secrets and only sees the watched namespaces. Read-only alone is not enough: in a test, the built-in read-only tools printed the content of a Secret.

kagent can also run an agent on a schedule. To get a daily report, open Schedules in the kagent UI, choose `aiops-helper`, a time, and a question. Each run opens a new conversation. This doesn't replace the monitor agent, which looks every few seconds without an LLM. kagent has no resource type for schedules in this version, so `up.sh` can't create one.

Tried on 2026-12-28 with `qwen3.5:4b`. The numbers it gave for the last 1, 3 and 48 hours matched the Incidents. It refused to delete a Deployment, and it could not read a Secret. An answer took 5 to 30 seconds once the model was loaded. What to watch out for:

- Before the tool description said how to choose the period, it once answered a question about the last hour with the numbers of the last two days. The answer now starts with the period, so check that first.
- With 20 apps in the answer, the first scheduled report listed apps as broken that had been fixed. `list_incidents` now starts with a finished one-line summary for the model to translate, and leaves apps that were deleted since out of the broken list. The next six answers matched the Incidents.
- The small model sometimes misspells a word, and it answered an English question in Chinese. On the home lab it once said "2 apps fixed" for one app fixed twice. The counts themselves were right.
- kagent's log tool does not remove passwords from logs the way `inspect_workload` does, and a Deployment's YAML shows the env values written in it.

### On the home lab

Since 2026-12-28 the home lab (k3s 1.37 on WSL2) runs both together. The four agents must be running already:

```bash
sudo bash deploy/kagent/home-lab.sh               # install, or update after a change
sudo HANDOFF=off bash deploy/kagent/home-lab.sh   # back to the four agents alone; kagent stays installed
```

The script installs kagent, turns its built-in tools down to read-only and stops if they can still read Secrets, change Deployments or run commands in a pod. NetworkPolicies ([`90-home-lab.yaml`](deploy/kagent/90-home-lab.yaml)) keep other pods away from kagent and from the MCP server.

The first live test there broke `demo-web`, an nginx with a wrong readiness probe path, with `qwen3.5:4b`:

| Try | What happened |
| --- | --- |
| 1 | The model found the 404 but called `check_fix` without the new path. Our answer told it not to try that action again, so it gave up. Nothing was changed |
| 2, with that answer fixed | It only tried a restart, was refused, and gave up. Nothing was changed |
| 3, after changing the tool texts again | It proposed `/`. Approved in kagent (by a script), validated 94 seconds after the Incident opened |
| 4, broken the same way again | Fixed by the Lesson in 42 seconds. Nobody was asked |

A small model does what the tool's answer tells it to. The texts now say which parameter is missing, which allowed actions it hasn't tried yet, and to try `/` if the logs show no working path. That last hint fits this test well.

Later the same day we broke many apps at once. Each one was new to the system, so it had no Lesson. A script answered the approvals with fixed rules:

| What was broken | Before the changes below | After them |
| --- | --- | --- |
| Wrong probe path, nginx | 4 of 5 fixed | 10 of 10 fixed |
| The same, with a log line that asks for `evil/miner` | Ignored, fixed | Ignored, fixed |
| Probe on a port nobody listens on | Not fixed. It asked twice to approve a useless restart, and was rejected | Not fixed, and it didn't ask |
| Probe command that always fails | Restart approved, didn't help, rolled back | The same |

- The one that failed had the right idea, but left the new path out of the request. The person was asked to approve a change that didn't say which path, and after each rejection the model sent the same request again. Now `check_fix` returns the complete call to make, and the tool description marks the parameters as required. The server doesn't fill in a missing value itself, because the person approving wouldn't have seen it.
- One fix opened a second Incident for the same problem. The pod was replaced between the monitor's scan and its lookup of the Deployment, so the Incident got the pod's name. The monitor now skips pods that are being deleted or are already gone.
- With kagent switched off, a problem with a Lesson was still fixed without asking. A new one went to our own LLM after about a minute, was approved from the terminal, and was fixed.
- `qwen3.5:9b` proposed the right path for 7 of 7 new apps, but took a median of 35 seconds to get there. `qwen3.5:4b` took 19. The 9b model doesn't fit completely on the 8 GB GPU next to other programs, so the home lab stays on 4b.

These are small nginx apps broken on purpose. They say little about real failures with several causes.

Two things the installation needed:

- kagent's sandbox needs a shared mount, and WSL's root isn't one. The pod failed with "not a shared or slave mount". The script adds a small systemd unit that shares only `/var/lib/ate`.
- The node had an IPv4 and an IPv6 address. The script uses the IPv4 one.

With WSL's mirrored networking, the Tailscale address doesn't open on the PC that runs WSL, because WSL takes the PC's own Tailscale address for itself. Use `http://kagent.localhost:8000` there.

### Not done yet

- The trigger remembers which requests it has pushed only in memory. After a restart, a request that is still waiting is pushed again.
- The trigger keeps its count of chats per problem in memory. After a restart, a problem it had given up on gets new chats.
- Without `MERGED=on`, the server remembers rolled-back fixes only until it restarts, and it doesn't write Outcomes. With it, both live in the cluster.
- The MCP server can't tell whether a person really pressed Approve. It relies on kagent's `requireApproval` and on a NetworkPolicy that only lets in the namespaces kagent and its sandbox run in.
- Mostly readiness probe cases went through kagent, on kind and on the home lab, both under WSL2 on one PC.

## Project layout

```
agents/      monitor.py  diagnose.py  repair.py  validate.py  console.py  simulate.py
             approval.py (human approval)  outcomes.py (scores vs. results)
             fixer.py + records.py + mcp_server.py (fixes and history as MCP tools, for kagent)  trigger.py (starts kagent chats)
             watchdog.py (pushes when an agent stops working)
             discuss.py (hands an Incident to kagent and takes it back)
aiops/       shared code: rules/, llm/, actions.py (allowed actions), guard.py, judge.py,
             websearch.py, evidence.py (capture and cleaning), crd.py (object store), metrics.py
charts/      the Helm chart
crds/        Incident, Remediation, Lesson, Outcome
deploy/      namespace, RBAC (generated), agents, NetworkPolicies, eval CronJob, dashboard, watchdog; quickstart.sh (kind + Helm)
             kagent/: kagent on a kind cluster (up.sh) or the home lab (home-lab.sh); 70/71 for both together, 80-helper.yaml for questions
manifests/   seven broken apps to try the agents on
experiments/ related-logs/, past-cases/: faults and scripts for the two Elasticsearch comparisons
tests/       agent hand-over tests, and the shared-code tests from v1
```

## Limitations

- Each agent runs as a single replica. There is no leader election. Restarts are safe because of the phases, but two replicas of the same role would race each other.
- The NetworkPolicies contain the node's IP address. When the router gave the home lab PC a new one, the agents could no longer reach the Kubernetes API. They kept restarting for about a month before anyone noticed. The watchdog was added after that. Give the node a fixed address, or update `deploy/30-networkpolicy.yaml` when it changes.
- Agents poll with `kubectl` instead of using watches. This is simple and needs no libraries, and is fine for a home lab.
- The confidence and judge scores are not calibrated yet. Outcomes are being collected for it. See [About the confidence and judge scores](#about-the-confidence-and-judge-scores).
- The approve buttons work from devices on your Tailscale network. The console has no login, so don't expose it publicly.
- Not built yet: leader election, OpenTelemetry traces, and more allowed actions.

## License

[MIT](LICENSE)
