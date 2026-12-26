#!/usr/bin/env bash
# Exercise the packaged entrypoint as shipped, with no account or network.
set -euo pipefail
image=${1:?supply an image}
platform=${2:-linux/$(docker image inspect "$image" --format '{{.Architecture}}')}
container=
cleanup() {
    if [[ -n "$container" ]]; then docker rm -f "$container" >/dev/null; fi
}
trap cleanup EXIT
for role in manager team_leader worker; do
    container=$(docker run -d --network none --platform "$platform" --tmpfs /var/lib/antigravity \
        -e AGENTTEAMS_AGENT_ROLE="$role" -e AGENTTEAMS_WORKER_NAME=demo \
        -e AGENTTEAMS_FS_ACCESS_KEY=demo -e AGENTTEAMS_FS_SECRET_KEY=fixture-local \
        -e AGENTTEAMS_FS_ENDPOINT=http://localhost:9000 -e AGENTTEAMS_STORAGE_PREFIX=agentteams/bucket "$image")
    for _ in {1..30}; do
        if docker exec "$container" test -S /dev/shm/at-native/control; then break; fi
        sleep 1
    done
    docker exec "$container" test -S /dev/shm/at-native/control
    docker exec "$container" /opt/agentteams/harness-health --readiness | grep -q '"matrix_verified": false'
    docker exec -u 10302:10302 -e HOME=/home/member "$container" sh -ec '
        test ! -r /var/lib/antigravity/home
        test ! -r /dev/shm/at-native/control
        mc alias list agentteams >/dev/null'
    docker exec "$container" /opt/venv/bin/python -I -c '
from pathlib import Path
processes = [p.read_bytes().split(b"\0") for p in Path("/proc").glob("[0-9]*/cmdline") if p.exists()]
assert any(b"/opt/at/bridge.py" in args for args in processes)
assert any(b"--parent" in args and args[args.index(b"--parent")+1].isdigit() for args in processes)'
    echo "$role startup OK"
    cleanup
    container=
done
