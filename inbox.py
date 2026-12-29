"""Use Core's durable Matrix consumer and dispatch retained work by session."""
import re
import threading
from urllib.parse import quote

from agentteams_receipts import Receipts, completed_turns
from leader_room_input import is_leader_intake, managed_leader_room_input, leader_result, triage_prompt
from matrix_channel import matrix_events, matrix_transaction_id
from runtime_hitl import attention_answer
from runtime_observability import event
from task_coordination import include_task_rooms, requires_room_history
from task_recovery import RecoveryConflict
from turn import Retired, is_phase
from controls import Stopped, reply_fields
from worker_handoff import recovery_scanned
from worker_matrix_delivery import confirm_bound
from worker_matrix_history import history_blocking
from worker_matrix_raw import RawWorkerSync, publish_raw_saved, require_unencrypted_room
from worker_matrix_state import WorkerMatrix, matrix_event_key


class Sessions:
    """The inbox owns the queue. Reserve only the oldest eligible item per key."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}

    def submit(self, key, callback, *args):
        with self.lock:
            if key in self.active:
                return False
            def work():
                try:
                    callback(*args)
                except Exception as error:
                    event("antigravity.dispatch_failed", reason=type(error).__name__)
                finally:
                    with self.lock:
                        del self.active[key]
            thread = threading.Thread(target=work, daemon=True)
            self.active[key] = thread
            thread.start()
            return True


def invites(client, batch, own, trusted):
    for room, data in batch.get("rooms", {}).get("invite", {}).items():
        for item in data.get("invite_state", {}).get("events", []):
            if (item.get("type") == "m.room.member" and item.get("state_key") == own
                    and item.get("sender") in trusted and item.get("content", {}).get("membership") == "invite"):
                client.request("POST", "/_matrix/client/v3/join/" + quote(room, safe=""), {})
                break


def private_owner(client, room, own, manager):
    base = "/_matrix/client/v3/rooms/" + quote(room, safe="")
    events = client.request("GET", base + "/state")
    state = {item.get("type"): item for item in events if item.get("state_key") == ""}
    if any(state.get(kind, {}).get("sender") != own for kind in ("m.room.create", "room.meta")):
        return
    info = state["room.meta"]["content"]
    if info.get("roomKind") == "assistant_topic" and info.get("assistantId") == own and info.get("conversationId"):
        owner = info.get("ownerId")
    elif (manager and info.get("roomKind") == "direct_room" and info.get("managerName")
          and (info.get("manager") or {}).get("userId") == own):
        owner = (info.get("admin") or {}).get("userId")
    else:
        return
    if isinstance(owner, str) and owner.startswith("@") and owner != own:
        if set(client.request("GET", base + "/joined_members").get("joined", {})) == {own, owner}:
            return owner


def parse(room, raw, rooms, own, agents, transport, *, leader=False, intake=False):
    sender, content = raw.get("sender"), raw.get("content") or {}
    if not sender or (raw.get("unsigned") or {}).get("redacted_because"):
        return
    if ("org.agentteams.approval" in content
            or "com.agentteams.control" in content or "m.new_content" in content
            or re.match(r"^(?:@\S+\s+)*[/]agentteams-approval\b", str(content.get("body", "")).strip())):
        return
    task_reply = "com.agentteams.answer" in content
    if task_reply and (not intake or not attention_answer(content) or "org.agentteams.coordination" in content):
        return
    if "org.agentteams.coordination" in content:
        from task_coordination import notification, IgnoredNotification
        try:
            packet = notification(content, room, sender, own, event_id=raw["event_id"])
        except IgnoredNotification:
            return
        if not packet:
            return
        meta = packet["meta"]["teamharness_coordination"]
        assignment = meta["kind"] == "task_assigned"
        return ("task_notification" if assignment else "message", meta.get("task_id") if assignment else None,
                dict(room_id=room, event_id=raw["event_id"], sender=sender, body=packet["text"],
                     coordination_session=packet["session_id"], _task_protocol_meta=packet["meta"]))
    if sender == own or room not in rooms or raw.get("type") != "m.room.message":
        return
    # Worker rooms accept unmentioned human messages under the DM policy,
    # but only private conversations can use two-member DirectRun controls.
    direct = rooms[room] in ("personal", "worker")
    policy = (transport.get("dm") or {}).get("policy") if direct else transport.get("groupPolicy")
    allowed = (transport.get("dm") or {}).get("allowFrom", []) if direct else transport.get("groupAllowFrom", [])
    if policy == "disabled" or (policy and policy != "open" and sender not in allowed and "*" not in allowed):
        return
    if task_reply:
        # Only the durable task consumer owns attention replies. Never send
        # them to the model or steal answers from native permission waiters.
        answer = content["com.agentteams.answer"]
        if (not direct and sender not in agents and answer.get("agent_id") in (None, own)
                and answer.get("kind") in (None, "ask_user")):
            return "context", None, None
        return
    if leader:
        return "message", None, dict(room_id=room, event_id=raw["event_id"], sender=sender,
                                    body=triage_prompt(room, raw["event_id"], content["body"]), _leader_intake=True)
    payload = {"rooms": {"join": {room: {"timeline": {"events": [raw]}}}}}
    messages = matrix_events(payload, {room: "personal" if direct else rooms[room]}, own, agents)
    if messages:
        if sender not in agents and (direct or own in (content.get("m.mentions") or {}).get("user_ids", [])):
            messages[0]["_addressed"] = True
        if rooms[room] == "personal" and sender not in agents:
            messages[0]["_direct_agent"] = own
        return "message", None, messages[0]


class Managed:
    def __init__(self, bridge, client, own):
        self.bridge, self.client, self.own = bridge, client, own
        self.matrix = WorkerMatrix("antigravity", device_delivery=True)
        self.matrix.start()
        self.receiver = RawWorkerSync(self.matrix, client, own, self.classify, self.observe,
                                      event_types=("m.room.message", "org.agentteams.coordination"),
                                      leader_intake=self.leader_intake)

    def observe(self, payload):
        dm = self.transport.get("dm") or {}
        trusted = self.agents | (set(dm.get("allowFrom") or []) if dm.get("policy") != "disabled" else set())
        invites(self.client, payload, self.own, trusted)
        joined = self.client.request("GET", "/_matrix/client/v3/joined_rooms")["joined_rooms"]
        self.joined = set(joined)
        include_task_rooms(self.rooms, self.joined)
        if self.role == "team_leader":
            for room in self.joined.difference(self.rooms):
                if owner := private_owner(self.client, room, self.own, False):
                    self.rooms[room] = "personal"
                    self.owners[room] = owner
        return self.joined.intersection(self.rooms)

    def classify(self, room, raw):
        if room in self.owners and raw.get("sender") not in (self.own, self.owners[room]):
            return
        row = parse(room, raw, self.rooms, self.own, self.agents, self.transport, intake=True)
        return row[:2] if row else None

    def leader_intake(self, room, raw):
        if self.role != "team_leader" or self.rooms.get(room) != "team":
            return False
        content = raw.get("content") or {}
        if "com.agentteams.answer" in content or "org.agentteams.approval" in content:
            return False
        rule = self.transport.get("groupPolicy")
        allowed = self.transport.get("groupAllowFrom") or []
        if rule == "open" or (rule == "allowlist" and (raw["sender"] in allowed or "*" in allowed)):
            return bool(managed_leader_room_input(room, raw, self.own))
        return False

    def poll(self, rooms, agents, transport, env):
        self.rooms, self.agents, self.transport = rooms, agents, transport
        self.owners = {}
        self.role = env["AGENTTEAMS_AGENT_ROLE"]
        snapshot, _ = self.receiver.poll(1000)
        self.bridge.sessions.submit("dispatch", self.dispatch, snapshot, env, dict(self.rooms), set(self.joined))
        self.bridge.sessions.submit("discovery", self.discover, env)
        if getattr(self, "scanned", False):
            recovery_scanned()

    def discover(self, env):
        recovery = self.matrix.recovery
        snapshot = recovery.discover()
        self.scanned = True
        for entry in snapshot["tasks"]:
            task = entry["task"]
            key = ("task", entry["team_id"], task["task_id"])
            self.bridge.sessions.submit(key, self.bridge.tasks, recovery, self.client,
                                        self.own, env, {**snapshot, "tasks": [entry]})

    def dispatch(self, snapshot, env, rooms, joined):
        selected = set()
        snapshot = self.matrix.recover_group_controls(snapshot)
        for row in self.matrix.pending(snapshot, on_unavailable=lambda *_: event("matrix.deferred")):
            room = row["room_id"]
            key = matrix_event_key(room, row["event_id"])
            if room not in joined or room not in rooms or row["intent"] == "control":
                continue
            try:
                if history_blocking(snapshot, room, row) and requires_room_history(row, self.own):
                    continue
                raw = {**row["input"], "event_id": row["event_id"]}
                if room in self.owners and raw.get("sender") not in (self.own, self.owners[room]):
                    continue
                parsed = parse(room, raw, rooms, self.own, self.agents, self.transport,
                               leader=is_leader_intake(row))
                if not parsed or parsed[0] != row["intent"]:
                    continue
                intent, tid, msg = parsed
                if intent == "task_notification":
                    work = row.get("work") or {}
                    if work.get("task_id") == tid and not row.get("native_commit"):
                        self.bridge.assignments[work["team_id"], tid] = msg
                    continue
                if not msg.get("coordination_session") and rooms[room] not in ("personal", "worker"):
                    with self.bridge.lock:
                        active = [run for run in self.bridge.task_runs.values() if run.msg["room_id"] == room]
                    if len(active) > 1:
                        continue
                    if active:
                        import yaml
                        from pathlib import Path
                        config = yaml.safe_load(Path(env["TEAMHARNESS_RUNTIME_CONFIG"]).read_bytes())
                        if active[0].offer(self.matrix, config, key, msg):
                            continue
                session = msg.get("coordination_session") or room
                if session in selected:
                    continue
                selected.add(session)
                self.bridge.sessions.submit(("message", session), self.message, key, session, msg, env)
            except Exception as error:
                event("matrix.deferred", reason=type(error).__name__)

    def message(self, key, session, msg, env):
        matrix, client = self.matrix, self.client
        room = msg["room_id"]
        require_unencrypted_room(client, room)
        claim = matrix.message_claim(key)
        identity = claim["identity"]
        if claim["recovery"] == "resume":
            text = msg["body"]
            if claim["execution"].get("checkpoint"):
                text += "\n" + claim["resume_text"]
            def stopped():
                try:
                    matrix.message_current(identity)
                    return False
                except RecoveryConflict:
                    return True
            try:
                answer = self.bridge.run(session, text, env, stopped, client=client, msg=msg,
                                         identity=identity, owner=matrix)
            except Stopped:
                return
            except Retired:
                matrix.message_save_reply(identity, "NO_REPLY")
                return matrix.message_complete(identity)
            claim = matrix.message_save_reply(identity, answer)
        elif claim["recovery"] == "deliver":
            answer = claim["saved_result"]
        else:
            return
        packet = msg.get("_task_protocol_meta", {}).get("teamharness_coordination", {})
        if packet.get("kind") == "assistant_digest":
            return matrix.message_cancel(identity)
        if msg.get("_leader_intake"):
            # Apply the shared delivery policy to both fresh and recovered replies.
            answer = leader_result(answer, allow_unmarked=True)
            if answer == "NO_REPLY":
                return matrix.message_complete(identity)
        if answer.strip() == "NO_REPLY":
            from mcp.common.task_native import invoke
            if is_phase(packet):
                status = invoke(dict(operation="admit_event", action="retry", eventId=packet["id"],
                                     nativeEventId=msg["event_id"]))
                if not any(status.get(k) is True for k in ("settled", "retry_queued", "reused", "replaced", "failed")):
                    raise RecoveryConflict("Unconfirmed phase")
            return matrix.message_complete(identity)

        def bind(checkpoint):
            saved = matrix.message_checkpoint(identity, checkpoint)
            confirm_bound(saved["execution"], identity, "antigravity", checkpoint)
        content = reply_fields(msg)
        sent = publish_raw_saved(client, room, answer, claim["execution"]["checkpoint"],
                                 self.own, bind, content=content, legacy_transaction_id=matrix_transaction_id)
        matrix.message_delivered(identity, sent)


def direct(bridge, client, own, rooms, agents, matrix, admin, env, workspace):
    """Journal the Manager's source before advancing its Matrix cursor."""
    receipts = Receipts(workspace)
    cursor = "cursor/" + own
    since = bridge.get(cursor)
    batch = client.sync(since, 1000)
    invites(client, batch, own, {admin})
    pending = receipts.pending_direct(own)
    candidates = set(batch.get("rooms", {}).get("join", {})) | {row[0] for row in pending}
    owners = {room: admin for room in rooms}
    for room in candidates.difference(rooms):
        if owner := private_owner(client, room, own, True):
            owners[room] = owner
            rooms[room] = "personal"
    client.fill_timeline_gaps(batch, since, rooms)
    completed = completed_turns(batch, own)
    for room, data in batch.get("rooms", {}).get("join", {}).items():
        if room not in rooms:
            continue
        for raw in data.get("timeline", {}).get("events", []):
            if not raw.get("event_id") or raw.get("sender") != owners[room]:
                continue
            if (room, raw["event_id"]) in completed or receipts.was_completed(room, raw["event_id"]):
                receipts.finish_direct(own, room, raw["event_id"])
                continue
            parsed = parse(room, raw, rooms, own, agents, matrix)
            if parsed:
                require_unencrypted_room(client, room)
                receipts.start_direct(own, room, raw["event_id"], owners[room])
                receipts.acknowledge_inbox(room, raw["event_id"])
    bridge.save(cursor, batch["next_batch"])
    receipts.flush_inbox(client.request)
    bridge.sessions.submit("receipts", receipts.flush, client.request)
    def deliver(room, source):
        path = "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/event/" + quote(source, safe="")
        raw = client.request("GET", path)
        if raw.get("room_id") != room or raw.get("event_id") != source or raw.get("sender") != owners[room]:
            raise RecoveryConflict("untrusted direct source")
        parsed = parse(room, raw, rooms, own, agents, matrix)
        if parsed:
            require_unencrypted_room(client, room)
            path = "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/joined_members"
            if set(client.request("GET", path).get("joined", {})) != {own, owners[room]}:
                raise RecoveryConflict("not a private Manager room")
            bridge.chat(client, parsed[2], env)
            receipts.enqueue(room, source, "completed")
            receipts.flush(client.request)
        receipts.finish_direct(own, room, source)
    selected = set()
    for room, source, sender in receipts.pending_direct(own):
        if room in rooms and room not in selected and sender == owners[room]:
            selected.add(room)
            bridge.sessions.submit(("direct", room), deliver, room, source)
