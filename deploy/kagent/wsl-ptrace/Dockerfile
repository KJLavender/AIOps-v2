# Workaround for WSL2: gVisor's default systrap platform fails there with
# "creating process: out of memory" (even `runsc do /bin/echo`), while the
# ptrace platform works. Same worker, one extra runsc flag. ptrace is slower;
# use this only for local experiments. internal_flags.json is the upstream
# v1.1.0 file plus "--platform=ptrace".
ARG WORKER_IMAGE=ghcr.io/kagent-dev/substrate/ateworker-gvisor:v1.1.0
FROM ${WORKER_IMAGE}
COPY internal_flags.json /var/run/ko/internal_flags.json
