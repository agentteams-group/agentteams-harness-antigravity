"""Build immutable role and skill snapshots. Keep synchronized data outside CLI HOME."""
import json
import re
from pathlib import Path
import subprocess
import threading

import yaml
import account
from worker_runtime_config import sync_skill_files
from runtime_observability import event

PLUGIN = Path("/opt/agentteams/plugins/teamharness")


def skills(role, desired, name, prefix, cache):
    role = "leader" if role == "team_leader" else role
    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_bytes())
    selected = {}
    for section in manifest["skills"].values():
        for skill in section:
            if role in skill["roles"] and skill["id"] != "mcporter":
                selected[skill["id"]] = (PLUGIN / skill["path"] / "SKILL.md").read_text()
    for skill in sorted(set(desired.get("skills") or []) - selected.keys()):
        target = cache / skill
        sync_skill_files(prefix, name, skill, target)
        selected[skill] = (target / "SKILL.md").read_text()
    return selected


def reporting_time(env, room, sender):
    """Resolve only the admitted Matrix sender, never an ID supplied by the model."""
    try:
        result = subprocess.run(
            ["/usr/bin/setpriv", "--no-new-privs", "/usr/local/bin/agt", "time",
             "--room", room, "--sender", sender],
            user=account.TOOL_UID, group=account.TOOL_UID, extra_groups=[],
            cwd=env["TEAMHARNESS_WORKSPACE"], env=env, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, check=True, timeout=5)
        match = re.fullmatch(r"[^\r\n]+ \(([A-Za-z0-9_+./-]{1,128})\)\n?", result.stdout)
        if match:
            return ("Current sender's verified reporting timezone for this turn: "
                    + match[1] + ". Use it unless explicitly asked for another zone. Include the zone.")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return "Sender timezone lookup failed. Label times UTC unless an explicit zone was requested."


def worker(env, payload):
    # Exact same user, environment and plugin paths as the real tool server.
    proc = subprocess.run(["/usr/bin/setpriv", "--no-new-privs", "/opt/venv/bin/python",
                           "-I", "/opt/at/tools.py", "--prepare"], input=json.dumps(payload).encode(),
                          user=account.TOOL_UID, group=account.TOOL_UID, extra_groups=[],
                          cwd=env["TEAMHARNESS_WORKSPACE"], env=env, capture_output=True, timeout=90)
    if proc.returncode:
        raise RuntimeError("tool preparation failed")
    return json.loads(proc.stdout)


class Assets:
    def __init__(self):
        self.current = None
        self.lock = threading.Lock()

    def refresh(self, role, desired, name, prefix):
        if not self.lock.acquire(blocking=False):
            return
        def load():
            try:
                self.current = skills(role, desired, name, prefix, account.STATE / "skills")
            except Exception as error:
                event("antigravity.skills_failed", reason=type(error).__name__)
            finally:
                self.lock.release()
        if self.current is None:
            load()
            if self.current is None:
                raise RuntimeError("initial skill snapshot unavailable")
        else:
            threading.Thread(target=load, daemon=True).start()
