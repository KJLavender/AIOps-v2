#!/usr/bin/env bash
# Bring up the kagent experiment on a throwaway kind cluster.
#
#   OLLAMA_HOST=http://172.18.0.1:11434 bash deploy/kagent/up.sh     (run from the repo root, in WSL)
#
# Needs: docker, kind >= 0.32, kubectl, helm 3, the kagent CLI (>= 1.1).
# Everything runs against its own kubeconfig file, never ~/.kube/config, so
# the home lab cluster can't be touched by mistake.
#
# Tear down:  kind delete cluster --name kagent
set -euo pipefail

CLUSTER="${CLUSTER:-kagent}"
OLLAMA_HOST="${OLLAMA_HOST:?set OLLAMA_HOST, e.g. http://172.18.0.1:11434 (Ollama must listen on 0.0.0.0)}"
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3.5:4b}"
export KUBECONFIG="${KUBECONFIG_KAGENT:-$HOME/.kube/kind-$CLUSTER.yaml}"
HERE="deploy/kagent"

[ -f "$HERE/up.sh" ] || { echo "run from the repo root" >&2; exit 1; }
for bin in docker kind kubectl helm kagent; do
  command -v "$bin" >/dev/null || { echo "missing: $bin" >&2; exit 1; }
done

step() { printf '\n== %s\n' "$*"; }

step "kind cluster $CLUSTER (Kubernetes 1.37, kubeconfig $KUBECONFIG)"
if ! kind get clusters | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER" --image kindest/node:v1.37.0 --kubeconfig "$KUBECONFIG"
fi
[ "$(kubectl config current-context)" = "kind-$CLUSTER" ] || { echo "unexpected context" >&2; exit 1; }
kubectl api-resources --api-group=certificates.k8s.io | grep -q podcertificaterequests \
  || { echo "cluster lacks PodCertificateRequest; kagent 1.x needs Kubernetes 1.37+" >&2; exit 1; }

step "kagent"
if ! kubectl get namespace kagent >/dev/null 2>&1; then
  # Defaults to OpenAI and reads OPENAI_API_KEY; our agent uses Ollama instead.
  # Pass e.g. KAGENT_INSTALL_ARGS="--provider Ollama" if the CLI accepts it.
  # shellcheck disable=SC2086
  kagent install ${KAGENT_INSTALL_ARGS:-}
fi
kubectl -n kagent get harness kagent-default

step "MCP server image"
docker build -f Dockerfile.mcp -t aiops-mcp:local .
kind load docker-image aiops-mcp:local --name "$CLUSTER"

step "MCP server"
kubectl apply -f "$HERE/00-namespaces.yaml" -f "$HERE/10-mcp-rbac.yaml" \
              -f "$HERE/20-mcp-server.yaml" -f "$HERE/30-networkpolicy.yaml"
kubectl -n aiops-system rollout restart deploy/aiops-mcp >/dev/null   # pick up a rebuilt image
kubectl -n aiops-system rollout status deploy/aiops-mcp --timeout=120s

step "kagent agent (model $OLLAMA_MODEL at $OLLAMA_HOST)"
sed -e "s#\${OLLAMA_HOST}#$OLLAMA_HOST#" -e "s#\${OLLAMA_MODEL}#$OLLAMA_MODEL#" \
  "$HERE/40-kagent-agent.yaml" | kubectl apply -f -

step "test cases"
kubectl apply -f "$HERE/50-test-cases.yaml"

cat <<EOF

Done. Next:
  export KUBECONFIG=$KUBECONFIG
  kubectl -n kagent get agent,remotemcpserver,modelconfig     # all Ready?
  kubectl -n aiops-demo get pods                              # wait ~1 min until they are NotReady
  kagent dashboard   (or port-forward the kagent UI) and chat with aiops-fixer:
    "Pod <name> in aiops-demo is not ready. Fix it."
EOF
