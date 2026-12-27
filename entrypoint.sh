#!/bin/bash
set -euo pipefail
export PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin
# The login UID and the bridge must never search the Worker toolchain.
if mountpoint -q /opt/agent-data; then
    install -d -m 0755 /opt/agent-data/tools /opt/agent-data/tools/bin
    install -d -o 10302 -g 10302 -m 0700 /opt/agent-data/projects
else
    unset AGENTTEAMS_AGY_PROJECT_EXEC
fi
source /opt/agentteams/scripts/lib/agentteams-env.sh
umask 077
if ! ensure_mc_credentials || ! agentteams_mc_host_configured; then
    mc alias set --api S3v4 --path on "$AGENTTEAMS_STORAGE_ALIAS" "$AGENTTEAMS_FS_ENDPOINT" \
        "$AGENTTEAMS_FS_ACCESS_KEY" "$AGENTTEAMS_FS_SECRET_KEY" >/dev/null
fi
export TEAMHARNESS_RUNTIME_CONFIG=/run/member/runtime.yaml
export TEAMHARNESS_WORKSPACE=/home/member/workspace
export TEAMHARNESS_SHARED_DIR=/home/member/shared
export AGENTTEAMS_PLUGIN_DIR=/opt/agentteams/plugins/teamharness
install -d -o root -g 10302 -m 0750 /run/member
install -d -o 10302 -g 10302 -m 0700 /home/member "$TEAMHARNESS_WORKSPACE" "$TEAMHARNESS_SHARED_DIR"
export AGENTTEAMS_OTEL_RUNTIME=antigravity
# The member tool user needs a private mc configuration of its own.
if [[ -f /root/.mc.bin/config.json ]]; then
    install -d -o 10302 -g 10302 -m 0700 /home/member/.mc.bin
    install -o 10302 -g 10302 -m 0600 /root/.mc.bin/config.json /home/member/.mc.bin/config.json
fi
python -I -c 'import sys, runpy; sys.path.insert(0, "/opt/agentteams/scripts/lib"); runpy.run_module("harness_health", run_name="__main__")' --runtime antigravity \
    --member "$AGENTTEAMS_WORKER_NAME" --parent "$$" &
exec python -I /opt/at/bridge.py
