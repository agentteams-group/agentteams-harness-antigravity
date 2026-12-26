#!/bin/bash
set -euo pipefail
export PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin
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
exec python -I /opt/at/bridge.py
