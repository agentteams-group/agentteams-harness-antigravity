"""Serial Matrix consumer and task recovery for the native Docker runtime."""
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import sys
import threading
import time

import yaml

sys.path[:0] = ["/opt/at", "/opt/agentteams/scripts/lib", "/opt/agentteams/transport"]
import account
import acp
from matrix_channel import MatrixClient, matrix_events, matrix_transaction_id
from runtime_observability import event
from task_recovery import Recovery, RecoveryConflict, enabled
from worker_handoff import recovery_scanned
from worker_matrix_delivery import confirm_bound
from worker_matrix_raw import publish_raw_saved
from worker_runtime_config import refresh_worker_snapshot, project

PROMPTS = {"manager": "manager/AGENTS.md", "team_leader": "agent/leader.md", "worker": "agent/worker.md"}


def role_for(role):
    if role in ("leader", "team-leader"):
        return "team_leader"
    if role in ("standalone", "remote-member"):
        return "worker"
    if role not in PROMPTS:
        raise ValueError("unsupported member role")
    return role


def runtime(path, name):
    doc = yaml.safe_load(path.read_bytes())
    matrix = project(doc, "antigravity", name)["channels"]["matrix"]
    member = doc["member"]
    role = role_for(member["role"])
    if role != role_for(os.environ.get("AGENTTEAMS_AGENT_ROLE", "worker")):
        raise ValueError("member role mismatch")
    team = doc.get("team") or {}
    rooms = {}
    if member.get("personalRoomId"):
        rooms[member["personalRoomId"]] = "personal"
    if team.get("teamRoomId") and role != "manager":
        rooms[team["teamRoomId"]] = "team"
    agents = {m["matrixUserId"] for m in team.get("members", []) if m.get("matrixUserId")}
    return matrix, role, rooms, agents


def tool_environment(role, path):
    # Project only this member's application credentials to its tool process.
    env = {k: v for k, v in os.environ.items()
           if k.startswith(("AGENTTEAMS_", "TEAMHARNESS_")) or k == "PATH"}
    env.update(HOME="/home/member", AGENTTEAMS_AGENT_ROLE=role)
    token = Path(env.get("AGENTTEAMS_AUTH_TOKEN_FILE") or "/var/run/secrets/agentteams/token")
    if token.is_file():
        env["AGENTTEAMS_AUTH_TOKEN"] = token.read_text().strip()
        env.pop("AGENTTEAMS_AUTH_TOKEN_FILE", None)
    os.chown(path, 0, account.TOOL_UID)
    path.chmod(0o640)
    return env


class Bridge:
    def __init__(self, db, login):
        self.db = db
        self.login = login
        db.execute("CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT)")
        self.admitted = set()

    def get(self, key):
        row = self.db.execute("SELECT v FROM state WHERE k=?", (key,)).fetchone()
        return row[0] if row else None

    def save(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, value))
        self.db.commit()

    def run(self, key, text, env, cancelled=lambda: False):
        role = env["AGENTTEAMS_AGENT_ROLE"]
        instructions = (Path("/opt/agentteams/plugins/teamharness/prompts") / PROMPTS[role]).read_text()
        start = time.monotonic()
        with self.login.lock:
            if not account.signed_in():
                raise acp.LoginRequired()
            epoch = self.login.epoch
        session_key = "session/" + str(epoch) + "/" + role + "/" + key
        ref, answer, usage = acp.turn(instructions + "\n" + text, env["TEAMHARNESS_WORKSPACE"],
                                      env, self.get(session_key),
                                      lambda: self.login.epoch != epoch or cancelled())
        if self.login.epoch != epoch:
            raise InterruptedError()
        self.save(session_key, ref)
        event("antigravity.turn", role=role, elapsed_ms=int((time.monotonic() - start) * 1000),
              usage_available=bool(usage))
        return answer

    def chat(self, client, msg, env):
        room, source = msg["room_id"], msg["event_id"]
        key = "event/" + room + "/" + source
        answer = self.get(key)
        if answer == "":
            return
        if answer is None:
            # Reserve before invoking any side-effecting tool. Do not repeat
            # a previously interrupted tool call after a process failure.
            self.save(key, "Interrupted. Please review task state before retrying.")
            context = dict(env, TEAMHARNESS_LEADER_REPLY=json.dumps([room, source]))
            if env["AGENTTEAMS_AGENT_ROLE"] == "manager":
                context["AT_PRIVATE_RECIPIENT"] = msg["sender"]
            answer = self.run(msg.get("coordination_session") or room,
                              f"Room {room}, sender {msg['sender']}\n{msg['body']}", context)
            self.save(key, answer)
        client.send_text(room, answer, source, transaction_key=key)
        self.save(key, "")

    def tasks(self, recovery, client, own, env):
        snapshot = recovery.discover()
        for entry in snapshot["tasks"]:
            try:
                claimed = recovery.claim(snapshot, entry)
            except RecoveryConflict:
                continue
            task, team = claimed["task"], entry["team_id"]
            tid, identity = task["task_id"], task["execution"]
            if (identity["state"] != "active" or identity["runtime"] != "antigravity"
                    or identity["instance_id"] != snapshot["instance_id"]
                    or identity["process_id"] != recovery.process):
                continue
            admission = (team, tid, identity["generation"])
            if (identity.get("checkpoint") or {}).get("delivery") == "pending":
                answer = claimed["saved_result"]
            else:
                if admission in self.admitted or task["status"] in {"submitted", "completed"}:
                    continue
                self.admitted.add(admission)
                prompt = recovery.resume_text({**task, "team_id": team, "spec": claimed["spec"]})
                def stopped():
                    current = recovery.current(tid, team)
                    now = (current or {}).get("execution", {})
                    return any(now.get(k) != identity[k] for k in ("generation", "instance_id", "process_id"))
                answer = self.run("task/" + json.dumps(admission), prompt, env, stopped)
                task, answer = recovery.prepare_reply(tid, team, answer)
                identity = task["execution"]

            def bind(checkpoint):
                saved = recovery.checkpoint(tid, team, checkpoint)["execution"]
                confirm_bound(saved, identity, "antigravity", checkpoint)

            sent = publish_raw_saved(client, task["room_id"], answer, identity["checkpoint"],
                                     own, bind, legacy_transaction_id=matrix_transaction_id)
            recovery.delivered(tid, team, sent)

    def poll(self, path, name):
        refresh_worker_snapshot(path, os.environ["AGENTTEAMS_STORAGE_PREFIX"], name,
                                lambda p: runtime(p, name))
        matrix, role, rooms, agents = runtime(path, name)
        own = matrix["userId"]
        env = tool_environment(role, path)
        env["AGENTTEAMS_MATRIX_USER_ID"] = own
        client = MatrixClient(matrix["homeserver"], matrix["accessToken"])
        if client.request("GET", "/_matrix/client/v3/account/whoami").get("user_id") != own:
            raise ValueError("Matrix identity mismatch")
        if enabled():
            self.tasks(Recovery(device_delivery=True), client, own, env)
        since = self.get("cursor/" + own)
        payload = client.sync(since, 8000)
        client.fill_timeline_gaps(payload, since, rooms)
        admin = "@" + os.getenv("AGENTTEAMS_ADMIN_USER", "admin") + ":" + os.environ["AGENTTEAMS_MATRIX_DOMAIN"]
        recovery_scanned()
        (account.CONTROL / "matrix").touch()
        for msg in matrix_events(payload, rooms, own, agents):
            if role == "manager" and msg["sender"] != admin:
                continue
            if enabled() and msg.get("coordination_session", "").startswith("coordination-task:"):
                continue
            if msg.get("kind") == "text":
                self.chat(client, msg, env)
        self.save("cursor/" + own, payload["next_batch"])


def main():
    account.prepare()
    Path(account.SOCKET).unlink(missing_ok=True)
    with socketserver.UnixStreamServer(account.SOCKET, account.Handler) as server:
        server.login = account.Login()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        bridge = Bridge(sqlite3.connect(account.STATE / "state.db"), server.login)
        while True:
            try:
                with server.login.lock:
                    ready = account.signed_in()
                    if not ready:
                        (account.CONTROL / "matrix").unlink(missing_ok=True)
                if ready:
                    bridge.poll(Path(os.environ["TEAMHARNESS_RUNTIME_CONFIG"]), os.environ["AGENTTEAMS_WORKER_NAME"])
                    continue
            except Exception as error:
                event("antigravity.paused", reason=type(error).__name__)
            time.sleep(5)


if __name__ == "__main__":
    main()
