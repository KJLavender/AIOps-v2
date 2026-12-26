"""MCP server: the fix catalog as tools for an outside agent (e.g. kagent).

    python -m agents.mcp_server     # streamable HTTP on :8000/mcp

The agent platform does the talking and the human approval (bind `apply_fix`
with requireApproval). This server keeps the safety gates: it holds the
Kubernetes permissions, the agent and its LLM hold none. All logic lives in
agents/fixer.py; this file only maps it onto MCP.

Environment (besides the usual AIOPS_* settings):
  AIOPS_MCP_HOST / AIOPS_MCP_PORT   listen address (default 0.0.0.0:8000)
  AIOPS_MCP_ALLOWED_HOSTS           comma-separated Host headers to accept,
                                    e.g. "aiops-mcp.aiops-system.svc.cluster.local:*".
                                    Empty = no Host check; rely on NetworkPolicy.
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any, Optional

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from aiops import crd
from aiops.config import Config
from aiops.kube import KubeClient

from .fixer import FixTools

INSTRUCTIONS = """Tools to fix unhealthy Kubernetes pods safely.
Always call inspect_workload first, then check_fix, then apply_fix.
You can only choose an action from `allowedActions` in the inspect result;
the server works out the symptom, the Deployment and the exact change itself.
A refused call is final for that input: read `reason` and do not retry it unchanged."""


def build(tools: FixTools) -> MCPServer:
    server = MCPServer("aiops", instructions=INSTRUCTIONS)

    @server.tool()
    async def inspect_workload(namespace: str, pod: str) -> dict[str, Any]:
        """Read-only. Report what is wrong with a pod: symptom, owning Deployment,
        the actions allowed for that symptom (with example params), and redacted
        evidence (log tail, events, container spec)."""
        return await anyio.to_thread.run_sync(tools.inspect_workload, namespace, pod)

    @server.tool()
    async def check_fix(namespace: str, pod: str, action: str,
                        params: Optional[dict[str, str]] = None) -> dict[str, Any]:
        """Read-only dry run. Say whether `action` with `params` would be accepted
        for this pod and what exactly it would change, or why it is refused."""
        return await anyio.to_thread.run_sync(tools.check_fix, namespace, pod, action, params)

    @server.tool()
    async def apply_fix(namespace: str, pod: str, action: str,
                        params: Optional[dict[str, str]] = None, reason: Optional[str] = None) -> dict[str, Any]:
        """Change the cluster. Re-check the fix against the live Deployment, patch it,
        wait until the pods are Running, Ready and stable, and roll back if not.
        `reason`: one sentence for the person approving - the evidence that this is the cause.
        Can take several minutes. `result` is validated, rolled_back, refused,
        not_applied, pending, dry_run, patch_failed or rollback_failed."""
        return await anyio.to_thread.run_sync(tools.apply_fix, namespace, pod, action, params, reason)

    return server


def main() -> int:
    logging.basicConfig(level=logging.INFO, datefmt="%H:%M:%S",
                        format="%(asctime)s %(levelname)-7s mcp: %(message)s")
    config = Config.from_env()
    kube = KubeClient(config)
    # AIOPS_HANDOFF=kagent: approved fixes go to the repair agent through a Remediation,
    # and this server needs no permission to change a Deployment.
    store = crd.Store(kube, config.system_namespace) if config.handoff == "kagent" else None
    server = build(FixTools(config, kube, store=store))
    hosts = [h.strip() for h in os.getenv("AIOPS_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    security = TransportSecuritySettings(allowed_hosts=hosts, validate_origin=False) if hosts else None
    server.run(transport="streamable-http", host=os.getenv("AIOPS_MCP_HOST", "0.0.0.0"),
               port=int(os.getenv("AIOPS_MCP_PORT", "8000")), stateless_http=True,
               transport_security=security)
    return 0


if __name__ == "__main__":
    sys.exit(main())
