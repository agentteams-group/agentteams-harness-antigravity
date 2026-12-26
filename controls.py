"""Run-scoped Matrix controls. Only acknowledge a supplement after native persistence."""
import json
import time
import uuid

from group_matrix import GroupRun
from mcp.common import task_cli, task_receipt
from run_progress import progress_value
from runtime_observability import event
from task_recovery import RecoveryConflict


class Stopped(InterruptedError):
    pass


class Controls:
    def __init__(self, client, msg, identity, owner):
        self.client, self.msg = client, msg
        self.run = uuid.uuid4().hex
        self.identity, self.owner = identity, owner
        self.task = identity if identity and "task_id" in identity else None
        self.group = None
        self.waiting = []
        self.stop = None

    def __enter__(self):
        if self.identity:
            self.group = GroupRun.start("antigravity", self.msg["room_id"], self.msg["sender"],
                                        self.run, request=self.client.request, task=self.task)
        return self

    def poll(self):
        if self.group and not self.stop:
            for control in self.group.poll():
                if control["action"] == "stop" and not self.stop:
                    self.stop = control
                elif control["action"] == "steer":
                    self.waiting.append(control)
                else:
                    self.group.settle(control, "rejected", "run_ending")
        return self.stop is not None

    def inputs(self):
        return json.dumps([dict(sender=c["sender"], event_id=c["event_id"], body=c["body"])
                           for c in self.waiting], ensure_ascii=False)

    def accepted(self, count):
        for item in self.waiting[:count]:
            self.group.settle(item, "accepted")
        del self.waiting[:count]

    def __exit__(self, kind, exc, tb):
        if not self.group:
            return
        status = "completed" if not exc else "failed"
        try:
            for control in self.waiting:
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
                    else:
                        self.owner.message_cancel(self.identity)
                except Exception:
                    self.group.settle(self.stop, "rejected", "task_report_unconfirmed")
                    raise
                self.group.settle(self.stop, "stopped")
                status = "stopped"
                raise Stopped() from exc
        finally:
            self.group.close(status)

    def progress(self, name, key, args, started, result=None, failed=False):
        meta = self.msg.get("_task_protocol_meta") or {}
        if (self.msg.get("_leader_intake") or name == "antigravity_member" or meta.get("private_inspection")
                or (meta.get("teamharness_coordination") or {}).get("kind") == "assistant_digest"):
            return
        status = "failed" if failed else ("running" if result is None else "succeeded")
        block = dict(type="tool_call", tool_name=name, tool_call_id=key, status=status,
                     started_at=started, arguments=progress_value(args))
        if status != "running":
            block.update(finished_at=int(time.time()*1000), result=progress_value(result))
        content = {"msgtype": "m.text", "body": f"{name} · {status}", "org.agentteams.progress_only": True,
                   "m.mentions": {"user_ids": []},
                   "org.agentteams.run": {"version": "1", "run_id": self.run, "blocks": [block]}}
        if self.msg["event_id"].startswith("$"):
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": self.msg["event_id"]}}
        try:
            self.client.send_content(self.msg["room_id"], content, f"{self.run}/{key}/{status}")
        except Exception as error:
            event("antigravity.progress_failed", reason=type(error).__name__)
