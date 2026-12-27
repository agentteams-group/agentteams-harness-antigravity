"""Translate ACP one-shot permissions and questions into AgentTeams controls."""
import json
import re
import time
from urllib.parse import quote
import uuid

from runtime_control import approval_mode, group_control_allowed, mcp_approval
from runtime_hitl import approval_decision
from runtime_observability import event

ANSWER = "com.agentteams.answer"
APPROVAL = "org.agentteams.approval"
RUN = "org.agentteams.run"


def question_answers(answer, questions):
    rows = answer.get("responses")
    if not isinstance(rows, list) or len(rows) != len(questions):
        return
    result = []
    for q in questions:
        matches = [r for r in rows if isinstance(r, dict) and r.get("id") == q["id"]]
        if len(matches) != 1:
            return
        row = matches[0]
        values, custom = row.get("selected"), row.get("custom", "")
        if (not isinstance(values, list) or not isinstance(custom, str)
                or any(not isinstance(v, str) for v in values)
                or len(set(values)) != len(values)
                or len(custom) > 4096
                or (not q.get("multi_select") and len(values) > 1)
                or not set(values).issubset({o["id"] for o in q.get("options", [])})
                or (not values and not custom.strip())):
            return
        result.append(dict(id=q["id"], selected=values, custom=custom))
    return result


class Interaction:
    def __init__(self, client, room, own, sender, config, admin, cancelled=lambda: False):
        self.client, self.room, self.own = client, room, own
        self.sender, self.config, self.admin = sender, config, admin
        self.cancelled = cancelled
        self.seen = set()
        self.receipts = None

    def allowed(self, sender):
        if not sender or sender == self.own:
            return False
        team = self.config.get("team") or {}
        operator = (team.get("admin") or {}).get("matrixUserId") or self.admin
        if sender not in (operator, self.sender):
            return False
        path = "/_matrix/client/v3/rooms/" + quote(self.room, safe="") + "/joined_members"
        joined = self.client.request("GET", path).get("joined", {})
        if sender not in joined or self.own not in joined:
            return False
        if self.room == self.config["member"].get("personalRoomId"):
            return sender == self.admin or (sender == self.sender and
                not any(m.get("matrixUserId") == sender and m.get("role") != "human"
                        for m in team.get("members", [])))
        return group_control_allowed(self.config, self.sender, sender, joined)

    def wait(self, request, card, accept, timeout=300):
        deadline = time.monotonic() + timeout
        cursor = self.client.sync(None, 0)["next_batch"]
        def send(status):
            if self.receipts:
                terminal = "cancelled" if status == "pending" else status
                self.receipts.save_waiter(request, self.own, self.room, card(terminal), terminal)
            try:
                self.client.send_content(self.room, card(status), "agy/" + request + "/" + status)
            except Exception:
                # A lost acknowledgement may leave a visible pending card. Retry
                # only the saved terminal card on the next poll, never the callback.
                if self.receipts:
                    self.receipts.retired.add(request)
                raise
            if self.receipts and status != "pending":
                self.receipts.clear_waiter(request)
        send("pending")
        event("antigravity.waiting_user", request_id=request)
        status = "cancelled"
        try:
            while not self.cancelled() and time.monotonic() < deadline:
                batch = self.client.sync(cursor, 2000)
                self.client.fill_timeline_gaps(batch, cursor, {self.room: "personal"})
                cursor = batch["next_batch"]
                room = batch.get("rooms", {}).get("join", {}).get(self.room, {})
                for item in room.get("timeline", {}).get("events", []):
                    content = item.get("content") or {}
                    if (item.get("type") != "m.room.message" or not item.get("event_id")
                            or item.get("room_id", self.room) != self.room
                            or (item.get("unsigned") or {}).get("redacted_because")
                            or "m.new_content" in content or not isinstance(content.get(ANSWER), dict)):
                        continue
                    outcome = accept(content)
                    if outcome and self.allowed(item.get("sender")):
                        if self.cancelled() or time.monotonic() >= deadline:
                            break
                        status, value = outcome
                        return value
            if time.monotonic() >= deadline:
                status = "expired"
        finally:
            send(status)
            event("antigravity.decision", request_id=request, status=status)

    def permission(self, data):
        tool = data.get("toolCall") or {}
        args, call = tool.get("rawInput"), tool.get("toolCallId")
        if (tool.get("name") != "call_mcp_tool" or not isinstance(args, dict)
                or tool.get("args") != args or args.get("ServerName") != "team"
                or not isinstance(call, str) or not call or call in self.seen
                or not re.fullmatch(r"[\w.-]+", str(args.get("ToolName", "")))
                or not isinstance(args.get("Arguments"), dict)):
            return None
        self.seen.add(call)
        choices = {o["kind"]: o["optionId"] for o in data.get("options", [])}
        if not choices.get("allow_once") or self.cancelled():
            return None
        name = args["ToolName"]
        policy = (mcp_approval(self.config, name[7:]) if name.startswith("remote_") else approval_mode(self.config))
        if name == "ask_human" or policy == "allow":
            return choices["allow_once"]
        request, context = uuid.uuid4().hex, uuid.uuid4().hex
        params = json.dumps(args["Arguments"], ensure_ascii=False)
        if len(params.encode()) > 24000:
            return None
        info = dict(version=1, runtime="antigravity", request_id=request,
                    context_id=context, reply_format=ANSWER, tool_name=name, parameters=params,
                    expires_at=int(time.time() * 1000) + 300000,
                    risk_details="Approve this TeamHarness call once.")
        def card(status):
            return {"msgtype": "m.text", "body": f"{name} · {status}", APPROVAL: dict(info, status=status)}
        def accept(content):
            result = approval_decision(content, self.own)
            if result and result[:2] == (request, context):
                return ("approved", choices["allow_once"]) if result[2] else ("rejected", choices.get("reject_once"))
        return self.wait(request, card, accept)

    def ask(self, question=None, options=None, *, multi_select=False, questions=None):
        if questions is None:
            questions = [dict(question=question, options=[] if options is None else options,
                              multi_select=multi_select)]
        elif question is not None or options is not None or multi_select is not False:
            raise ValueError("mixed question formats")
        if not isinstance(questions, list) or not 1 <= len(questions) <= 8:
            raise ValueError("invalid question count")
        rows = []
        for index, item in enumerate(questions):
            if not isinstance(item, dict) or set(item) - {"question", "options", "multi_select"}:
                raise ValueError("invalid question fields")
            text, labels, multi = item.get("question"), item.get("options", []), item.get("multi_select", False)
            if (not isinstance(text, str) or not text.strip() or len(text) > 4096
                    or not isinstance(multi, bool) or not isinstance(labels, list) or len(labels) > 12
                    or any(not isinstance(x, str) or not x.strip() or len(x) > 256 for x in labels)
                    or len(set(labels)) != len(labels)):
                raise ValueError("invalid question")
            rows.append(dict(id="q" if len(questions) == 1 else f"q{index + 1}", question=text,
                             multi_select=multi, options=[dict(id=str(i), label=label)
                                                          for i, label in enumerate(labels)]))
        questions = rows
        question = "\n".join(q["question"] for q in questions)
        if len(json.dumps(questions, ensure_ascii=False).encode()) > 24000:
            raise ValueError("questions too large")
        request = uuid.uuid4().hex
        block = dict(type="confirmation", tool_name="ask_human", confirmation_id=request,
                     reply_format=ANSWER, questions=questions, expires_at=int(time.time()*1000)+300000)
        def card(status):
            return {"msgtype": "m.text", "body": question if status == "pending" else status,
                    RUN: {"version": "1", "run_id": getattr(self, "run", request), "blocks": [dict(block, status=status)]}}
        def accept(content):
            answer = content[ANSWER]
            if (answer.get("agent_id") == self.own and answer.get("kind") == "ask_user"
                    and answer.get("confirmation_id") == request):
                rows = question_answers(answer, questions)
                if rows:
                    return "answered", {"responses": rows, "questions": questions}
        return self.wait(request, card, accept)
