"""Verify the pinned CLI's native records before acknowledging a Matrix source."""
import hashlib
import json
import re
import time

import account
from task_recovery import RecoveryConflict
from worker_matrix_state import matrix_event_key
from worker_sessions import WorkerSessions


def transcript(ref):
    if not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", ref):
        raise ValueError("invalid session identifier")
    path = account.ROOT / ".gemini/antigravity-cli/brain" / ref / ".system_generated/logs/transcript_full.jsonl"
    if path.resolve() != path:
        raise ValueError("unexpected transcript location")
    return path


def digest(ref):
    try:
        with transcript(ref).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def evidence(ref, marker, receipt=None):
    with transcript(ref).open("rb") as stream:
        proof = None
        for line in stream:
            if not line.endswith(b"\n"):
                continue
            row = json.loads(line)
            if row.get("status") != "DONE":
                continue
            text = row.get("content") or ""
            if row.get("type") == "USER_INPUT" and marker in text:
                proof = hashlib.sha256(line).hexdigest()
            elif proof and receipt and row.get("type") == "GENERIC":
                for raw in text.splitlines():
                    try:
                        value = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(value, dict) and value.get("receiptId") == receipt:
                        return proof
        if proof and not receipt:
            return proof
    raise RecoveryConflict("unconfirmed native history")


class Record:
    def __init__(self, msg, identity, owner, matrix):
        self.key = matrix_event_key(msg["room_id"], msg["event_id"])
        self.marker = "AgentTeams input " + self.key
        self.matrix = matrix if msg["event_id"].startswith("$") else None
        self.identity = identity
        self.sessions = None
        if identity:
            if "event_key" in identity:
                self.work = dict(kind="message", event_key=identity["event_key"])
                owner = owner.recovery
            else:
                self.work = dict(kind="task", team_id=identity["team_id"], task_id=identity["task_id"])
            self.sessions = WorkerSessions("antigravity", recovery=owner)
            self.view = self.sessions.load(self.work)

    def resume(self, ref):
        if not ref or not (actual := digest(ref)):
            return None
        if self.sessions and self.view.get("cache") and not self.sessions.usable(self.view, ref, actual):
            return None
        return ref

    def checkpoint(self):
        if self.sessions:
            updated = self.sessions.load(self.work)
            if updated["config_generation"] != self.view["config_generation"]:
                raise RecoveryConflict("configuration changed")
            self.view = updated

    def commit(self, ref, terminal):
        proof = evidence(ref, self.marker, (terminal or {}).get("receiptId"))
        if self.matrix:
            view = self.matrix.native_input(self.key)
            if not self.matrix.native_current(view, ref, proof):
                view = self.matrix.native_committed(self.key, view, ref, proof)
                if not self.matrix.native_current(view, ref, proof):
                    raise RecoveryConflict("native commit not confirmed")
        if self.sessions:
            self.sessions.remember(self.work, self.view, self.identity, ref, digest(ref), int(time.time()) + 86400)
