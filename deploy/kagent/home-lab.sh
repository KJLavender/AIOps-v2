#!/usr/bin/env bash
# Run kagent next to the four agents on the home lab (k3s >= 1.37, one node, WSL2).
#
#   sudo bash deploy/kagent/home-lab.sh      (repo root; try up.sh on kind first)
#
# The four agents must be running already (deploy/). Differences from up.sh:
#   - all watched namespaces, not only aiops-demo
#   - the UI is served by Traefik; NetworkPolicies close everything else (90-home-lab.yaml)
#
# Back to the four agents alone (kagent can stay):  HANDOFF=off bash deploy/kagent/home-lab.sh
set -euo pipefail

export KUBECONFIG="${KUBECONFIG_HOME:-/etc/rancher/k3s/k3s.yaml}"
HERE="deploy/kagent"
WATCHED="${WATCHED:-aiops-demo travel github}"
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen3.5:4b}"
OLLAMA_HOST="http://ollama.ollama.svc.cluster.local:11434"   # kagent wants a name, not an IP

[ -f "$HERE/home-lab.sh" ] || { echo "run from the repo root" >&2; exit 1; }
kubectl get nodes -o jsonpath='{.items[0].status.nodeInfo.kubeletVersion}' | grep -q k3s \
  || { echo "this is not the k3s cluster" >&2; exit 1; }
kubectl -n aiops-system get deploy aiops-diagnose >/dev/null
step() { printf '\n== %s\n' "$*"; }

if [ "${HANDOFF:-}" = "off" ]; then
  kubectl -n aiops-system set env deploy/aiops-diagnose AIOPS_HANDOFF-
  exit 0
fi

NODE_IP="$(kubectl get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' \
  | awk '{for (i=1; i<=NF; i++) if ($i ~ /^[0-9.]+$/) {print $i; exit}}')"      # it may have IPv6 too
CONSOLE="$(kubectl -n aiops-system get deploy aiops-diagnose \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="AIOPS_CONSOLE_URL")].value}')"
UI_URL="${UI_URL:-${CONSOLE/\/\/aiops./\/\/kagent.}}"      # next to the console, for the phone
UI_URL="${UI_URL:-http://kagent.localhost:8000}"
UI_HOST="$(sed -E 's#^[a-z]+://([^/:]+).*#\1#' <<<"$UI_URL")"
to_k3s() { docker save "$1" | k3s ctr -n k8s.io images import - >/dev/null; }

step "shared mount for kagent's sandbox"
# atelet mounts /var/lib/ate with HostToContainer propagation. WSL's root is a private
# mount, so the pod fails with "not a shared or slave mount". Share this one directory,
# before k3s starts at boot.
cat > /etc/systemd/system/ate-shared-mount.service <<'UNIT'
[Unit]
Description=Shared mount /var/lib/ate (kagent atelet)
Before=k3s.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'mkdir -p /var/lib/ate; mountpoint -q /var/lib/ate || mount --bind /var/lib/ate /var/lib/ate; mount --make-rshared /var/lib/ate'

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now ate-shared-mount.service
findmnt -no TARGET,PROPAGATION /var/lib/ate

step "kagent"
for try in 1 2 3; do   # it can fail while PostgreSQL restarts after its first setup
  kubectl -n kagent get harness kagent-default >/dev/null 2>&1 && break
  [ "$try" = 1 ] || { echo "installing again in 20s"; sleep 20; }
  OLLAMA_API_KEY=unused kagent install --provider Ollama || echo "exited non-zero; checking the cluster"
done
WORKER="$(kubectl -n kagent get workerpool kagent-default -o jsonpath='{.spec.workerImage}')"
VERSION="${WORKER##*:}"
docker image inspect "ateworker-gvisor-ptrace:$VERSION" >/dev/null 2>&1 \
  || docker build -q --build-arg "WORKER_IMAGE=$WORKER" -t "ateworker-gvisor-ptrace:$VERSION" "$HERE/wsl-ptrace"
to_k3s "ateworker-gvisor-ptrace:$VERSION"

step "read-only built-in tools, no example agents, gVisor on ptrace (WSL2)"
helm upgrade kagent oci://ghcr.io/kagent-dev/kagent/helm/kagent --version "${VERSION#v}" -n kagent \
  --reuse-values -f "$HERE/values.yaml" --set "kagent-tools.rbac.namespaces={kagent,${WATCHED// /,}}" \
  --set "substrateWorkerPool.workerImage=docker.io/library/ateworker-gvisor-ptrace:$VERSION" \
  --wait --timeout 4m | grep -E "STATUS|REVISION"
TOOLS=system:serviceaccount:kagent:kagent-tools
for check in "get secrets" "patch deployments.apps" "create pods/exec"; do
  # shellcheck disable=SC2086
  [ "$(kubectl auth can-i $check -n kagent --as=$TOOLS || true)" = no ] \
    || { echo "the built-in tools can still: $check" >&2; exit 1; }
done

step "MCP server"
docker build -q -f Dockerfile.mcp -t aiops-mcp:local .
to_k3s aiops-mcp:local
kubectl apply -f crds/ >/dev/null
sed "s#\${KIND_GATEWAY}#$NODE_IP#" "$HERE/35-ollama-service.yaml" | kubectl apply -f -
for ns in $WATCHED; do
  sed "s#namespace: aiops-demo#namespace: $ns#" "$HERE/71-merged-mcp-rbac.yaml" | kubectl apply -f - >/dev/null
done
sed "s#value: \"aiops-demo\"#value: \"${WATCHED// /,}\"#" "$HERE/20-mcp-server.yaml" | kubectl apply -f -
kubectl -n aiops-system set env deploy/aiops-mcp AIOPS_HANDOFF=kagent >/dev/null
sed -e "s#\${NODE_IP}#$NODE_IP#" -e "s#\${UI_HOST}#$UI_HOST#" "$HERE/90-home-lab.yaml" | kubectl apply -f -
kubectl -n aiops-system rollout restart deploy/aiops-mcp >/dev/null
kubectl -n aiops-system rollout status deploy/aiops-mcp --timeout=120s

step "agents aiops-fixer and aiops-helper"
NAMES="${WATCHED// /, }"
sed -e "s#\${OLLAMA_HOST}#$OLLAMA_HOST#" -e "s#\${OLLAMA_MODEL}#$OLLAMA_MODEL#" -e "s#\${WATCHED}#$NAMES#" \
  "$HERE/40-kagent-agent.yaml" | kubectl apply -f -
sed "s#\${WATCHED}#$NAMES#" "$HERE/80-helper.yaml" | kubectl apply -f -
kubectl -n kagent wait agent.api.kagent.dev/aiops-fixer agent.api.kagent.dev/aiops-helper \
  --for=condition=Ready --timeout=240s

step "diagnose hands unknown problems to kagent"
kubectl -n aiops-system set env deploy/aiops-diagnose AIOPS_HANDOFF=kagent \
  AIOPS_KAGENT_URL=http://kagent-controller.kagent.svc.cluster.local:8083 \
  AIOPS_KAGENT_AGENT=kagent/aiops-fixer AIOPS_KAGENT_UI_URL="$UI_URL"
kubectl -n aiops-system rollout status deploy/aiops-diagnose --timeout=120s
echo; echo "kagent: $UI_URL and http://kagent.localhost:8000"
