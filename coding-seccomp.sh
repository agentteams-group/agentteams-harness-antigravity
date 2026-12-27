#!/bin/bash
# Produce a reviewable profile from an existing Docker default-deny profile.
set -euo pipefail
jq -e '
  if .defaultAction != "SCMP_ACT_ERRNO" or (.syscalls | type) != "array"
  then error("Expected a default-deny Docker profile") else . end |
  .syscalls += [{"names":["clone","mount","umount2","unshare","pivot_root","setns"],
                 "action":"SCMP_ACT_ALLOW"}]
' "${1:?path to Docker default seccomp JSON}"
