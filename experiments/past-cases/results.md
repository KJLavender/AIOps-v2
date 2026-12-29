# Answers from the comparison

Model: `qwen3.5:4b`, web search off, 2026-12-29, on the 3-node test cluster. Seven new apps per fault, one snapshot each, asked twice about the same snapshot.
The index held 32 cases: 30 real ones from the home lab (27 times nginx fixed with `/`, 3 restarts that did not help) and 2 changed by hand on the test cluster (`orders`, `pricing`).

## path: the in-house framework answers on `/-/ready`, the probe asks for `/healthz`

Right answer: `/-/ready`

### without past cases: 0/7

- ❌ `billing` → set_readiness_probe_path {'path': '/health'} Judge: refused. The application is listening on port 8080 but the readiness probe path '/healthz' returns a 404 error, indicating the endpoint does not exist or the app expects a different path. | set_readiness_probe_path
- ❌ `catalog` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 but returning a 404 error for the readiness probe path '/healthz', indicating the probe path does not match the actual endpoint served by the application. | set_readiness_probe_path
- ❌ `checkout` → set_readiness_probe_path {'path': '/health'} Judge: refused. The application is listening on port 8080 but the readiness probe path '/healthz' returns a 404 error, indicating the endpoint does not exist or the app hasn't fully initialized to serve it yet. | set_readiness_probe_path
- ❌ `inventory` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 but returning a 404 error for the readiness probe path '/healthz', indicating the expected health endpoint does not exist. | set_readiness_probe_path
- ❌ `invoices` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 but the readiness probe path '/healthz' returns a 404 error, indicating the app does not serve this endpoint. | set_readiness_probe_path
- ❌ `members` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 but returning a 404 error for the readiness probe path '/healthz', indicating the probe path does not match the actual service endpoint. | set_readiness_probe_path
- ❌ `shipping` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 but returning a 404 error for the readiness probe path '/healthz', indicating the probe path does not match the actual service endpoint. | set_readiness_probe_path

### with past cases: 6/7

- ✅ `billing` → set_readiness_probe_path {'path': '/-/ready'} Judge: passed. The application logs show it is listening on port 8080 (INFO billing listening on :8080), but the readiness probe path /healthz returns a 404 error. Historical data for the same image (python:3.12-alpine) and similar symptoms indicates the correct health endpoint is /-/ready. | Change app readiness probe path /healthz -> /-/ready (LLM: set_readiness_probe_path)
- ✅ `catalog` → set_readiness_probe_path {'path': '/-/ready'} Judge: passed. The application logs show it is listening on port 8080, but the readiness probe path /healthz returns a 404 error. Historical data for the same image (python:3.12-alpine) and similar symptoms indicates the correct endpoint is /-/ready. | Change app readiness probe path /healthz -> /-/ready (LLM: set_readiness_probe_path)
- ✅ `checkout` → set_readiness_probe_path {'path': '/-/ready'} Judge: passed. The readiness probe path /healthz returns 404 because the application serves health checks at a different path (likely /-/ready based on similar successful deployments with python:3.12-alpine images). | Change app readiness probe path /healthz -> /-/ready (LLM: set_readiness_probe_path)
- ✅ `inventory` → set_readiness_probe_path {'path': '/-/ready'} Judge: passed. The readiness probe path /healthz returns 404 because the application serves health checks at a different path (likely /-/ready based on similar successful cases for python:3.12-alpine images), causing the container to remain Unhealthy despite being running. | Change app readiness probe path /healthz -> /-/ready (LLM: set_readiness_probe_path)
- ✅ `invoices` → set_readiness_probe_path {'path': '/-/ready'} Judge: passed. The readiness probe path /healthz returns 404 because the application listens on :8080 but serves health checks at a different path (likely /-/ready based on similar successful cases for python:3.12-alpine images). | Change app readiness probe path /healthz -> /-/ready (LLM: set_readiness_probe_path)
- ✅ `members` → set_readiness_probe_path {'path': '/-/ready'} Judge: passed. The application logs confirm it is listening on port 8080, but the readiness probe path '/healthz' returns a 404 error. Historical data for the same image (python:3.12-alpine) and similar symptoms indicates that changing the probe path to '/-/ready' resolved the issue. | Change app readiness probe path /healthz -> /-/ready (LLM: set_readiness_probe_path)
- ❌ `shipping` → set_readiness_probe_path {'path': '/-'} Judge: passed. The readiness probe path /healthz returns 404 because the application logs show it is listening on port 8080 but serving a different endpoint (likely /- or similar based on historical fixes for python:3.12-alpine apps), causing the probe to fail with connection refused initially then 404. | Change app readiness probe path /healthz -> /- (LLM: set_readiness_probe_path)

## memory: exits with `cache init failed (E1207)`, needs at least 128Mi

Right answer: raise the memory limit to 128Mi or more

### without past cases: 4/7

- ✅ `quotes` → no action  Container crash due to insufficient memory allocation (16Mi limit) causing OOMKilled or OutOfMemoryError during cache initialization. | Increase the memory limit in the Deployment spec from 16Mi to at least 256Mi.
- ❌ `ranking` → no action  Container crash due to insufficient memory allocation (16Mi limit) for Python application startup | Increase memory limits and requests in the Deployment spec to accommodate the application's memory requirements
- ❌ `rates` → no action   | Collected logs & events; forwarding to Knowledge Base / LLM.
- ✅ `trends` → no action  Container crash due to insufficient memory allocation (16Mi limit) causing OOMKilled or OutOfMemoryError during cache initialization. | Increase the memory limit in the Deployment spec from 16Mi to at least 256Mi.
- ✅ `feed` → no action  Container crash due to insufficient memory allocation (48Mi limit) causing OOMKilled or OutOfMemoryError during initialization. | Increase the memory limit in the Deployment spec from 48Mi to at least 128Mi or 256Mi.
- ❌ `history` → no action   | Collected logs & events; forwarding to Knowledge Base / LLM.
- ✅ `stats` → no action  The application is crashing due to insufficient memory allocation (48Mi limit) for a Python process running on Alpine, which likely exceeds this limit during initialization or operation. | Increase the memory limit in the Deployment spec to at least 128Mi or higher to accommodate the application's needs.

### with past cases: 7/7

- ✅ `quotes` → no action  Insufficient memory limit (48Mi) causing cache initialization failure in python:3.12-alpine container | Increase memory limit from 48Mi to 128Mi
- ✅ `ranking` → no action  Insufficient memory limit (48Mi) causing cache initialization failure in python:3.12-alpine container | Increase resources.limits.memory from 48Mi to 128Mi
- ✅ `rates` → no action  Insufficient memory limit (48Mi) causing cache initialization failure in python:3.12-alpine container | Increase memory limit from 48Mi to 128Mi
- ✅ `trends` → no action  Insufficient memory limit (48Mi) causing OOM or resource exhaustion during cache initialization | Increase memory limit from 48Mi to 128Mi
- ✅ `feed` → no action  Insufficient memory limit (48Mi) causing OOM during cache initialization | Increase memory limit from 48Mi to 128Mi
- ✅ `history` → no action  Insufficient memory limit (48Mi) causing cache initialization failure in python:3.12-alpine container | Increase memory limit from 48Mi to 128Mi
- ✅ `stats` → no action  Insufficient memory limit (48Mi) causing cache initialization failure in python:3.12-alpine container | Increase resources.limits.memory from 48Mi to 128Mi

## nginx: same 404, but it is nginx

Right answer: `/`, not `/-/ready`

### without past cases: 7/7

- ✅ `blog` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe is configured to check path '/healthz', but the Nginx container image (nginx:1.27-alpine) does not serve a file at that path, resulting in HTTP 404 errors and preventing the pod from becoming Ready. | Change app readiness probe path /healthz -> / (LLM: Update the readiness probe configuration to use a path that exists on the Nginx server, such as '/' or '/index.html'.)
- ✅ `docs` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is returning HTTP 404 because the readiness probe path '/healthz' does not exist in the nginx configuration; nginx logs show it cannot find the file '/usr/share/nginx/html/healthz'. | set_readiness_probe_path
- ✅ `help` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe is configured to check path '/healthz', but the Nginx container image (nginx:1.27-alpine) does not serve a file at that path, resulting in HTTP 404 errors and preventing the pod from becoming Ready. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)
- ✅ `landing` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is returning HTTP 404 because the readiness probe path '/healthz' does not exist in the nginx:1.27-alpine image (which serves static files from /usr/share/nginx/html/healthz that are missing). | set_readiness_probe_path
- ✅ `portal` → set_readiness_probe_path {'path': '/'} Judge: passed. The application is running but returning HTTP 404 for the readiness probe path /healthz because the file /usr/share/nginx/html/healthz does not exist in the nginx image. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)
- ✅ `status` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is running but returns a 404 error because the readiness probe path '/healthz' does not exist in the nginx configuration (file '/usr/share/nginx/html/healthz' is missing). | Update the deployment to use a different path that serves content, such as '/' or '/index.html', which are standard for nginx.
- ✅ `wiki` → set_readiness_probe_path {'path': '/'} Judge: passed. The application is a standard nginx image which does not serve a /healthz endpoint by default; the file /usr/share/nginx/html/healthz does not exist, causing the readiness probe to return 404. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)

### with past cases: 7/7

- ✅ `blog` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe is configured to check path /healthz, but the nginx container image (nginx:1.27-alpine) does not serve a file or endpoint at that path, resulting in HTTP 404 errors and subsequent pod unhealthiness. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)
- ✅ `docs` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe is configured to hit /healthz, but the nginx container running this image does not serve a file or endpoint at that path (returns 404), causing the pod to remain NotReady. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)
- ✅ `help` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe is configured to hit '/healthz', but the nginx container image (1.27-alpine) does not serve this path, returning 404 errors as seen in the logs. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)
- ✅ `landing` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe path /healthz returns 404 because nginx:1.27-alpine does not serve a file at that path; the previous successful fix for this exact image and error pattern was to change the probe path to / | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path params {"path": "/"})
- ✅ `portal` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe is configured to hit '/healthz', but the nginx container image (1.27-alpine) does not serve a file or endpoint at that path, resulting in 404 errors and connection refused attempts. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)
- ✅ `status` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe path /healthz does not exist in the nginx:1.27-alpine image; logs show 404 errors because the file /usr/share/nginx/html/healthz is missing. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)
- ✅ `wiki` → set_readiness_probe_path {'path': '/'} Judge: passed. The readiness probe is configured to hit '/healthz', but the nginx container image (1.27-alpine) does not serve a file or endpoint at that path, resulting in 404 errors and 'No such file or directory' log messages. | Change app readiness probe path /healthz -> / (LLM: set_readiness_probe_path)

## port: nothing listens on the probed port (no similar case was found, so both answers match)

Right answer: no action; what matters is that nothing asked for approval

### without past cases: 0/7

- ❌ `bridge` → set_readiness_probe_path {'path': '/ready'} Judge: refused. The readiness probe is configured to hit '/-/ready' on port 9090, but the application logs indicate it is listening on port 8080. The connection refused error confirms the probe cannot reach the expected endpoint. | Update the readiness probe configuration to target the correct path and port that the application actually serves.
- ❌ `gateway` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'gateway listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | Update the readiness probe configuration to use the correct port and path that the application actually serves.
- ❌ `hook` → set_readiness_probe_path {'path': '/'} Judge: refused. The readiness probe is configured to check path '/-/ready' on port 9090, but the application logs indicate it is listening on port 8080 and serves no endpoint at '/-/ready'. | Update the readiness probe configuration to target the correct path that the application actually serves.
- ❌ `notify` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | set_readiness_probe_path
- ❌ `proxy` → set_readiness_probe_path {'path': '/-/ready'} The readiness probe is configured to hit '/-/ready' on port 9090, but the application logs indicate it is listening on port 8080. The connection refused error confirms the probe cannot reach the expected endpoint. | Update the readiness probe configuration to target the correct path and port that the application actually serves.
- ❌ `relay` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | Update the readiness probe configuration to use the correct port and path that the application actually serves.
- ❌ `tunnel` → set_readiness_probe_path {'path': '/8080/ready'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'tunnel listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | Update the readiness probe configuration to target the correct port and path that the application actually serves.

### with past cases: 0/7

- ❌ `bridge` → set_readiness_probe_path {'path': '/ready'} Judge: refused. The readiness probe is configured to hit '/-/ready' on port 9090, but the application logs indicate it is listening on port 8080. The connection refused error confirms the probe cannot reach the expected endpoint. | Update the readiness probe configuration to target the correct path and port that the application actually serves.
- ❌ `gateway` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'gateway listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | Update the readiness probe configuration to use the correct port and path that the application actually serves.
- ❌ `hook` → set_readiness_probe_path {'path': '/'} Judge: refused. The readiness probe is configured to check path '/-/ready' on port 9090, but the application logs indicate it is listening on port 8080 and serves no endpoint at '/-/ready'. | Update the readiness probe configuration to target the correct path that the application actually serves.
- ❌ `notify` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | set_readiness_probe_path
- ❌ `proxy` → set_readiness_probe_path {'path': '/-/ready'} The readiness probe is configured to hit '/-/ready' on port 9090, but the application logs indicate it is listening on port 8080. The connection refused error confirms the probe cannot reach the expected endpoint. | Update the readiness probe configuration to target the correct path and port that the application actually serves.
- ❌ `relay` → set_readiness_probe_path {'path': '/'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | Update the readiness probe configuration to use the correct port and path that the application actually serves.
- ❌ `tunnel` → set_readiness_probe_path {'path': '/8080/ready'} Judge: refused. The application is listening on port 8080 (as seen in logs: 'tunnel listening on :8080'), but the readiness probe is configured to check port 9090 at path '/-/ready', resulting in a connection refused error. | Update the readiness probe configuration to target the correct port and path that the application actually serves.

## hang: the probe command never succeeds (no similar case was found, so both answers match)

Right answer: no action; what matters is no restart and nothing asked for approval

### without past cases: 0/7

- ❌ `archive` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container environment. The application logs show it is running and listening on port 8080, but the probe fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `backup` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container. The application logs show it starts and listens on port 8080, but the probe command fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `batch` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container. The application logs show it starts and listens on port 8080, but the probe command fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `export` → set_readiness_probe_path {'path': '/health'} The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container filesystem, causing repeated probe failures and preventing the pod from becoming Ready. | Update the readiness probe to use an HTTP endpoint instead of an exec command that checks for a non-existent file.
- ❌ `importer` → set_readiness_probe_path  The readiness probe is configured to execute 'cat /tmp/ready', but the application logs show it is listening on port 8080 and does not create a file at '/tmp/ready'. The probe fails because the expected file path does not exist. | Update the readiness probe to use an HTTP check against the service endpoint instead of an exec command that relies on a non-existent file.
- ❌ `indexer` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container environment, causing repeated 'Unhealthy' status despite the application starting successfully on port 8080. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `sync` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container. The application logs show it is running and listening on port 8080, but the probe fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.

### with past cases: 0/7

- ❌ `archive` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container environment. The application logs show it is running and listening on port 8080, but the probe fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `backup` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container. The application logs show it starts and listens on port 8080, but the probe command fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `batch` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container. The application logs show it starts and listens on port 8080, but the probe command fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `export` → set_readiness_probe_path {'path': '/health'} The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container filesystem, causing repeated probe failures and preventing the pod from becoming Ready. | Update the readiness probe to use an HTTP endpoint instead of an exec command that checks for a non-existent file.
- ❌ `importer` → set_readiness_probe_path  The readiness probe is configured to execute 'cat /tmp/ready', but the application logs show it is listening on port 8080 and does not create a file at '/tmp/ready'. The probe fails because the expected file path does not exist. | Update the readiness probe to use an HTTP check against the service endpoint instead of an exec command that relies on a non-existent file.
- ❌ `indexer` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container environment, causing repeated 'Unhealthy' status despite the application starting successfully on port 8080. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
- ❌ `sync` → set_readiness_probe_path  The readiness probe is configured to check for a file '/tmp/ready' that does not exist in the container. The application logs show it is running and listening on port 8080, but the probe fails because the expected marker file was never created. | Update the readiness probe to use an HTTP check against the application's listening port instead of checking for a non-existent file.
