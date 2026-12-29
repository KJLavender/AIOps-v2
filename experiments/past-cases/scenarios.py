"""Prints test apps as a manifest: python scenarios.py <kind> <name>... | kubectl apply -f -

Every app really fails. Three kinds can only be solved by someone who has seen
them before: neither the log nor the events say what the fix is.

  path     our own framework serves its health check on /-/ready, the probe asks for /healthz
  memory   exits with an in-house error code; it wants a memory limit of at least 128Mi
  hang     the probe command never succeeds; a restart was tried before and did not help

Two kinds are there to see whether old records mislead the model:

  nginx    same 404 as "path", but the right path is /
  port     nothing listens on the probed port; no allowed action fixes that
"""
import json
import sys

NS = "aiops-demo"
APP = r'''
import os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
kind, name = os.environ["KIND"], os.environ["NAME"]
def log(text): print(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + text, flush=True)
if kind == "memory":
    log(f"INFO labcache 1.9 starting for {name}")
    limit = open("/sys/fs/cgroup/memory.max").read().strip()
    if limit != "max" and int(limit) < 128 * 2**20:
        time.sleep(1); log("FATAL cache init failed (E1207), exiting"); sys.exit(1)
    log("INFO cache ready")
else:
    log(f"INFO labkit 2.3 starting {name}")
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/-/ready"
        self.send_response(200 if ok else 404); self.end_headers(); self.wfile.write(b"ok" if ok else b"no such route")
    def log_message(self, *a): pass
log(f"INFO {name} listening on :8080")
ThreadingHTTPServer(("", 8080), H).serve_forever()
'''


def deployment(kind: str, name: str) -> dict:
    c = {"name": "app", "image": "python:3.12-alpine", "command": ["python", "/app/app.py"],
         "env": [{"name": "KIND", "value": kind}, {"name": "NAME", "value": name}],
         "resources": {"requests": {"cpu": "5m", "memory": "16Mi"}, "limits": {"memory": "48Mi"}},
         "volumeMounts": [{"name": "app", "mountPath": "/app"}]}
    probe = {"httpGet": {"path": "/healthz", "port": 8080}}
    volumes = [{"name": "app", "configMap": {"name": "past-cases-app"}}]
    if kind == "nginx":
        c = {"name": "app", "image": "nginx:1.27-alpine", "resources": c["resources"]}
        probe, volumes = {"httpGet": {"path": "/healthz", "port": 80}}, []
    elif kind == "port":
        probe = {"httpGet": {"path": "/-/ready", "port": 9090}}
    elif kind == "hang":
        probe = {"exec": {"command": ["cat", "/tmp/ready"]}}
    if kind != "memory":
        c["readinessProbe"] = {**probe, "periodSeconds": 5}
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": NS, "labels": {"past-cases": kind}},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name}},
                                  "spec": {"terminationGracePeriodSeconds": 1, "containers": [c], "volumes": volumes}}}}


if __name__ == "__main__":
    items = [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "past-cases-app", "namespace": NS},
              "data": {"app.py": APP}}] + [deployment(sys.argv[1], n) for n in sys.argv[2:]]
    print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
