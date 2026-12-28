"""Prints the test faults as a manifest. They really break: the disk is full, the key is expired, the log lines come from the running programs."""
import json
APP = r'''
import datetime, json, os, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
role = os.environ["ROLE"]
def log(level, text): print(f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {level} {text}", flush=True)

def serve(handle):
    class H(BaseHTTPRequestHandler):
        def do_GET(self): self.reply(200, "ok")
        def do_POST(self): self.reply(*handle())
        def reply(self, code, text):
            self.send_response(code); self.end_headers(); self.wfile.write(text.encode())
        def log_message(self, *a): pass
    ThreadingHTTPServer(("", 8080), H).serve_forever()

def client(upstream, path, why):
    log("INFO", f"starting {role} 1.4.2")
    for attempt in range(3):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://{upstream}:8080{path}", data=b"x"), timeout=3)
            log("INFO", "startup check passed"); break
        except urllib.error.HTTPError as e: log("ERROR", f"{why}: {upstream} returned HTTP {e.code}")
        except OSError as e: log("ERROR", f"{why}: {upstream} unreachable: {e}")
        time.sleep(1)
    else:
        log("FATAL", "startup check failed 3 times, exiting"); sys.exit(1)
    while True: time.sleep(60)

if role == "db":
    log("INFO", "db ready")
    def write():
        try:
            with open("/data/orders.log", "ab") as f: f.write(b"x" * 262144)
            return 200, "ok"
        except OSError as e:
            log("ERROR", f"write to /data/orders.log failed: {e}"); return 500, "internal error"
    while write()[0] == 200: pass
    serve(write)
elif role == "auth":
    expires = datetime.date.fromisoformat(os.environ["KEY_EXPIRES"]); log("INFO", "auth ready")
    def token():
        if datetime.date.today() > expires:
            log("ERROR", f"signing key 'main' expired on {expires}, refusing to issue tokens"); return 503, "unavailable"
        return 200, "token"
    serve(token)
elif role == "queue":
    slots = threading.Semaphore(20); [slots.acquire() for _ in range(20)]; log("INFO", "queue ready")
    def publish():
        if not slots.acquire(blocking=False):
            log("ERROR", "connection limit reached: 20/20 in use, rejecting new client"); return 503, "busy"
        return 200, "ok"
    serve(publish)
elif role == "payments":
    n = 8000
    while True:
        n += 1; log("ERROR", f"card declined for order {n}, customer notified"); time.sleep(7)
elif role == "web": client("db", "/orders", "cannot save session")
elif role == "api": client("auth", "/token", "cannot get service token")
elif role == "worker": client("queue", "/publish", "cannot register worker")
elif role == "report":
    log("INFO", "starting report 1.4.2")
    try: json.load(open("/app/report.json"))
    except ValueError as e: log("FATAL", f"invalid config /app/report.json: {e}"); sys.exit(1)
'''
NS = "aiops-demo"
def dep(name, probe=None, env=None, data=False, image="python:3.12-alpine"):
    c = {"name": "app", "image": image, "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "48Mi"}}}
    v = []
    if image.startswith("python"):
        c.update(command=["python", "/app/app.py"], env=[{"name": "ROLE", "value": name}] + [{"name": k, "value": x} for k, x in (env or {}).items()],
                 volumeMounts=[{"name": "app", "mountPath": "/app"}]); v = [{"name": "app", "configMap": {"name": "app"}}]
    if data: c["volumeMounts"].append({"name": "data", "mountPath": "/data"}); v.append({"name": "data", "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"}})
    if probe: c["readinessProbe"] = {"httpGet": {"path": probe, "port": 80 if "nginx" in image else 8080}, "periodSeconds": 5}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": NS}, "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
            "template": {"metadata": {"labels": {"app": name}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [c], "volumes": v}}}}
def svc(name): return {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "namespace": NS}, "spec": {"selector": {"app": name}, "ports": [{"port": 8080}]}}
items = [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "app", "namespace": NS}, "data": {"app.py": APP, "report.json": '{\n  "bucket": "reports",\n  "schedule": "daily"\n  "format": "pdf"\n}\n'}},
  dep("db", "/healthz", data=True), dep("auth", "/healthz", {"KEY_EXPIRES": "2026-12-01"}), dep("queue", "/healthz"), dep("payments"), svc("db"), svc("auth"), svc("queue"),
  dep("web"), dep("api"), dep("worker"), dep("report"), dep("shop", "/healthz", image="nginx:1.27-alpine")]
print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}, ensure_ascii=False))
