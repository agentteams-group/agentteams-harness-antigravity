"""Build immutable role and skill snapshots. Keep synchronized data outside CLI HOME."""
import json
import re
from pathlib import Path
import subprocess
import threading

import yaml
import account
import project_https
from worker_runtime_config import sync_skill_files
from runtime_observability import event

PLUGIN = Path("/opt/agentteams/plugins/teamharness")


class SkillSnapshot(dict):
    """Keep downloaded packages separate from prompt-only builtins."""
    def __init__(self):
        super().__init__()
        self.packages = {}


def skills(role, desired, name, prefix, cache):
    # The bridge adds the Core plugin root during startup, before the first refresh.
    from mcp.common.task_cli import worker_instructions

    role = "leader" if role == "team_leader" else role
    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_bytes())
    retired = {"task-execution", "task-delegation"}
    requested = {key for key in desired.get("skills") or [] if key.removeprefix("teamharness-") not in retired}
    if role in {"worker", "remote-member"}:
        # A stale assignment must not reinstall the full role guide or Leader tools.
        requested -= {"teamharness-task-management", "project-management", "team-coordination", "roomflow",
                      "teamharness-project-management", "teamharness-team-coordination", "teamharness-roomflow"}
    selected = SkillSnapshot()
    for section in manifest["skills"].values():
        for skill in section:
            key = skill["id"]
            if role not in skill["roles"] or key == "mcporter":
                continue
            # Every selected body becomes part of the ACP prompt. Keep optional skills opt-in.
            if key == "repository-changes" and key not in requested:
                continue
            body = (PLUGIN / skill["path"] / "SKILL.md").read_text()
            if key == "task-management":
                if role in {"worker", "remote-member"}:
                    body = worker_instructions(body)
                elif role == "manager":
                    body = body.partition("## Plan as Leader")[0].strip()
            selected[key] = body
    for skill in sorted(requested - selected.keys()):
        target = cache / skill
        sync_skill_files(prefix, name, skill, target)
        selected[skill] = (target / "SKILL.md").read_text()
        if role == "worker" and project_https.projected():
            selected.packages[skill] = project_https.manifest(target)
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
