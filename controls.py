"""Run-scoped Matrix controls. Only acknowledge a supplement after native persistence."""
import json
import time
import uuid
from pathlib import Path
from threading import Lock

from direct_run import DirectRun
from run_file_activity import FileActivity

from group_matrix import GroupRun
from mcp.common import task_cli, task_receipt
from run_progress import progress_text, progress_value
from runtime_control import admit_native_supplement, retire_native_supplement, task_supplement
from runtime_observability import event
from task_recovery import RecoveryConflict


class Stopped(InterruptedError):
    pass


def reply_fields(msg):
    parent = msg.get("_supplement") or msg["event_id"]
    content = {"m.relates_to": {"m.in_reply_to": {"event_id": parent}}}
    if msg.get("_run_id"):
        content["org.agentteams.run_id"] = msg["_run_id"]
        if msg.get("_supplement"):
            content["org.agentteams.run"] = dict(version="1", run_id=msg["_run_id"], supplement_event_id=parent)
    return content


def tool_preview(name, args, result, failed):
    # Display aliases never change native permission, journal or trace keys.
    label = {"task": "teamharness.task", "write_text": "write_file",
             "read_text": "read_file", "run_python": "execute_command"}.get(name, name)
    if name == "run_python" and isinstance(args.get("script"), str):
        args = dict(args, command="python -IB " + args["script"])
    fields = progress_value(args)
    if fields.get("truncated") is True and isinstance(fields.get("preview"), str):
        for key in ("path", "command", "action", "taskId"):
            if isinstance(args.get(key), str) and len(args[key]) <= 512:
                fields[key] = progress_text(args[key])
        fields = progress_value({k: v for k, v in fields.items() if k != "preview"} |
                                {"preview": fields.get("preview", "").encode()[:1200].decode(errors="ignore")})
    if name in ("read_text", "write_text") and isinstance(fields.get("path"), str):
        # Keep the expanded path in the details and the filename in narrow cards.
        fields = progress_value(dict(fields, filePath=Path(fields["path"]).name[:160]))
    if isinstance(result, list):
        if name in ("read_text", "write_text", "run_python", "execute_command") and len(result) == 1 and isinstance(result[0], dict):
            result = result[0].get("text", "")
        else:
            result = dict(content=result, isError=bool(failed))
    return label, fields, progress_value(result)


class Controls:
    def __init__(self, client, msg, identity, owner, receipts=None):
        self.client, self.msg = client, msg
        self.run = uuid.uuid4().hex
        self.identity, self.owner = identity, owner
        self.task = identity if identity and "task_id" in identity else None
        if self.task:
            from runtime_control import task_run_id
            self.run = task_run_id(self.task["team_id"], self.task["task_id"], self.task["generation"])
        self.group = None
        self.waiting = []
        self.ordinary = set()
        self.closed = False
        self.inflight = 0
        self.tool_events = {}
        self.stop = None
        self.lock = Lock()
        self.receipts = receipts
        self.files = FileActivity()
        self.output = None
        self.preview = self.supplement = None
        self.revision = self.next_flush = 0
        self.last = ""

    def __enter__(self):
        if self.msg.get("_direct_agent") and not self.task:
            self.group = DirectRun(self.client, self.msg, self.run, self.receipts)
        elif self.identity:
            self.group = GroupRun.start("antigravity", self.msg["room_id"], self.msg["sender"],
                                        self.run, request=self.client.request, task=self.task)
        return self

    def poll(self, *, force=False):
        with self.lock:
            return self._poll(force)

    def _poll(self, force):
        if self.group and not self.stop:
            for control in self.group.poll(force=force):
                if control["action"] == "stop" and not self.stop:
                    self.stop = control
                elif control["action"] == "steer":
                    self.waiting.append(control)
                else:
                    self.group.settle(control, "rejected", "run_ending")
        return self.stop is not None

    def offer(self, matrix, config, key, msg):
        """Serialize directed Task inputs with ACP, never start a competing room turn."""
        if not task_supplement(config, {**self.task, "room_id": self.msg["room_id"]}, msg):
            return False
        with self.lock:
            if self.closed:
                return False
            if key not in self.ordinary and admit_native_supplement(matrix, key):
                self.waiting.append(dict(sender=msg["sender"], event_id=msg["event_id"],
                                         body=msg["body"], ordinary=key))
                self.ordinary.add(key)
            return True

    def begin_batch(self):
        with self.lock:
            self.inflight = len(self.waiting)
            self.msg["_supplement"] = self.supplement = self.waiting[-1]["event_id"]
            self.preview, self.last, self.next_flush = None, "", 0
            return self.inputs()

    def inputs(self):
        return json.dumps([dict(sender=c["sender"], event_id=c["event_id"], body=c["body"])
                           for c in self.waiting], ensure_ascii=False)

    def accepted(self, count, ref=None, proof=None):
        with self.lock:
            for item in self.waiting[:count]:
                key = item.get("ordinary")
                if key:
                    matrix = self.receipts.managed.matrix
                    view = matrix.native_input(key)
                    if not matrix.native_current(view, ref, proof):
                        view = matrix.native_committed(key, view, ref, proof)
                        if not matrix.native_current(view, ref, proof):
                            raise RecoveryConflict("supplement persistence unconfirmed")
                    retire_native_supplement(matrix, key)
                else:
                    self.group.settle(item, "accepted")
            del self.waiting[:count]
            self.inflight = 0

    def __exit__(self, kind, exc, tb):
        with self.lock:
            self.closed = True
        if exc or self.msg.get("_silent"):
            self.end("cancelled" if self.stop else "failed" if exc else "quiet")
        if not self.group:
            return
        status = "completed" if not exc else "failed"
        try:
            for control in self.waiting:
                if control.get("ordinary"):
                    continue  # still pending in the durable inbox
                self.group.settle(control, "rejected", "run_ending")
            if self.stop and isinstance(exc, InterruptedError):
                try:
                    if self.task:
                        tid = self.task["task_id"]
                        result = task_cli.run(dict(action="submit", taskId=tid, team=self.task["team_id"],
                                               status="BLOCKED", summary="An authorized operator stopped the execution."))
                        if (not task_receipt.task_receipt(result, tid, "submit")
                                or result["task"].get("resultStatus") != "BLOCKED"):
                            raise RecoveryConflict("task stop unconfirmed")
                    elif self.owner:
                        self.owner.message_cancel(self.identity)
                except Exception:
                    self.group.settle(self.stop, "rejected", "task_report_unconfirmed")
                    raise
                self.group.settle(self.stop, "stopped")
                status = "stopped"
                raise Stopped() from exc
        finally:
            self.group.close(status)

    def send(self, block, body, txn, original=None, **flags):
        run = {"version": "1", "run_id": self.run, "blocks": [block]}
        if self.supplement:
            run["supplement_event_id"] = self.supplement
        content = {"msgtype": "m.notice", "body": body, "org.agentteams.progress_only": True,
                   "m.mentions": {"user_ids": []}, "org.agentteams.run": run, **flags}
        parent = self.supplement or self.msg["event_id"]
        if parent.startswith("$"):
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": parent}}
        if original:
            content = {**content, "m.new_content": content,
                       "m.relates_to": {"rel_type": "m.replace", "event_id": original}}
        try:
            sent = self.client.send_content(self.msg["room_id"], content, f"{self.run}/{txn}")
            if isinstance(sent, str) and sent.startswith("$"):
                return sent
        except Exception as error:
            event("antigravity.progress_failed", reason=type(error).__name__)

    def end(self, kind):
        if self.preview or self.tool_events:
            text = {"failed": "本轮执行已中断", "cancelled": "本轮已停止", "quiet": "本轮已结束"}[kind]
            self.send(dict(type="error", payload=dict(kind=kind), message=text), text, "end/" + kind)

    def stream(self, parts, *, final=False):
        # ACP can replay historical chunks on load. Only live, public answers
        # from addressed conversations are eligible for a preview.
        if (self.task or len(self.waiting) > self.inflight or self.msg.get("_leader_intake") or self.msg.get("_task_protocol_meta")
                or not self.msg.get("_addressed") or (not final and time.monotonic() < self.next_flush)):
            return
        text = "".join(parts).strip()
        if (not text or any(marker.startswith(text) or text.startswith(marker)
                            for marker in ("NO_REPLY", "PUBLIC_REPLY", "[secure_input:"))
                or "[secure_input:" in text):
            return
        body = progress_text(text)
        if body == self.last or (final and not self.preview):
            return
        self.revision += 1
        sent = self.send(dict(type="text", text=body), body, f"preview/{self.revision}", self.preview,
                         **{"org.agentteams.answer_preview": True, "org.agentteams.streaming": True})
        self.next_flush = time.monotonic() + 1
        if sent:
            self.preview = self.preview or sent
            self.last = body

    def progress(self, name, key, args, started, result=None, failed=False):
        meta = self.msg.get("_task_protocol_meta") or {}
        if (self.msg.get("_leader_intake") or name == "antigravity_member" or meta.get("private_inspection")
                or (meta.get("teamharness_coordination") or {}).get("kind") == "assistant_digest"):
            return
        status = "failed" if failed else ("running" if result is None else "succeeded")
        display, fields, preview = tool_preview(name, args, result, failed)
        if name == "write_text" and self.output and isinstance(args.get("path"), str):
            if Path(args["path"]).is_relative_to(Path(self.output) / ".scratch"):
                display = "write_text"  # Private draft bookkeeping is not an output edit.
        block = dict(type="tool_call", tool_name=display, tool_call_id=key, status=status,
                     started_at=started, arguments=fields)
        if name == "invoke_subagent":
            state = {"running": "creating", "succeeded": "created", "failed": "failed"}[status]
            block.update(subagent_action="spawn_agent", subagents=[dict(
                id=key, name=fields.get("Role", ""), task=fields.get("TypeName", ""), status=state)])
        if status != "running":
            block.update(finished_at=int(time.time()*1000), result=preview)
        if self.output and name == "write_text":
            path = Path(args.get("path") or "")
            root = Path(self.output)
            if root.is_absolute() and path.is_relative_to(root) and path != root and not any(
                    part.startswith(".") for part in path.relative_to(root).parts):
                info = self.files.snapshot(str(path), root, args if block["arguments"].get("truncated") else None)
                if info:
                    block["file_activity"] = info
        if self.output:
            self.files.observe(block, self.output, command=name in ("run_python", "execute_command"))
        label = name
        if name == "task" and isinstance(args.get("action"), str):
            label += " · " + args["action"][:48]
        elif name in ("read_text", "write_text", "run_python"):
            target = args.get("path") or args.get("script")
            if isinstance(target, str):
                label += " · " + progress_text(Path(target).name[:120])
        sent = self.send(block, f"{label} · {status}", f"{key}/{status}", self.tool_events.get(key))
        if sent:
            self.tool_events.setdefault(key, sent)
