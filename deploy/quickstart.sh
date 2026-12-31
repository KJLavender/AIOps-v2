#!/usr/bin/env bash
# Try AIOps v2 on a throwaway kind cluster: build the image, install the Helm chart
# with its demo app, and wait until the agents have fixed the demo.
#
#   bash deploy/quickstart.sh
#
# Needs docker, kind, kubectl and helm. No GPU and no LLM: the demo is fixed by a rule.
# It uses its own kubeconfig file, so your other clusters are not touched.
#
# To use an LLM too:  OLLAMA_URL=http://<address the cluster can reach>:11434 bash deploy/quickstart.sh
# Remove everything:  kind delete cluster --name aiops-try
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER="${CLUSTER:-aiops-try}"
NS=aiops-system
export KUBECONFIG="$HOME/.kube/kind-$CLUSTER.yaml"

for bin in docker kind kubectl helm; do
  command -v "$bin" >/dev/null || { echo "missing: $bin" >&2; exit 1; }
done
docker info >/dev/null 2>&1 || { echo "cannot reach docker; is it running, and may you use it?" >&2; exit 1; }

step() { printf '\n== %s\n' "$*"; }

step "kind cluster $CLUSTER"
if ! kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER" --kubeconfig "$KUBECONFIG" ${NODE_IMAGE:+--image "$NODE_IMAGE"} --wait 90s
else
  kind export kubeconfig --name "$CLUSTER" --kubeconfig "$KUBECONFIG"
fi
[ "$(kubectl config current-context)" = "kind-$CLUSTER" ] || { echo "unexpected context" >&2; exit 1; }

step "image"
docker build -q -t aiops-v2:quickstart .
kind load docker-image aiops-v2:quickstart --name "$CLUSTER"

step "helm install"
args=(--set image.repository=aiops-v2 --set image.tag=quickstart --set demo.enabled=true)
[ -z "${OLLAMA_URL:-}" ] || args+=(--set llm.enabled=true --set "llm.url=$OLLAMA_URL")
helm upgrade --install aiops charts/aiops-v2 -n "$NS" --create-namespace "${args[@]}"
for agent in monitor diagnose repair validate; do
  kubectl -n "$NS" rollout status "deploy/aiops-$agent" --timeout=120s
done

step "waiting for the agents to fix aiops-demo/demo-memory"
started=$SECONDS
while :; do
  phase="$(kubectl -n "$NS" get incidents -o jsonpath='{.items[?(@.spec.target.deployment=="demo-memory")].status.phase}')"
  case " $phase " in *" Resolved "*) break ;; esac
  if [ $((SECONDS - started)) -gt 300 ]; then
    echo "not fixed after 5 minutes (phase: ${phase:-no incident})" >&2
    kubectl -n "$NS" get incidents,remediations >&2
    exit 1
  fi
  sleep 3
done
echo "fixed after $((SECONDS - started)) s"
kubectl -n "$NS" get incidents,remediations
echo
echo "memory limit now: $(kubectl -n aiops-demo get deploy demo-memory \
  -o jsonpath='{.spec.template.spec.containers[0].resources.limits.memory}') (was 48Mi)"
cat <<EOF

Look around:   export KUBECONFIG=$KUBECONFIG
Console:       kubectl -n $NS port-forward svc/aiops-monitor 8080   then open http://localhost:8080
Remove it all: kind delete cluster --name $CLUSTER
EOF
