"""Private context for one ACP turn. Never accept authority from model arguments."""
import json
import os
from pathlib import Path
import sys
import subprocess
import account
import project_runner
import project_https
import time
import tracing

sys.path.insert(0, "/opt/agentteams/plugins/teamharness")
from mcp.common import task_native

from assets import reporting_time, worker
from interactions import Interaction
from runtime_observability import event
from task_operation import tool_policy


class Retired(Exception):
    pass


def is_phase(packet):
    return packet.get("kind") in ("handoff", "task_submitted", "main_task_ready")


def prepare(role, msg, env):
    def invoke(**fields):
        return worker(env, fields)
    room, source = msg["room_id"], msg["event_id"]
    context = dict(role=task_native.native_role(role), sourceRoom=room, sourceEvent=source, sources=[],
                   actor=env.get("AGENTTEAMS_MATRIX_USER_ID"))
    packet = (msg.get("_task_protocol_meta") or {}).get("teamharness_coordination")
    if packet:
        packet = dict(packet)
        if is_phase(packet):
            admission = task_native.invoke(dict(operation="admit_event", eventId=packet["id"],
                                                nativeEventId=source))
            if admission.get("active") is not True:
                if any(admission.get(k) is True for k in ("settled", "reused", "replaced", "failed")):
                    raise Retired()
                raise RuntimeError("phase not admitted")
            if packet["kind"] == "handoff":
                packet["pending_task_ids"] = admission["pending_task_ids"]
        prepared = invoke(operation="prepare_event", event=packet)
        if prepared.get("ok") is False:
            raise RuntimeError("task unavailable")
        context.update(prepared)
    elif source.startswith("$"):
        frames = [dict(room_id=room, event_id=source, sender_id=msg["sender"])]
        context["sources"] = task_native.invoke(dict(operation="sources", meta=dict(matrix_input_sources=frames)))
        if env.get("AGENTTEAMS_CONTROLLER_URL"):
            context.update(invoke(operation="room_context", room=room))
    if msg.get("_leader_intake"):
        context["leaderRoomInput"] = True
    return context


class Turn:
    def __init__(self, env, client, msg, context, cancelled, identity=None, owner=None):
        context["role"] = task_native.native_role(env["AGENTTEAMS_AGENT_ROLE"])
        self.context = context
        self.context_usage = None
        self.time_source = None
        if (env.get("AGENTTEAMS_CONTROLLER_URL") and msg["event_id"].startswith("$")
                and msg["room_id"].startswith("!") and (msg.get("sender") or "").startswith("@")
                and not (msg.get("_task_protocol_meta") or {}).get("teamharness_coordination")):
            self.time_source = (msg["room_id"], msg["sender"])
        self.registrations = {"task": {"origin": "agentteams.common.task_native",
                                       "entrypoint": str(Path(task_native.__file__).resolve())}}
        self.env = env
        self.metadata = {**(msg.get("_task_protocol_meta") or {}), "room_id": msg["room_id"],
                         "event_id": msg["event_id"], **(identity or {})}
        self.in_operation = False
        self.failed = False
        self.refresh = None
        self.redirect = False
        self.required_input = None
        self.identity, self.owner = identity, owner
        self.terminal = None
        self.cancelled = cancelled
        self.allowed = {}
        self.skill_snapshot = {}
        self.interaction = None
        self.bindings = {}
        if env.get("TEAMHARNESS_RUNTIME_CONFIG"):
            import yaml
            config = yaml.safe_load(Path(env["TEAMHARNESS_RUNTIME_CONFIG"]).read_bytes())
            if context["role"] in ("manager", "leader") and env.get("AGENTTEAMS_CONTROLLER_URL"):
                scope = (config.get("team") or {}).get("name") if context["role"] == "leader" else None
                context["roster"] = worker(env, dict(operation="roster", role=context["role"], team=scope))
            desired = config.get("desired") or {}
            self.native_model = desired.get("nativeModel", "")
            self.native_effort = desired.get("nativeEffort", "")
            self.bindings = {"desired": {"mcpServers": desired.get("mcpServers", [])}}
            admin = "@" + env.get("AGENTTEAMS_ADMIN_USER", "admin") + ":" + env["AGENTTEAMS_MATRIX_DOMAIN"]
            self.interaction = Interaction(client, msg["room_id"], env["AGENTTEAMS_MATRIX_USER_ID"],
                                           msg["sender"], config, admin, cancelled)

    def permission(self, data):
        if self.failed or self.refresh or self.terminal or self.redirect or not self.interaction:
            return None
        if self.required_input:
            from journal import evidence
            evidence(self.session, self.required_input)
            self.required_input = None
        choice = self.interaction.permission(data)
        if self.identity and "task_id" in self.identity and len(self.controls.waiting) > self.controls.inflight:
            # A supplemental instruction arrived before dispatch. Never reuse
            # the previous permission for an operation after the change.
            self.redirect = True
            self.marker.touch()
            return None
        if choice and any(o["kind"] == "allow_once" and o["optionId"] == choice for o in data["options"]):
            tool = data["toolCall"]
            self.allowed[tool["toolCallId"]] = tool["rawInput"]
        return choice

    def claim(self, name, args):
        # Bind approval to one exact invocation even if a server reconnects.
        for key, granted in list(self.allowed.items()):
            if granted == {"ServerName": "team", "ToolName": name, "Arguments": args}:
                del self.allowed[key]
                return key
        raise PermissionError("missing one-shot permission")

    def prompt(self, text):
        context = self.context
        if context.get("fact"):
            visible = task_native.invoke(dict(operation="model_context", context=context["context"]))
            text += "\n" + context["fact"] + "\n" + json.dumps(visible, ensure_ascii=False)
        if context.get("sources") and context["role"] in ("manager", "leader"):
            text += "\nThe current input is bound automatically. Omit inputId when creating its task."
        if context.get("roster"):
            text += "\nRegistered public team identities:\n" + json.dumps(context["roster"], ensure_ascii=False)
        if context.get("planning"):
            text += "\nPlan these admitted tasks with an overview: " + json.dumps(context["planning"])
        admission = task_native.invoke(dict(operation="canonical_admit", context=context))
        if admission.get("ok") is not True:
            raise RuntimeError("canonical operation requires verification")
        if admission.get("receipts"):
            text += "\nConfirmed earlier effects. Do not repeat.\n" + json.dumps(admission["receipts"])
        tools = worker(self.env, dict(operation="catalog", context=context, bindings=self.bindings))
        if self.time_source:
            text = reporting_time(self.env, *self.time_source) + "\n" + text
        return ("Use call_mcp_tool with ServerName team, ToolName and Arguments. Available tools:\n"
                + json.dumps(tools, ensure_ascii=False, separators=(",", ":")) + "\n" + text)

    def dispatch(self, request, forward):
        if request.get("method") != "tools/call":
            return forward(request)
        params = request["params"]
        name, args = params["name"], params.get("arguments") or {}
        if name == "_native_remote_policy":
            raise PermissionError("private MCP method")
        key = self.claim(name, args)
        if self.terminal or self.cancelled():
            raise InterruptedError()
        if name == "ask_human":
            try:
                result = self.interaction.ask(**args)
            except (ValueError, TypeError):
                return dict(id=request["id"], jsonrpc="2.0", result=dict(isError=True,
                            content=[dict(type="text", text="Check question format and option labels.")]))
            return dict(id=request["id"], jsonrpc="2.0", result=dict(isError=result is None,
                        content=[dict(type="text", text=json.dumps(result, ensure_ascii=False))]))
        started = int(time.time()*1000)
        self.controls.progress(name, key, args, started)
        self.in_operation = True
        try:
            with tracing.tool(self, name, key, args) as finish:
                response = self.execute(request, forward, name, key, args)
                finish(response["result"])
                self.controls.progress(name, key, args, started, response["result"].get("content"),
                                       response["result"].get("isError", False))
                return response
        except Exception:
            self.controls.progress(name, key, args, started, failed=True)
            self.failed = True
            raise
        finally:
            self.in_operation = False

    def project(self, args):
        # AppArmor must transition into Bubblewrap setup before no-new-privs.
        # Launch only this fixed helper, as the tool UID, without MCP secrets.
        # The general MCP process retains no-new-privs throughout.
        if not project_runner.enabled(self.context):
            raise PermissionError("project tool outside execution phase")
        context = {key: self.context[key] for key in ("role", "execution", "context", "resuming")
                   if key in self.context}
        with project_https.task_skills(account.STATE / "skills", self.skill_snapshot, account.TOOL_UID) as entry, subprocess.Popen(
                ["/opt/venv/bin/python", "-IB", "/opt/at/project_runner.py"],
                env={"AGENTTEAMS_AGY_PROJECT_EXEC": "1", **entry}, cwd="/opt/at",
                user=account.TOOL_UID, group=account.TOOL_UID, extra_groups=[], umask=0o077,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            payload = json.dumps(dict(context=context, arguments=args)).encode()
            try:
                while not self.cancelled():
                    try:
                        data, _ = proc.communicate(payload, timeout=0.25)
                        if proc.returncode:
                            raise RuntimeError("project runner failed")
                        return json.loads(data)
                    except subprocess.TimeoutExpired:
                        payload = None
                raise InterruptedError()
            finally:
                if proc.poll() is None:
                    proc.kill()

    def execute(self, request, forward, name, key, args):
        operation = None
        message = self.identity and "event_key" in self.identity
        delegated = tool_policy(self.registrations.get(name))["mode"] == "delegate"
        if self.identity and delegated:
            if message:
                self.owner.message_current(self.identity)
            else:
                self.owner.tools_current(self.identity)
        if self.identity and not delegated:
            begin = self.owner.message_begin_tools if message else self.owner.begin_tools
            # Discovery and dispatch share a serialized private tool process.
            read_only = name == "read_text"
            if name.startswith("remote_"):
                policy = forward(dict(jsonrpc="2.0", id="policy-" + key, method="tools/call",
                                      params=dict(name="_native_remote_policy", arguments=dict(binding=name, args=args))))
                read_only = json.loads(policy["result"]["content"][0]["text"]).get("read_only") is True
            call = dict(id=key, name=name, arguments=args, read_only=read_only)
            if name.startswith("remote_"):
                call["pre_effect_error_codes"] = ["MCP_NOT_DISPATCHED"]
            operation = begin(self.identity, [call])
            if message:
                self.owner.message_pending_tools(self.identity, operation)
            else:
                self.owner.tools_current(self.identity, verification=True)
        if name == "execute_command":
            response = dict(jsonrpc="2.0", id=request["id"], result=self.project(args))
        else:
            response = forward(request)
        result = response["result"]
        if operation:
            finish = self.owner.message_finish_tools if message else self.owner.finish_tools
            if result.get("isError") and not result.get("_meta", {}).get("confirmed"):
                raise RuntimeError("unknown tool effect")
            receipt = dict(id=key, content=result["content"], status="error" if result.get("isError") else "success")
            if read_only and result.get("isError"):
                receipt["effect"] = "none"
            if (name.startswith("remote_") and result.get("isError")
                    and result.get("_meta", {}).get("error_code") == "MCP_NOT_DISPATCHED"):
                receipt.update(effect="none", error_code="MCP_NOT_DISPATCHED")
            finish(self.identity, operation, [receipt])
            self.record.checkpoint()
        event("antigravity.tool", tool=name, failed=bool(result.get("isError")))
        if delegated:
            meta = result.pop("_meta", {})
            self.context.update(meta.get("update") or {})
            if meta.get("refreshed"):
                self.refresh = meta["refreshed"]
            if meta.get("phaseComplete") and meta.get("receiptId"):
                self.terminal = meta
            if self.terminal or self.refresh:
                self.marker.touch()
        return response


def serve_tools(peer, process, turn, done):
    """Keep large trusted inputs on anonymous pipes, outside CLI argv and HOME."""
    def forward(request):
        process.stdin.write((json.dumps(request) + "\n").encode())
        process.stdin.flush()
        if "id" not in request:
            return None
        response = json.loads(process.stdout.readline())
        if response.get("id") != request["id"]:
            raise ValueError("mismatched MCP id")
        return response

    forward(dict(method="native/context", params=turn.context if turn else {}, bindings=turn.bindings if turn else {}))
    with peer.makefile("rb") as stream:
        for line in stream:
            if done.is_set():
                break
            request = json.loads(line)
            try:
                if request.get("method") == "native/context":
                    raise PermissionError()
                response = turn.dispatch(request, forward) if turn else forward(request)
            except Exception as error:
                event("antigravity.tool_failed", reason=type(error).__name__)
                response = dict(jsonrpc="2.0", id=request.get("id"),
                                error=dict(code=-32603, message="Tool unavailable. Verify execution before retrying."))
            if response:
                peer.sendall((json.dumps(response) + "\n").encode())
