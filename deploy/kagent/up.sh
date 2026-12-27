#!/usr/bin/env bash
# Bring up the kagent experiment on a throwaway kind cluster.
#
#   bash deploy/kagent/up.sh     (run from the repo root, in WSL)
#
# Ollama runs on the host and must listen on 0.0.0.0:11434; the cluster reaches
# it through the kind network gateway (35-ollama-service.yaml).
#
# Needs: docker, kind >= 0.32, kubectl, helm 3, the kagent CLI (>= 1.1).
# Everything runs against its own kubeconfig file, never ~/.kube/config, so
# the home lab cluster can't be touched by mistake.
#
# On WSL2 also set GVISOR_PLATFORM=ptrace (see wsl-ptrace/Dockerfile).
# TRIGGER=off skips agents/trigger.py (60-trigger.yaml), which opens a chat
# for each broken app by itself. APPROVAL_NTFY=http://<ntfy server>/<topic>
# makes it push a link to the chat when the agent waits for approval.
# MERGED=on runs the four agents too (70-merged.yaml): rules and Lessons fix what
# they can, kagent gets the rest, and the trigger is not used.
#
# Tear down:  kind delete cluster --name kagent
set -euo pipefail

CLUSTER="${CLUSTER:-kagent}"
# kagent egress accepts DNS names only, so this is a Service name, not an IP.
OLLAMA_HOST="${OLLAMA_HOST:-http://ollama.ollama.svc.cluster.local:11434}"
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3.5:4b}"
export KUBECONFIG="${KUBECONFIG_KAGENT:-$HOME/.kube/kind-$CLUSTER.yaml}"
HERE="deploy/kagent"

[ -f "$HERE/up.sh" ] || { echo "run from the repo root" >&2; exit 1; }
for bin in docker kind kubectl helm kagent; do
  command -v "$bin" >/dev/null || { echo "missing: $bin" >&2; exit 1; }
done

[ "${MERGED:-}" = "on" ] && TRIGGER=off

step() { printf '\n== %s\n' "$*"; }

# Push a link when the agent waits for approval. The sender's egress is closed,
# so open it to the ntfy server's address (as resolved now) only.
allow_ntfy() {   # allow_ntfy <deployment that sends the notifications>
  [ -n "${APPROVAL_NTFY:-}" ] || return 0
  local host port ip
  host="$(sed -E 's#^[a-z]+://([^/:]+).*#\1#' <<<"$APPROVAL_NTFY")"
  port="$(sed -nE 's#^[a-z]+://[^/:]+:([0-9]+).*#\1#p' <<<"$APPROVAL_NTFY")"
  [ -n "$port" ] || { [[ "$APPROVAL_NTFY" == https://* ]] && port=443 || port=80; }
  ip="$(getent ahostsv4 "$host" | awk 'NR==1 {print $1}')"
  [ -n "$ip" ] || { echo "cannot resolve $host" >&2; exit 1; }
  echo "ntfy: $APPROVAL_NTFY ($ip:$port)"
  kubectl -n aiops-system set env "deploy/$1" AIOPS_APPROVAL_NTFY="$APPROVAL_NTFY" >/dev/null
  kubectl apply -f - <<EOF
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: $1-ntfy
  namespace: aiops-system
spec:
  podSelector:
    matchLabels: {app: $1}
  policyTypes: [Egress]
  egress:
    - to:
        - ipBlock: {cidr: $ip/32}
      ports:
        - {protocol: TCP, port: $port}
EOF
}

step "kind cluster $CLUSTER (Kubernetes 1.37, kubeconfig $KUBECONFIG)"
if ! kind get clusters | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER" --image kindest/node:v1.37.0 --kubeconfig "$KUBECONFIG"
fi
[ "$(kubectl config current-context)" = "kind-$CLUSTER" ] || { echo "unexpected context" >&2; exit 1; }
kubectl api-resources --api-group=certificates.k8s.io | grep -q podcertificaterequests \
  || { echo "cluster lacks PodCertificateRequest; kagent 1.x needs Kubernetes 1.37+" >&2; exit 1; }

step "kagent"
# Defaults to OpenAI and reads OPENAI_API_KEY. Our agent brings its own
# ModelConfig (local Ollama), so the default one is never used: run with
# KAGENT_INSTALL_ARGS="--provider Ollama" OLLAMA_API_KEY=unused.
# Its final check port-forwards localhost:8083 and fails if that port is taken
# (on Windows with WSL mirrored networking, HTTP.sys may hold it). The install
# itself is done by then, so success is judged by the cluster, not the exit code.
# It can also fail early when it reaches PostgreSQL during the restart that
# follows initdb ("the database system is shutting down"); running it again works.
for try in 1 2 3; do
  kubectl -n kagent get harness kagent-default >/dev/null 2>&1 && break
  [ "$try" = 1 ] || { echo "kagent not ready; installing again in 20s"; sleep 20; }
  # shellcheck disable=SC2086
  kagent install ${KAGENT_INSTALL_ARGS:-} || echo "kagent install exited non-zero; checking the cluster"
done
kubectl -n kagent get harness kagent-default

if [ "${GVISOR_PLATFORM:-}" = "ptrace" ]; then
  # WSL2: gVisor's default systrap platform can't start processes there; see
  # wsl-ptrace/Dockerfile. Swap the worker image for one that runs with ptrace.
  step "gVisor worker on the ptrace platform"
  WORKER_IMAGE="$(kubectl -n kagent get workerpool kagent-default -o jsonpath='{.spec.workerImage}')"
  case "$WORKER_IMAGE" in
    *-ptrace:*) echo "already using $WORKER_IMAGE" ;;
    *)
      PTRACE_IMAGE="ateworker-gvisor-ptrace:${WORKER_IMAGE##*:}"
      docker build -q --build-arg "WORKER_IMAGE=$WORKER_IMAGE" -t "$PTRACE_IMAGE" "$HERE/wsl-ptrace"
      kind load docker-image "$PTRACE_IMAGE" --name "$CLUSTER"
      WORKER_IMAGE="$PTRACE_IMAGE"
      ;;
  esac
fi

step "kagent settings: read-only built-in tools, no example agents"
helm upgrade kagent oci://ghcr.io/kagent-dev/kagent/helm/kagent -n kagent --reuse-values \
  --version "$(helm -n kagent list -f '^kagent$' -o json | sed -E 's/.*"chart":"kagent-([^"]+)".*/\1/')" \
  -f "$HERE/values.yaml" --set "kagent-tools.rbac.namespaces={kagent,aiops-demo}" \
  ${WORKER_IMAGE:+--set "substrateWorkerPool.workerImage=$WORKER_IMAGE"} --wait --timeout 4m >/dev/null

step "MCP server image"
docker build -f Dockerfile.mcp -t aiops-mcp:local .
kind load docker-image aiops-mcp:local --name "$CLUSTER"

step "MCP server"
ipv4() { docker network inspect kind --format "{{range .IPAM.Config}}{{.$1}} {{end}}" \
  | tr ' ' '\n' | grep -m1 -E '^[0-9]+\.'; }
KIND_SUBNET="$(ipv4 Subnet)"
KIND_GATEWAY="$(ipv4 Gateway)"
echo "kind node network: $KIND_SUBNET, gateway $KIND_GATEWAY"
kubectl apply -f "$HERE/00-namespaces.yaml" -f "$HERE/10-mcp-rbac.yaml" -f "$HERE/20-mcp-server.yaml"
sed -e "s#\${KIND_SUBNET}#$KIND_SUBNET#" "$HERE/30-networkpolicy.yaml" | kubectl apply -f -
# With MERGED=on apply_fix goes through repair; the trailing dash removes the setting.
if [ "${MERGED:-}" = "on" ]; then HANDOFF="AIOPS_HANDOFF=kagent"; else HANDOFF="AIOPS_HANDOFF-"; fi
kubectl -n aiops-system set env deploy/aiops-mcp "$HANDOFF" >/dev/null
kubectl -n aiops-system rollout restart deploy/aiops-mcp >/dev/null   # pick up a rebuilt image
kubectl -n aiops-system rollout status deploy/aiops-mcp --timeout=120s

step "Ollama Service -> $KIND_GATEWAY:11434"
sed -e "s#\${KIND_GATEWAY}#$KIND_GATEWAY#" "$HERE/35-ollama-service.yaml" | kubectl apply -f -

step "kagent agent (model $OLLAMA_MODEL at $OLLAMA_HOST)"
sed -e "s#\${OLLAMA_HOST}#$OLLAMA_HOST#" -e "s#\${OLLAMA_MODEL}#$OLLAMA_MODEL#" \
  -e "s#\${WATCHED}#aiops-demo#" "$HERE/40-kagent-agent.yaml" | kubectl apply -f -

AGENTS="deploy/aiops-monitor deploy/aiops-diagnose deploy/aiops-repair deploy/aiops-validate"
if [ "${MERGED:-}" = "on" ]; then
  step "the four agents, with kagent for what rules can't fix"
  kubectl -n aiops-system delete deploy/aiops-trigger --ignore-not-found   # diagnose opens the chats
  kubectl apply -f crds/
  python3 deploy/generate_rbac.py aiops-demo | kubectl apply -f -
  sed -e "s#\${KIND_SUBNET}#$KIND_SUBNET#" -e "s#\${OLLAMA_HOST}#$OLLAMA_HOST#" \
    -e "s#\${OLLAMA_MODEL}#$OLLAMA_MODEL#" "$HERE/70-merged.yaml" | kubectl apply -f -
  allow_ntfy aiops-diagnose
  kubectl apply -f "$HERE/71-merged-mcp-rbac.yaml"
  # aiops-helper: answers questions, changes nothing
  sed -e "s#\${WATCHED}#aiops-demo#" "$HERE/80-helper.yaml" | kubectl apply -f -
  # shellcheck disable=SC2086
  kubectl -n aiops-system rollout restart $AGENTS >/dev/null
  for d in $AGENTS; do kubectl -n aiops-system rollout status "$d" --timeout=120s; done
else
  # Never both: two systems would fix the same pod.
  # shellcheck disable=SC2086
  kubectl -n aiops-system delete $AGENTS --ignore-not-found
fi

step "test cases"
kubectl apply -f "$HERE/50-test-cases.yaml"

if [ "${TRIGGER:-on}" != "off" ]; then
  # Starts a conversation for each broken app by itself; TRIGGER=off to chat by hand only.
  step "trigger"
  sed -e "s#\${KIND_SUBNET}#$KIND_SUBNET#" "$HERE/60-trigger.yaml" | kubectl apply -f -
  allow_ntfy aiops-trigger
  kubectl -n aiops-system rollout restart deploy/aiops-trigger >/dev/null
  kubectl -n aiops-system rollout status deploy/aiops-trigger --timeout=120s
fi

cat <<EOF

Done. Next:
  export KUBECONFIG=$KUBECONFIG
  kubectl -n kagent get agent,remotemcpserver,modelconfig     # all Ready?
  kubectl -n aiops-demo get pods                              # wait ~1 min until they are NotReady
  kubectl -n kagent port-forward svc/kagent-ui 18080:8080 &   # then open http://127.0.0.1:18080
  kubectl -n aiops-system logs -f deploy/aiops-trigger        # conversations the trigger starts
  kubectl -n aiops-system get incidents,remediations,lessons  # MERGED=on: every problem and its fix
In the UI, approve or reject what aiops-fixer asks for, or start a chat yourself:
    "Pod <name> in aiops-demo is not ready. Fix it."
With MERGED=on, ask aiops-helper about what already happened:
    "What broke in the last 24 hours, and how was it fixed?"
EOF
