#!/opt/venv/bin/python -I
"""Report Matrix readiness without billing a model request."""
import json
from pathlib import Path
import sys
import time

root = Path("/dev/shm/at-native")
if sys.argv[1:] == ["--readiness"]:
    try:
        ready = time.time() - (root / "matrix").stat().st_mtime < 60
    except FileNotFoundError:
        ready = False
    print(json.dumps(dict(version=1, status="ready" if ready else "live",
                          matrix_verified=ready, evidence="matrix_sync" if ready else "native_start")))
elif sys.argv[1:] == ["--json"]:
    print(json.dumps(dict(status="unknown", reason="unsupported")))
else:
    sys.exit(1)
