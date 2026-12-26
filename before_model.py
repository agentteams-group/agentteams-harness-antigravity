"""Fixed PreInvocation hook. Neither conversation input nor paths become commands."""
import json
from pathlib import Path
import re
import sys

identifier = json.load(sys.stdin).get("conversationId", "")
if re.fullmatch("[a-f0-9-]{36}", identifier) and (Path("/run/at-terminal") / identifier).is_file():
    print('{"terminationBehavior":"terminate"}')
else:
    print("{}")
