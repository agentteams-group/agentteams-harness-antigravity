"""Run only in a disposable image with --network none and an empty tmpfs."""
import http.server
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

import account
import bridge
import assets
import journal
import remote
import workspace
import tracing
from interactions import Interaction, APPROVAL, ANSWER, question_answers


class Model(http.server.BaseHTTPRequestHandler):
    seen = set()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for tool in body.get("tools", []):
            self.seen.update(f["name"] for f in tool.get("functionDeclarations", []))
        msg = {"candidates": [{"content": {"role": "model", "parts": [{"text": "offline reply"}]},
                               "finishReason": "STOP"}]}
        if body.get("tools"):
            response = body["contents"][-1]["parts"][0].get("functionResponse")
            if response:
                if getattr(self.server, "task", False):
                    self.server.after_terminal += 1
                result = json.loads(response["response"].get("output", "{}"))
                if result.get("tool") == "health" and result.get("ok") is True:
                    self.server.confirmed += 1
            elif not self.server.asked:
                self.server.asked = True
                msg["candidates"][0]["content"]["parts"] = [{"functionCall": {
                    "name": "call_mcp_tool", "args": {"ServerName": "team", "ToolName": "health", "Arguments": {}}}}]
                if getattr(self.server, "task", False):
                    msg["candidates"][0]["content"]["parts"][0]["functionCall"]["args"].update(
                        ToolName="task", Arguments=dict(action="create", title="Review", leader="lead"))
        streaming = "streamGenerateContent" in self.path
        data = json.dumps(msg)
        data = (("data: " + data + "\n\n") if streaming else data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class WorkspacePrompt(unittest.TestCase):
    def test_prompt_per_turn(self):
        for role in bridge.PROMPTS:
            with patch("bridge.workspace_prompt_record", return_value={}) as config:
                builtin = bridge.role_instructions(role)
                config.return_value = {"desired": {"promptSource": "workspace-v1"}}
                with patch("bridge.workspace_prompt_for_turn", side_effect=["saved", "edited", OSError()]) as read:
                    self.assertEqual(bridge.role_instructions(role), builtin + "\nsaved")
                    read.assert_called_with(config.return_value, role)
                    self.assertEqual(bridge.role_instructions(role), builtin + "\nedited")
                    with self.assertRaises(OSError):
                        bridge.role_instructions(role)


class Coordination(unittest.TestCase):
    def test_reporting_time_follows_admitted_sender_per_turn(self):
        import turn
        env = dict(AGENTTEAMS_AGENT_ROLE="worker", AGENTTEAMS_CONTROLLER_URL="http://fixture",
                   TEAMHARNESS_WORKSPACE="/tmp")
        msg = dict(room_id="!qa:test", sender="@human:test", event_id="$one")
        with patch.object(turn.task_native, "invoke", return_value={"ok": True}), \
                patch.object(turn, "worker", return_value=[]), patch.object(assets.subprocess, "run") as run:
            for zone in ("Asia/Tokyo", "America/New_York"):
                run.return_value.stdout = "instant = local (" + zone + ")\n"
                prompt = turn.Turn(env, None, msg, {}, lambda: False).prompt("use @other:test")
                self.assertIn(zone, prompt)
                self.assertEqual(run.call_args.args[0][-5:], ["time", "--room", "!qa:test", "--sender", "@human:test"])
                self.assertEqual(run.call_args.kwargs["user"], account.TOOL_UID)
                msg["event_id"] = "$two"
            self.assertEqual(run.call_count, 2)
            run.return_value.stdout = "bad\nline (Asia/Tokyo)"
            self.assertIn("UTC", turn.Turn(env, None, msg, {}, lambda: False).prompt("report"))
            run.side_effect = subprocess.TimeoutExpired("agt", 5)
            self.assertIn("UTC", turn.Turn(env, None, msg, {}, lambda: False).prompt("report"))
            run.reset_mock()
            for other in (dict(msg, event_id="synthetic"),
                          dict(msg, _task_protocol_meta={"teamharness_coordination": {"id": "task"}})):
                turn.Turn(env, None, other, {}, lambda: False).prompt("task")
            run.assert_not_called()

    def test_phase_admission(self):
        import turn
        for kind in ("task_assigned", "task_persist", "assistant_digest",
                     "handoff", "task_submitted", "main_task_ready"):
            packet = dict(id="delivery", kind=kind)
            msg = dict(room_id="room", event_id="$event",
                       _task_protocol_meta=dict(teamharness_coordination=packet))
            with self.subTest(kind=kind), patch.object(turn, "worker", return_value={"ok": True}) as worker, \
                    patch.object(turn.task_native, "invoke", return_value=dict(active=True, pending_task_ids=["x"])) as admit:
                phase = kind in ("handoff", "task_submitted", "main_task_ready")
                turn.prepare("team_leader" if phase else "worker", msg, {})
                if phase:
                    admit.assert_called_once_with(dict(operation="admit_event", eventId="delivery", nativeEventId="$event"))
                else:
                    admit.assert_not_called()
                expected = dict(packet, pending_task_ids=["x"]) if kind == "handoff" else packet
                worker.assert_called_once_with({}, dict(operation="prepare_event", event=expected))


class MemberModels(unittest.TestCase):
    def test_options_and_guard(self):
        from acp import apply_selection, model_catalog, SelectionUnavailable
        rpc = Mock(session="target")
        def options(model, effort):
            return {"configOptions": [
                {"id": "model", "currentValue": model, "options": [{"value": "fast", "name": "Fast"}]},
                {"id": "thought_level", "currentValue": effort, "options": [{"value": "low"}]}]}
        setup = options("initial", "high")
        setup["models"] = {"availableModels": [{"modelId": "fast-low"}, {"modelId": "other-high"}]}
        self.assertEqual(model_catalog(setup), [{"id": "fast", "name": "Fast", "efforts": ["low"]}])
        apply_selection(rpc, setup, "", "")
        rpc.rpc.assert_not_called()
        rpc.rpc.side_effect = [options("fast", "high"), options("fast", "low"), options("initial", "low")]
        apply_selection(rpc, setup, "fast", "low")
        apply_selection(rpc, setup, "", "low")
        self.assertEqual([c.kwargs["configId"] for c in rpc.rpc.call_args_list], ["model", "thought_level", "thought_level"])
        with self.assertRaises(SelectionUnavailable):
            apply_selection(rpc, setup, "unavailable", "")
        with self.assertRaises(SelectionUnavailable):
            apply_selection(rpc, setup, "", "xhigh")
        rpc.rpc.side_effect = [options("wrong", "low")]
        with self.assertRaises(SelectionUnavailable):
            apply_selection(rpc, setup, "fast", "")

    def test_only_private_admin_gets_member_controls(self):
        for sender, role, allowed in [("@admin:test", "manager", True), ("@other:test", "manager", False),
                                      ("@admin:test", "worker", False)]:
            instance = Mock()
            instance.get.return_value = None
            instance.run.return_value = "NO_REPLY"
            msg = dict(room_id="room", event_id="event", sender=sender, body="choices")
            bridge.Bridge.chat(instance, Mock(), msg, dict(AGENTTEAMS_AGENT_ROLE=role, AGENTTEAMS_MATRIX_DOMAIN="test"))
            self.assertEqual(instance.run.call_args.args[2].get("AT_PRIVATE_RECIPIENT"), sender if allowed else None)

    def test_private_manager_controls(self):
        # Load the same tool module as its unprivileged identity without granting real control access.
        with patch("os.getuid", return_value=10302), patch.dict(os.environ, AGENTTEAMS_AGENT_ROLE="worker"):
            import tools
        with patch.object(subprocess, "run") as run:
            for role in ("manager", "worker"):
                tools.manage(dict(action="create_" + role, name="dev", nativeModel="gemini-helium", nativeEffort="low"))
                cmd = run.call_args.args[0]
                self.assertIn("--native-model=gemini-helium", cmd)
                self.assertNotIn("--model", cmd)
                tools.manage(dict(action="update_" + role, name="dev", nativeEffort=""))
                self.assertEqual(run.call_args.args[0][1:], ["update", role, "--name", "dev", "--native-effort="])
                with self.assertRaises(ValueError):
                    tools.manage(dict(action="update_" + role, name="dev", nativeModel="--runtime=other"))


class Native(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.listdir("/sys/class/net") != ["lo"] or list(account.VOLUME.iterdir()):
            raise RuntimeError("expected offline disposable container")
        account.prepare()

    def test_login_proxy_isolation(self):
        with patch.dict(os.environ, {"AT_LOGIN_HTTPS_PROXY": "http://egress:8080",
                                     "AT_LOGIN_NO_PROXY": "localhost,matrix",
                                     "HTTP_PROXY": "http://unexpected"}, clear=True), patch("account.subprocess.Popen") as start:
            for command in ("login", "acp"):
                account.launch(command)
                env = start.call_args.kwargs["env"]
                self.assertEqual(env["HTTPS_PROXY"], "http://egress:8080")
                self.assertEqual(env["NO_PROXY"], "localhost,matrix")
                self.assertNotIn("HTTP_PROXY", env)
            config = Path("/tmp/proxy-test.yaml")
            config.touch()
            tools = bridge.tool_environment("worker", config)
            self.assertFalse(any(key.endswith("_PROXY") for key in tools))

    def test_automatic_approval_current_member(self):
        client = Mock()
        config = Path("/tmp/current-approval.yaml")
        config.write_text("member: {runtime: antigravity, runtimeName: dev}\ndesired: {approvalMode: allow}")
        gate = Interaction(client, "!one:test", "@bot:test", "@admin:test",
                           {"member": {"runtime": "antigravity", "runtimeName": "dev"}}, "@admin:test")
        args = dict(ServerName="team", ToolName="read_text", Arguments={"path": "info.txt"})
        call = dict(name="call_mcp_tool", toolCallId="unique", rawInput=args, args=args)
        frame = dict(toolCall=call, options=[dict(kind="allow_once", optionId="yes")])
        with patch.dict(os.environ, {"TEAMHARNESS_RUNTIME_CONFIG": str(config)}):
            self.assertEqual(gate.permission(frame), "yes")
            self.assertIsNone(gate.permission(frame))
            client.send_content.assert_not_called()

    def test_verification_required(self):
        url = "https://accounts.google.com/v3/signin/example?request=ephemeral"
        self.assertEqual(account.login_failure(b"Verification required\n" + url.encode()),
                         {"reason": "verification_required", "url": url})
        for origin in ["accounts.google.com.other.invalid", "accounts.google.com@other.invalid"]:
            self.assertEqual(account.login_failure(b"Verify account: " + url.replace("accounts.google.com", origin).encode()),
                             {"reason": "verification_required"})
        self.assertEqual(account.login_failure(b"Account verification is required: " + url.encode())["url"], url)
        self.assertEqual(account.login_failure(url.encode()), {})
        self.assertEqual(account.login_failure(b"not currently available in your location"),
                         {"reason": "region_unavailable"})

    def test_leader_dm_is_not_a_worker_room(self):
        path = Mock()
        for role in ("team_leader", "worker", "manager"):
            path.read_bytes.return_value = json.dumps({
                "member": {"role": role, "personalRoomId": "!original:test"},
                "team": {"leaderDmRoomId": "!assistant:test", "teamRoomId": "!team:test"},
            }).encode()
            with patch.dict(os.environ, AGENTTEAMS_AGENT_ROLE=role), patch.object(
                bridge, "project", return_value={"channels": {"matrix": {}}}
            ):
                _, _, rooms, _ = bridge.runtime(path, "member")
            self.assertEqual(rooms["!original:test"], "personal" if role == "manager" else "worker")
            self.assertEqual(rooms.get("!assistant:test"), "personal" if role == "team_leader" else None)

    def test_worker_room_with_manager_preserves_dm_policy_and_private_controls(self):
        import inbox
        own, admin, manager = "@bot:test", "@admin:test", "@manager:test"
        room, private = "!worker:test", "!assistant:test"
        path = Mock()
        path.read_bytes.return_value = json.dumps({
            "member": {"role": "standalone", "personalRoomId": room},
        }).encode()
        with patch.dict(os.environ, AGENTTEAMS_AGENT_ROLE="worker"), patch.object(
            bridge, "project", return_value={"channels": {"matrix": {}}}
        ):
            _, _, rooms, _ = bridge.runtime(path, "bot")
        rooms[private] = "personal"
        raw = dict(event_id="$hi", type="m.room.message", sender=admin,
                   content=dict(msgtype="m.text", body="nihao"))
        policy = dict(dm=dict(policy="allowlist", allowFrom=[admin]), groupPolicy="disabled")
        args = rooms, own, {manager}, policy
        self.assertIsNone(inbox.parse(room, dict(raw, sender="@other:test"), *args))
        client = Mock()
        client.request.return_value = dict(joined={own: {}, admin: {}, manager: {}})
        msg = inbox.parse(room, raw, *args)[2]
        self.assertTrue(msg["_addressed"])
        with patch("controls.GroupRun.start") as start:
            with bridge.Controls(client, msg, {"event_key": "hi"}, None) as controls:
                self.assertIs(controls.group, start.return_value)
            start.assert_called_once_with("antigravity", room, admin, controls.run,
                                          request=client.request, task=None)
        msg = inbox.parse(private, raw, *args)[2]
        with self.assertRaisesRegex(PermissionError, "direct room membership changed"):
            with bridge.Controls(client, msg, {"event_key": "hi"}, None):
                self.fail("accepted a third participant in a private conversation")

    def test_login(self):
        self.assertFalse(account.signed_in())
        login = account.Login()
        url = login.request("start", "a" * 32)["url"]
        self.assertTrue(url.startswith("https://accounts.google.com/o/oauth2/"))
        with self.assertRaises(RuntimeError):
            login.request("start", "b" * 32)
        login.request("cancel", "a" * 32)
        with self.assertRaises(ValueError):
            login.request("submit", "a" * 32, "expired")

    def test_failed_account_change_stays_paused_until_verified(self):
        login = account.Login()
        ticket = "b" * 32
        marker = account.CONTROL / "matrix"
        marker.touch()
        self.addCleanup((account.STATE / "paused").unlink, missing_ok=True)
        self.addCleanup(marker.unlink, missing_ok=True)
        with patch.object(account, "signed_in", return_value=True) as status:
            with patch.object(account, "launch", side_effect=OSError("logout unavailable")):
                with self.assertRaises(OSError):
                    login.request("logout", "")
            self.assertFalse(marker.exists())
            self.assertFalse(account.Login().request("status", "")["authenticated"])
            status.assert_not_called()
            for output, verified in [(b"Account verification is required: https://accounts.google.com/v3/signin/example", True),
                                     (b"", False), (b"", True)]:
                login = account.Login()
                login.ticket, login.proc = ticket, Mock(returncode=0)
                login.proc.communicate.return_value = (b"", output)
                status.return_value = verified
                response = login.request("submit", ticket, "fixture")
                self.assertEqual(response["authenticated"], verified and not output)
                self.assertEqual(account.Login().paused(), not response["authenticated"])
                if output:
                    self.assertEqual(response["reason"], "verification_required")
                with self.assertRaises(ValueError):
                    login.request("submit", ticket, "replay")
            self.assertTrue(account.Login().request("status", "")["authenticated"])

    def test_isolation(self):
        file = account.ROOT / "canary"
        file.write_text("private")
        os.chown(file, account.LOGIN_UID, account.LOGIN_UID)
        link = Path("/tmp/shared-link")
        link.symlink_to(file)
        for target in [file, link, account.CONTROL, account.STATE, "/proc/1/environ"]:
            result = subprocess.run(["test", "-r", target], user=account.TOOL_UID,
                                    group=account.TOOL_UID, extra_groups=[])
            self.assertEqual(result.returncode, 1, target)
        with patch.object(account.VOLUME.__class__, "is_mount", return_value=False):
            with self.assertRaises(RuntimeError):
                account.prepare()

    def test_permissions(self):
        for role in bridge.PROMPTS:
            env = dict(PATH=os.environ["PATH"], HOME="/tmp", AGENTTEAMS_AGENT_ROLE=role,
                       AT_PRIVATE_RECIPIENT="@admin:test")
            out = subprocess.check_output(["/opt/venv/bin/python", "-I", "/opt/at/tools.py"],
                input=b'{"method":"native/context","params":{}}\n{"id":1,"method":"tools/list"}\n', env=env, user=10302, group=10302, extra_groups=[])
            tools = {tool["name"] for tool in json.loads(out)["result"]["tools"]}
            self.assertEqual("antigravity_member" in tools, role == "manager")
            self.assertEqual("message" in tools, role != "worker")
            self.assertIn("task", tools)
            self.assertNotIn("run_python", tools)

    @staticmethod
    def approver(client):
        def sync(cursor, _timeout):
            if cursor is None:
                return {"next_batch": "before"}
            card = client.send_content.call_args.args[1][APPROVAL]
            decision = dict(kind="tool_approval", agent_id="@bot:test", confirmation_id=card["request_id"],
                            context_id=card["context_id"], answer="approved")
            def reply(sender, **changes):
                return dict(type="m.room.message", event_id="$vote", sender=sender,
                            content={ANSWER: dict(decision, **changes)})
            events = [reply("@stranger:test", answer="rejected"),
                      reply("@admin:test", context_id="stale", answer="rejected"),
                      reply("@admin:test", agent_id="@other:test", answer="rejected"),
                      reply("@admin:test")]
            return {"next_batch": "after", "rooms": {"join": {
                "!other:test": {"timeline": {"events": [reply("@admin:test", answer="rejected")]}},
                "!one:test": {"timeline": {"events": events}}}}}
        return sync

    def test_execution_rejected_cancelled_and_replayed(self):
        client = Mock()
        client.request.return_value = {"joined": {"@admin:test": {}, "@bot:test": {}}}
        gate = Interaction(client, "!one:test", "@bot:test", "@admin:test",
                           {"member": {"personalRoomId": "!one:test"}}, "@admin:test")
        sync = self.approver(client)
        def reject(cursor, timeout):
            batch = sync(cursor, timeout)
            if cursor:
                vote = batch["rooms"]["join"]["!one:test"]["timeline"]["events"][-1]
                vote["content"][ANSWER]["answer"] = "rejected"
            return batch
        client.sync.side_effect = reject
        args = dict(ServerName="team", ToolName="run_python", Arguments={"script": "job.py"})
        call = dict(name="call_mcp_tool", toolCallId="request", rawInput=args, args=args)
        frame = dict(toolCall=call, options=[dict(kind="allow_once", optionId="yes"),
                                             dict(kind="reject_once", optionId="no")])
        with patch("interactions.approval_mode", return_value="ask"):
            self.assertEqual(gate.permission(frame), "no")
            self.assertEqual(client.send_content.call_args.args[1][APPROVAL]["status"], "rejected")
            self.assertIsNone(gate.permission(frame))
            call["toolCallId"] = "cancelled"
            gate.cancelled = lambda: True
            self.assertIsNone(gate.permission(frame))
            self.assertEqual(client.send_content.call_count, 2)
        turn = object.__new__(bridge.Turn)
        turn.allowed = {"approved": args}
        with self.assertRaises(PermissionError):
            turn.claim("run_python", {"script": "changed.py"})
        self.assertEqual(turn.claim("run_python", args["Arguments"]), "approved")
        with self.assertRaises(PermissionError):
            turn.claim("run_python", args["Arguments"])

    def test_context_usage_is_authenticated_read_only_and_scoped(self):
        import acp
        import hmac
        import http.client
        import io
        def update(session, used, size):
            return dict(method="session/update", params=dict(sessionId=session, update=dict(
                sessionUpdate="usage_update", used=used, size=size)))
        history = dict(method="session/update", params=dict(sessionId="this", update=dict(
            sessionUpdate="agent_message_chunk", content=dict(text="old answer"))))
        rows = [update("this", 0, 100), history, dict(id=1, result={}),
                update("this", 37, 100), update("other", 42, 100),
                update("this", True, 100), update("this", 1, 0), update("this", -1, 100),
                update("this", 1, 2**63), dict(id=2, result={"usage": {"inputTokens": 88}})]
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b"".join(json.dumps(row).encode() + b"\n" for row in rows)))
        adapter = Mock()
        session = acp.Session(proc, lambda: False, Mock(), adapter)
        session.rpc("session/load", sessionId="this")
        self.assertEqual(adapter.context_usage, dict(used_tokens=0, window_tokens=100))
        self.assertEqual(session.answer, [])
        session.session = "this"
        session.rpc("session/prompt")
        b = bridge.Bridge(sqlite3.connect(":memory:", check_same_thread=False), account.Login())
        b.context_member = "team_leader", "fixture"
        key = f"session/{b.login.epoch}/team_leader/!a:test"
        b.save_session(key, "private-session", adapter.context_usage)
        server = b.serve_context(("127.0.0.1", 0))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(method="GET", authorized=True):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            self.addCleanup(conn.close)
            token = hmac.digest(b"fixture", b"agentteams:chat-context:v1", "sha256").hex()
            path = "/api/v1/chat/context" + ("?room_id=%21a%3Atest" if method == "GET" else "/compact")
            conn.request(method, path, json.dumps(dict(room_id="!a:test")) if method == "POST" else None,
                         {"Authorization": "Bearer " + token} if authorized else {})
            resp = conn.getresponse()
            return resp.status, json.load(resp)
        self.assertEqual(request(authorized=False)[0], 401)
        self.assertEqual(request(), (200, dict(status="ready", read_only=True, used_tokens=37, window_tokens=100)))
        self.assertEqual(request("POST")[1]["status"], "unsupported")
        self.assertEqual(b.context("!b:test", "get")["status"], "unavailable")
        b.context_member = "worker", "fixture"
        self.assertEqual(request()[1]["status"], "unavailable")
        b.context_member = "team_leader", "fixture"
        b.login.epoch += 1
        self.assertEqual(request()[1]["status"], "unavailable")
        b.login.epoch -= 1
        b.save_session(key, "replacement", None)
        self.assertEqual(request()[1]["status"], "unavailable")

    def test_subagent_dispatch_progress(self):
        import acp
        import io
        client = Mock()
        client.send_content.side_effect = ["$first", "$end", "$failed"]
        controls = bridge.Controls(client, dict(room_id="!one:test", event_id="$source"), None, None)
        def frame(session, **update):
            return dict(method="session/update", params=dict(sessionId=session, update=update))
        start = dict(sessionUpdate="tool_call", toolCallId="one", name="invoke_subagent",
                     rawInput=dict(Role="Reviewer", TypeName="review", Prompt="private prompt"), status="in_progress")
        end = dict(sessionUpdate="tool_call_update", toolCallId="one", status="completed", rawOutput="private output")
        rows = [frame("other", **start), frame("this", **dict(start, name="call_mcp_tool")),
                frame("this", **start), frame("this", **end), frame("this", **end),
                frame("this", **dict(start, toolCallId="two", status="failed")), dict(id=1, result={})]
        proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b"".join(json.dumps(row).encode() + b"\n" for row in rows)))
        adapter = Mock(controls=controls, terminal=False, refresh=False)
        session = acp.Session(proc, lambda: False, Mock(), adapter)
        session.session = "this"
        session.rpc("session/prompt")
        packets = [call.args[1] for call in client.send_content.call_args_list]
        blocks = [packet["org.agentteams.run"]["blocks"][0] for packet in packets]
        self.assertEqual([block["status"] for block in blocks], ["running", "succeeded", "failed"])
        self.assertEqual([block["subagents"][0]["status"] for block in blocks], ["creating", "created", "failed"])
        self.assertEqual(blocks[0]["subagent_action"], "spawn_agent")
        self.assertEqual(blocks[0]["subagents"][0]["name"], "Reviewer")
        self.assertEqual(packets[1]["m.relates_to"]["event_id"], "$first")
        self.assertNotIn("private", json.dumps(packets))

    def test_progress_replaces_only_its_own_event(self):
        client = Mock()
        client.send_content.side_effect = ["$first", "$second", "$done", "$failed", TimeoutError(), "$only"]
        msg = dict(room_id="!one:test", event_id="$source")
        controls = bridge.Controls(client, msg, None, None)
        for key in ("a", "b"):
            controls.progress("read_text", key, {}, 100)
        controls.progress("read_text", "b", {}, 100, result="ok")
        controls.progress("read_text", "a", {}, 100, result="error", failed=True)
        controls.progress("task", "c", {}, 100)
        controls.progress("task", "c", {}, 100, result="confirmed")
        calls = [call.args[1] for call in client.send_content.call_args_list]
        for index, original, state in [(2, "$second", "succeeded"), (3, "$first", "failed")]:
            packet = calls[index]
            self.assertEqual(packet["m.relates_to"], {"rel_type": "m.replace", "event_id": original})
            edited = packet["m.new_content"]
            self.assertEqual(edited["m.relates_to"]["m.in_reply_to"]["event_id"], "$source")
            self.assertEqual(edited["org.agentteams.run"], packet["org.agentteams.run"])
            self.assertEqual(edited["org.agentteams.run"]["blocks"][0]["status"], state)
        self.assertNotIn("m.new_content", calls[-1])

    def test_live_workbench_receipts(self):
        from tempfile import TemporaryDirectory
        client = Mock()
        client.send_content.return_value = "$original"
        controls = bridge.Controls(client, dict(room_id="!room", event_id="$event"), None, None)
        def block():
            content = client.send_content.call_args.args[1]
            self.assertLess(len(json.dumps(content, ensure_ascii=False).encode()), 65536)
            return content["org.agentteams.run"]["blocks"][0]
        with TemporaryDirectory() as root:
            controls.output = root
            path = Path(root) / "demo.py"
            args = dict(path=str(path), text="代码🙂\n" * 4000, password="never-export")
            controls.progress("write_text", "w", args, 100)
            self.assertEqual(block()["tool_name"], "write_file")
            self.assertEqual(block()["arguments"]["path"], str(path))
            self.assertNotIn("never-export", str(block()))
            self.assertTrue(block()["arguments"]["truncated"])
            self.assertEqual(block()["file_activity"]["line_count"], 4000)
            path.write_text(args["text"])
            controls.progress("write_text", "w", args, 100, [dict(text="ok")])
            self.assertEqual(block()["file_activity"]["path"], "demo.py")
            for failed in (True, False):
                key = str(failed)
                script = dict(script="demo.py")
                controls.progress("run_python", key, script, 200)
                self.assertEqual(block()["arguments"]["command"], "python -IB demo.py")
                (Path(root) / ("clip.webm" if failed else "deck.pptx")).write_bytes(b"demo")
                controls.progress("run_python", key, script, 200, [dict(text="完成" * 8000)], failed)
                if failed:
                    self.assertNotIn("file_activity", block())
                else:
                    self.assertEqual(block()["file_activity"]["path"], "deck.pptx")
            controls.progress("task", "submit", {"action": "submit"}, 300, [dict(text='{"ok":true}')])
            self.assertEqual(block()["tool_name"], "teamharness.task")
            self.assertFalse(block()["result"]["isError"])

    def test_workbench_reports_git_branches(self):
        from tempfile import TemporaryDirectory
        client = Mock()
        client.send_content.return_value = "$original"
        controls = bridge.Controls(client, dict(room_id="!room", event_id="$event"), None, None)
        with TemporaryDirectory() as root:
            def git(*args):
                subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)
            git("init", "-b", "main")
            git("-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "--allow-empty", "-m", "initial")
            git("switch", "-c", "feat/login", "main")
            controls.output = root
            script = dict(script="demo.py")
            controls.progress("run_python", "run", script, 200)
            (Path(root) / "result.txt").write_text("done")
            controls.progress("run_python", "run", script, 200, [dict(text="done")])
            content = client.send_content.call_args.args[1]["m.new_content"]
            info = content["org.agentteams.run"]["blocks"][0]["file_activity"]
            self.assertEqual((info["path"], info["branch"], info["base_branch"]),
                             ("result.txt", "feat/login", "main"))

    def test_preview_throttle_and_private_boundaries(self):
        client = Mock()
        client.send_content.side_effect = ["$one", "$two"]
        msg = dict(room_id="!one", event_id="$parent", _addressed=True)
        controls = bridge.Controls(client, msg, None, None)
        for text in ("NO_", "NO_REPLY", "[secure_input:", "[secure_input:abc]", "PUBLIC_REPLY"):
            controls.stream([text])
        msg["_task_protocol_meta"] = dict(private_inspection=True)
        controls.stream(["private"])
        del msg["_task_protocol_meta"]
        client.send_content.assert_not_called()
        controls.stream(["初稿"])
        controls.stream(["初稿", "更新"])
        self.assertEqual(client.send_content.call_count, 1)
        controls.stream(["初稿", "更新"], final=True)
        edit = client.send_content.call_args.args[1]
        self.assertEqual(edit["m.relates_to"]["event_id"], "$one")
        self.assertEqual(edit["m.new_content"]["body"], "初稿更新")
        self.assertTrue(edit["m.new_content"]["org.agentteams.answer_preview"])

    def test_private_controls_verify_author_target_and_membership(self):
        client, receipts = Mock(), Mock()
        msg = dict(room_id="!one", event_id="$parent", _direct_agent="@bot:x", sender="@admin:x")
        joined = dict(joined={"@bot:x": {}, "@admin:x": {}})
        client.request.side_effect = [joined, dict(next_batch="p")]
        with bridge.Controls(client, msg, None, None, receipts) as controls:
            target = dict(action="steer", run_id=controls.run, agent_id="@bot:x")
            content = {"msgtype": "m.text", "body": "change", "com.agentteams.control": target}
            row = dict(type="m.room.message", content=content, sender="@admin:x", event_id="$one")
            page = dict(chunk=[dict(row, sender="@other:x"), dict(row, room_id="!other"),
                               dict(row, content={**content, "m.new_content": {}}),
                               dict(row, content={**content, "com.agentteams.control": dict(target, run_id="wrong")}),
                               row, row], end="next")
            client.request.side_effect = [page, joined, page, dict(joined={})]
            self.assertFalse(controls.poll())
            self.assertEqual(len(controls.waiting), 1)
            controls.accepted(1)
            with self.assertRaises(PermissionError):
                controls.poll(force=True)
        receipts.clear_waiter.assert_called_once()
        self.assertEqual(client.send_content.call_args.args[1]["com.agentteams.execution"]["status"], "completed")

    def test_leader_delivery_strips_private_header_before_matrix_send(self):
        import inbox
        for recovery in ("resume", "deliver"):
            for intake, raw, expected in (
                (True, "PUBLIC_REPLY\n你好", "你好"),
                (True, "NO_REPLY", None),
                (True, "PUBLIC_REPLY", None),
                (True, "plain answer", "plain answer"),
                (False, "PUBLIC_REPLY\nquoted example", "PUBLIC_REPLY\nquoted example"),
            ):
                handler = Mock()
                claim = dict(recovery=recovery, identity={}, saved_result=raw, execution={"checkpoint": {}})
                handler.matrix.message_claim.return_value = claim
                handler.matrix.message_save_reply.return_value = claim
                handler.bridge.run.return_value = raw
                msg = dict(room_id="!team", event_id="$source", body="你好", _leader_intake=intake)
                with patch.object(inbox, "require_unencrypted_room"), patch.object(inbox, "publish_raw_saved") as send:
                    inbox.Managed.message(handler, "k", "!team", msg, {})
                    if expected is None:
                        send.assert_not_called()
                        handler.matrix.message_complete.assert_called_once()
                    else:
                        self.assertEqual(send.call_args.args[2], expected)
                        handler.matrix.message_delivered.assert_called_once()

    def test_task_supplement_requires_native_receipt(self):
        import inbox
        member, sender = "@dev:test", "@admin:test"
        config = dict(team=dict(name="team", admin=dict(matrixUserId=sender)), member=dict(matrixUserId=member))
        msg = dict(room_id="!room", sender=sender, event_id="$source")
        task = dict(task_id="exec", generation=2, team_id="team")
        store = Mock()
        matrix = store.managed.matrix
        matrix.message_claim.return_value = dict(recovery="resume", identity=task)
        controls = bridge.Controls(Mock(), msg, task, Mock(), store)
        raw = dict(type="m.room.message", sender=sender, event_id="$more",
                   content={"msgtype": "m.text", "body": "change", "m.mentions": {"user_ids": [member]}})
        source = inbox.parse("!room", raw, {"!room": "team"}, member, set(), {})[2]
        self.assertFalse(controls.offer(matrix, config, "k", dict(source, room_id="!elsewhere")))
        self.assertFalse(controls.offer(matrix, config, "k", dict(source, sender="@other:test")))
        for _ in range(2):
            self.assertTrue(controls.offer(matrix, config, "k", source))
        matrix.message_claim.assert_called_once_with("k")
        self.assertEqual(controls.run, "task:team:exec:2")
        self.assertEqual(json.loads(controls.begin_batch()), [dict(sender=sender, event_id="$more", body="change")])
        matrix.native_input.return_value = {"input": {"native_commit": {"native_ref": "ref", "native_digest": "proof"}}}
        matrix.native_current.side_effect = [False, False, True, True]
        with self.assertRaises(bridge.RecoveryConflict):
            controls.accepted(1, "ref", "proof")
        matrix.message_cancel.assert_not_called()
        controls.accepted(1, "ref", "proof")
        matrix.message_cancel.assert_called_once_with(task)
        self.assertEqual(bridge.reply_fields({**msg, "_run_id": controls.run})["org.agentteams.run"]
                         ["supplement_event_id"], "$more")

    def test_controls(self):
        client = Mock()
        gate = Interaction(client, "!one:test", "@bot:test", "@admin:test", {}, "@admin:test")
        client.sync.return_value = {"next_batch": "x"}
        self.assertIsNone(gate.wait("id", lambda status: {"status": status}, lambda _: None, timeout=0))
        self.assertEqual(client.send_content.call_args.args[1]["status"], "expired")
        self.assertIsNone(gate.permission({"toolCall": {"name": "terminal"}}))
        q = [{"id": "q", "options": [{"id": "a"}]}]
        self.assertIsNone(question_answers({"responses": [{"id": "q", "selected": ["b"]}]}, q))
        self.assertTrue(question_answers({"responses": [{"id": "q", "selected": ["a"]}]}, q))

    def test_assets_and_workspace(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as root:
            cache = Path(root) / "cache"
            def sync(prefix, name, skill, target):
                target.mkdir(parents=True, exist_ok=True)
                (target / "SKILL.md").write_text(prefix)
            with patch.object(assets, "sync_skill_files", sync):
                for prefix in ("first", "second"):
                    desired = {"skills": ["custom", "task-execution", "task-delegation",
                                          "teamharness-task-management", "project-management", "roomflow"]}
                    loaded = assets.skills("worker", desired, "demo", prefix, cache)
                    self.assertEqual(loaded["custom"], prefix)
                    self.assertFalse({"task-execution", "task-delegation", "project-management",
                                      "resource-management", "repository-changes", "roomflow",
                                      "teamharness-task-management"}.intersection(loaded))
                    body = loaded["task-management"]
                    self.assertIn("## Execute as Worker", body)
                    self.assertIn("## Read artifacts", body)
                    self.assertNotIn("## Manager intake", body)
                    self.assertNotIn("as Leader", body)
                leader = assets.skills("team_leader", {}, "demo", "third", cache)
                self.assertIn("## Plan as Leader", leader["task-management"])
                manager = assets.skills("manager", {}, "demo", "third", cache)
                self.assertIn("## Manager intake", manager["task-management"])
                self.assertNotIn("## Execute as Worker", manager["task-management"])
                self.assertNotIn("custom", assets.skills("worker", {}, "demo", "third", cache))
            task = Path(root) / "tasks/owned"
            out = task / "workspace"
            context = dict(execution="owned", context=dict(taskDirectory=str(task),
                           outputDirectory=str(out), scratchDirectory=str(task / "scratch")))
            target = out / "test.txt"
            workspace.invoke(context, "write_text", dict(path=str(target), text="hello"))
            self.assertEqual(workspace.invoke(context, "read_text", dict(path=str(target))), "hello")
            (out / "escape").symlink_to(account.ROOT)
            for path in [out / "escape/canary", out / "../input", task / "inputs/doc", "/proc/1/environ"]:
                with self.assertRaises(ValueError):
                    workspace.invoke(context, "write_text", dict(path=str(path), text="bad"))

    def test_task_attention_reaches_shared_consumer_only(self):
        import inbox
        room, own, human = "!task:test", "@worker:test", "@user:test"
        managed = object.__new__(inbox.Managed)
        managed.owners, managed.rooms = {}, {room: "team"}
        managed.agents, managed.own = {own}, own
        managed.transport = {"groupPolicy": "allowlist", "groupAllowFrom": [human]}
        answer = {"kind": "ask_user", "agent_id": own, "confirmation_id": "attention:t:n",
                  "responses": [{"id": "decision", "selected": ["yes"]}]}
        content = {"msgtype": "m.text", "body": "yes", ANSWER: answer}
        raw = dict(type="m.room.message", event_id="$answer", sender=human, content=content)
        matrix = inbox.WorkerMatrix("antigravity", recovery=Mock())
        matrix.input = Mock(return_value=None)
        sync = inbox.RawWorkerSync(matrix, None, own, managed.classify, None)
        sync.checked_rooms.add(room)
        with patch("runtime_hitl.consume_attention", return_value=True) as consume:
            rows = sync.inputs(room, [raw])
            self.assertEqual([item["intent"] for item in rows], ["context"])
            self.assertNotIn("work", rows[0])
            consume.assert_called_once_with(room, "$answer", rows[0]["input"])
        self.assertIsNone(inbox.parse(room, raw, managed.rooms, own, managed.agents, managed.transport))
        for invalid in [
            dict(raw, sender="@stranger:test"), dict(raw, sender=own),
            dict(raw, unsigned={"redacted_because": {"event_id": "$redact"}}),
            dict(raw, content={**content, "m.new_content": {}}),
            dict(raw, content={**content, ANSWER: dict(answer, confirmation_id="native")}),
            dict(raw, content={**content, ANSWER: dict(answer, kind="tool_approval")}),
            dict(raw, content={**content, "org.agentteams.coordination": {}}),
            dict(raw, content={**content, ANSWER: dict(answer, agent_id="@another:test")}),
        ]:
            self.assertIsNone(managed.classify(room, invalid))
        self.assertIsNone(managed.classify("!unknown:test", raw))
        managed.rooms[room] = "personal"
        self.assertIsNone(managed.classify(room, raw))
        managed.rooms[room] = "team"
        managed.transport = {"groupPolicy": "disabled"}
        self.assertIsNone(managed.classify(room, raw))

    def test_verified_self_wake(self):
        import inbox
        own, room = "@bot:test", "!one:test"
        event = dict(event_id="$wake", type="m.room.message", sender=own,
                     content=dict(msgtype="m.text", body="untrusted"))
        scope = ({room: "personal"}, own, set(), {})
        self.assertIsNone(inbox.parse(room, event, *scope))
        event["content"]["org.agentteams.coordination"] = {}
        with patch("task_coordination.notification") as verify:
            verify.return_value = dict(session_id="bg:unique", text="verified",
                                       meta=dict(teamharness_coordination=dict(kind="assistant_digest")))
            msg = inbox.parse(room, event, *scope)[2]
            self.assertEqual(msg["body"], "verified")
            self.assertEqual(msg["coordination_session"], "bg:unique")
            verify.assert_called_once_with(event["content"], room, own, own, event_id="$wake")

    def test_manager_inbox(self):
        import inbox
        from tempfile import TemporaryDirectory
        client = Mock()
        room, admin, bot = "!direct:test", "@admin:test", "@bot:test"
        raw = dict(room_id=room, event_id="$user", type="m.room.message",
                   sender=admin, content=dict(msgtype="m.text", body="message"))
        batch = dict(next_batch="after", rooms={"join": {room: {"timeline": {"events": [raw]}}}})
        client.sync.return_value = batch
        def request(method, path, *_):
            if path.endswith("joined_members"):
                return {"joined": {admin: {}, bot: {}}}
            return raw
        client.request.side_effect = request
        b = bridge.Bridge(sqlite3.connect(":memory:", check_same_thread=False), account.Login())
        b.chat = Mock()
        with TemporaryDirectory() as root, patch.object(inbox, "require_unencrypted_room"):
            with patch.object(inbox.Receipts, "start_direct", side_effect=OSError):
                with self.assertRaises(OSError):
                    inbox.direct(b, client, bot, {room: "personal"}, set(), {}, admin, {}, Path(root))
                self.assertIsNone(b.get("cursor/" + bot))
                b.chat.assert_not_called()
            for _ in range(2):
                inbox.direct(b, client, bot, {room: "personal"}, set(), {}, admin, {}, Path(root))
                for thread in list(b.sessions.active.values()):
                    thread.join(5)
            self.assertEqual(b.get("cursor/" + bot), "after")
            b.chat.assert_called_once()
        b.db.close()

    def test_manager_delivery_after_native_commit(self):
        import turn
        from mcp.common import task_native
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        b = bridge.Bridge(db, account.Login())
        env = dict(AGENTTEAMS_AGENT_ROLE="manager", AGENTTEAMS_CONTROLLER_URL="http://controller.invalid",
                   TEAMHARNESS_WORKSPACE="/tmp")
        msg = dict(room_id="!original:test", event_id="$source", sender="@admin:test", body="Which file?")
        data = dict(eventId="delivery", taskId="task-1", roomId=msg["room_id"], reportMessageId="$report",
                    report="Verified result", status="completed", sourceEventId="$original",
                    artifacts=[dict(name="result.txt", taskId="exec-1", artifactId="a1", messageId="$file")])
        def fixture(env, request):
            if request["operation"] == "delivery_context":
                return task_native.invoke(request, get_json=lambda _: dict(deliveries=[data]))
            return []
        context = dict(role="manager", sources=[])
        with patch.object(bridge, "worker", side_effect=fixture), patch.object(turn, "worker", return_value=[]), \
                patch.object(account, "signed_in", return_value=True), patch.object(bridge, "Record") as record, \
                patch.object(bridge.acp, "turn", return_value=("ref", "answer", None)) as infer:
            record.return_value.marker = "marker"
            record.return_value.resume.side_effect = lambda ref: ref
            record.return_value.commit.side_effect = [bridge.RecoveryConflict("unconfirmed"), None, None, None, None]
            def ask(body):
                b.run(msg["room_id"], body, env, client=Mock(), msg=msg, context=context)
                return infer.call_args.args[0]
            with self.assertRaises(bridge.RecoveryConflict):
                ask("Which file?")
            self.assertIn("result.txt", ask("Which file?"))
            self.assertNotIn("result.txt", ask("Next request"))
            record.return_value.resume.side_effect = lambda ref: None
            self.assertIn("result.txt", ask("New session"))

    def test_acp_protocol_failures(self):
        import acp
        import io
        def session(*rows):
            proc = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(
                b"".join(json.dumps(row).encode() + b"\n" for row in rows)))
            s = acp.Session(proc, lambda: False, Mock())
            s.session = "this"
            return s

        for error, expected in ((dict(code=-32000), acp.LoginRequired),
                                (dict(code=429), acp.QuotaExhausted),
                                (dict(code=-32603, message="RESOURCE_EXHAUSTED"), acp.QuotaExhausted),
                                (dict(code=-32603, message="trace 14291"), RuntimeError)):
            with self.subTest(error=error), self.assertRaises(expected):
                session(dict(id=1, error=error)).rpc("session/prompt")
        for rows in [[], [dict(id=2, result={})], [dict(id=True, result={})],
                     [dict(id=1, result=None)], [dict(id=1, error="broken")], [[]]]:
            with self.subTest(rows=rows), self.assertRaises(RuntimeError):
                session(*rows).rpc("session/prompt")
        stalled = session()
        with patch.dict(os.environ, AGENTTEAMS_AGY_PROMPT_TIMEOUT_SECONDS="1800"), \
                patch.object(acp.time, "monotonic", side_effect=[0, 1801]), self.assertRaises(TimeoutError):
            stalled.rpc("session/prompt")
        with patch.object(acp.time, "monotonic", return_value=3601):
            self.assertTrue(session(dict(id=1, result={"ok": True})).rpc("session/prompt")["ok"])
        stopped = session()
        stopped.cancelled = lambda: True
        with self.assertRaises(InterruptedError):
            stopped.rpc("session/prompt")
        self.assertEqual(json.loads(stopped.proc.stdin.getvalue().splitlines()[-1])["method"], "session/cancel")
        crossed = session(dict(method="session/request_permission", id=3, params=dict(sessionId="other")),
                          dict(method="session/update", params=dict(sessionId="other", update=dict(
                              sessionUpdate="agent_message_chunk", content=dict(text="not ours")))),
                          dict(id=1, result=dict(stopReason="end_turn")))
        crossed.rpc("session/prompt")
        crossed.approval.assert_not_called()
        self.assertEqual(crossed.answer, [])

    def test_http_session_and_receipts(self):
        import turn
        import task_operation
        from types import SimpleNamespace
        state = SimpleNamespace(epoch=0, mode="ok", calls=[])
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = request["method"]
                if method == "initialize":
                    state.epoch += 1
                    result = dict(protocolVersion="2025-06-18")
                elif method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                elif method == "tools/list":
                    result = dict(tools=[dict(name="lookup", inputSchema={"type": "object"},
                                              annotations=dict(readOnlyHint=state.mode != "changed")),
                                         dict(name="publish", inputSchema={"type": "object"})])
                else:
                    state.calls.append((self.headers.get("Mcp-Session-Id"), request["params"]["name"]))
                    if state.mode in ("expired", "changed"):
                        if state.mode == "expired":
                            state.mode = "ok"
                        self.send_response(404)
                        self.end_headers()
                        return
                    if state.mode == "drop":
                        return
                    result = dict(content=[dict(type="text", text="response")], isError=state.mode == "business",
                                  _meta=dict(error_code="MCP_NOT_DISPATCHED", confirmed=True))
                    if state.mode == "invalid":
                        result["isError"] = "false"
                self.send_response(200)
                self.send_header("Mcp-Session-Id", str(state.epoch))
                self.end_headers()
                self.wfile.write(json.dumps(dict(jsonrpc="2.0", id=request["id"], result=result)).encode())

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as service:
            threading.Thread(target=service.serve_forever, daemon=True).start()
            self.addCleanup(service.shutdown)
            url = "http://127.0.0.1:" + str(service.server_port)
            remote_tool = remote.Remote(dict(name="sample", url=url + "/mcp-servers/sample/mcp"), url, "fixture")
            def forward(packet):
                params = packet["params"]
                if params["name"] == "_native_remote_policy":
                    policy = dict(read_only=remote_tool.read_only(params["arguments"]["args"]))
                    return dict(result=dict(content=[dict(text=json.dumps(policy))]))
                return dict(result=remote_tool.call(params["arguments"], None))

            def execute(name, mode, message=False):
                state.mode = mode
                owner = Mock()
                identity = {"event_key": "event"} if message else {"task_id": "task"}
                subject = SimpleNamespace(identity=identity, owner=owner, registrations={}, record=Mock())
                args = dict(tool=name, arguments={"read_only": True})
                request = dict(params=dict(name="remote_sample", arguments=args))
                begin = owner.message_begin_tools if message else owner.begin_tools
                finish = owner.message_finish_tools if message else owner.finish_tools
                begin.return_value = "op"
                try:
                    turn.Turn.execute(subject, request, forward, "remote_sample", "call", args)
                except Exception:
                    finish.assert_not_called()
                    subject.record.checkpoint.assert_not_called()
                    raise
                receipt = finish.call_args.args[2]
                calls = begin.call_args.args[1]
                self.assertEqual(calls[0]["read_only"], name == "lookup")
                _, cp = task_operation.begin({}, "anchor", calls)
                task_operation.result_bytes(cp, cp["operation"]["id"], receipt)
                subject.record.checkpoint.assert_called_once()
                return receipt[0]

            self.assertEqual(execute("lookup", "expired")["status"], "success")
            self.assertEqual(state.calls, [("1", "lookup"), ("2", "lookup")])
            with self.assertRaises(remote.LostSession):
                execute("publish", "expired")
            self.assertEqual(state.calls[2:], [("2", "publish")])
            self.assertEqual(execute("publish", "business", True)["status"], "error")
            self.assertNotIn("effect", execute("publish", "business"))
            self.assertEqual(state.calls[3], ("3", "publish"))
            self.assertEqual(execute("lookup", "business")["effect"], "none")
            self.assertEqual(execute("lookup", "ok")["status"], "success")
            with self.assertRaises(http.client.RemoteDisconnected):
                execute("publish", "drop")
            with self.assertRaises(RuntimeError):
                execute("publish", "invalid")
            with self.assertRaisesRegex(ValueError, "binding changed"):
                execute("lookup", "changed")
            self.assertEqual(len(state.calls), 10)
            service.shutdown()
        self.assertEqual(execute("publish", "ok")["error_code"], "MCP_NOT_DISPATCHED")

    def test_remote(self):
        url = "https://gateway.test"
        binding = {"name": "git", "url": url + "/mcp-servers/git/mcp"}
        session = remote.Remote(binding, url, "fixture")
        with self.assertRaises(ValueError):
            remote.Remote(dict(binding, url="https://untrusted.test/mcp-servers/git/mcp"), url, "fixture")
        schema = dict(name="read", inputSchema={"type": "object"}, annotations=dict(readOnlyHint=True))
        init = [dict(protocolVersion="2025-06-18"), None, dict(tools=[schema])]
        result = dict(content=[dict(type="text", text="ok")], _meta={"confirmed": True})
        with patch.object(session, "send", side_effect=[*init, remote.LostSession(), *init, result]) as send:
            self.assertEqual(session.call({"tool": "read"}, None), dict(content=result["content"], isError=False))
            self.assertEqual(send.call_count, 8)
        with patch.object(session, "send", side_effect=TimeoutError) as send:
            with self.assertRaises(TimeoutError):
                session.call({"tool": "read"}, None)
            send.assert_called_once()

    def test_question_batch_rejects_missing_repeated_and_unknown_answers(self):
        client = Mock()
        client.request.return_value = {"joined": {"@admin:test": {}, "@bot:test": {}}}
        gate = Interaction(client, "!one:test", "@bot:test", "@admin:test",
                           {"member": {"personalRoomId": "!one:test"}}, "@admin:test")
        def sync(cursor, _):
            if not cursor:
                return {"next_batch": "first"}
            card = client.send_content.call_args.args[1]["org.agentteams.run"]["blocks"][0]
            def vote(rows):
                answer = dict(kind="ask_user", agent_id="@bot:test", confirmation_id=card["confirmation_id"],
                              responses=rows)
                return dict(sender="@admin:test", event_id="$answer", type="m.room.message", content={ANSWER: answer})
            first = dict(id="q1", selected=["1", "0"])
            second = dict(id="q2", selected=[], custom="explain")
            votes = [vote([first]), vote([first, first]), vote([dict(first, selected=["9"]), second]),
                     vote([dict(first, selected=["0", "0"]), second]), vote([second, first]),
                     vote([first, dict(second, custom="late")])]
            return {"next_batch": "after", "rooms": {"join": {"!one:test": {"timeline": {"events": votes}}}}}
        client.sync.side_effect = sync
        result = gate.ask(questions=[dict(question="Which?", multi_select=True, options=["a", "b"]),
                                     dict(question="Why?")])
        self.assertEqual(result["responses"], [dict(id="q1", selected=["1", "0"], custom=""),
                                               dict(id="q2", selected=[], custom="explain")])
        self.assertEqual(client.send_content.call_args.args[1]["org.agentteams.run"]["blocks"][0]["status"],
                         "answered")
        for args in ({"questions": []}, {"questions": [{"question": "x"}], "question": "mixed"},
                     {"question": "x", "options": ["y", "y"]}, {"question": "x", "multi_select": "false"}):
            with self.assertRaises(ValueError):
                gate.ask(**args)
        self.assertEqual(client.send_content.call_count, 2)

    def test_ask(self):
        client = Mock()
        client.request.return_value = {"joined": {"@admin:test": {}, "@bot:test": {}}}
        gate = Interaction(client, "!one:test", "@bot:test", "@admin:test",
                           {"member": {"personalRoomId": "!one:test"}}, "@admin:test")
        def sync(cursor, _):
            if not cursor:
                return {"next_batch": "first"}
            block = client.send_content.call_args.args[1]["org.agentteams.run"]["blocks"][0]
            answer = dict(kind="ask_user", agent_id="@bot:test", confirmation_id=block["confirmation_id"],
                          responses=[dict(id="q", selected=["1"])])
            raw = dict(sender="@admin:test", event_id="$answer", type="m.room.message", content={ANSWER: answer})
            return {"next_batch": "end", "rooms": {"join": {"!one:test": {"timeline": {"events": [raw]}}}}}
        client.sync.side_effect = sync
        self.assertEqual(gate.ask("Pick", ["A", "B"])["responses"][0]["selected"], ["1"])

    def test_task_redelivery_finishes_original_tool_lane(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        b = bridge.Bridge(db, account.Login())
        recovery = Mock(process="proc")
        execution = dict(process_id="proc", instance_id="member", runtime="antigravity",
                         generation=3, state="active", checkpoint=dict(delivery="pending"))
        task = dict(task_id="id", room_id="!room:test", execution=execution, status="completed",
                    task_plan_id="plan", submission_id="sent")
        recovery.claim.return_value = dict(task=task, saved_result="done")
        recovery.current.return_value = task
        snapshot = dict(instance_id="member", tasks=[dict(team_id="team", task=task)])
        with patch.object(bridge, "publish_raw_saved", return_value="$sent") as publish:
            b.tasks(recovery, Mock(), "@worker:test", {}, snapshot)
        fields = publish.call_args.kwargs["content"]
        self.assertEqual(fields["org.agentteams.run_id"], "task:team:id:3")
        self.assertEqual(fields["org.agentteams.run"], dict(version="1", run_id="task:team:id:3",
                                                            blocks=[dict(type="text", text="done")]))
        recovery.delivered.assert_called_once_with("id", "team", "$sent")

    def test_failed_turn_generation_and_retry_fence(self):
        from task_recovery import Recovery
        for outcome in ("verified", "unknown", "cancelled", "unavailable"):
            with self.subTest(outcome=outcome):
                db = sqlite3.connect(":memory:")
                self.addCleanup(db.close)
                b = bridge.Bridge(db, account.Login())
                recovery = Mock(process="proc")
                execution = dict(process_id="proc", instance_id="member", runtime="antigravity",
                                 generation=1, state="active", checkpoint=dict(version=2,
                                 operation=dict(state="unknown" if outcome == "unknown" else "verified")))
                task = dict(task_id="id", room_id="!room:test", execution=execution, status="in_progress")
                recovery.claim.return_value = dict(task=task, spec="task")
                recovery.current.return_value = task
                recovery.release_failed_turn.side_effect = lambda identity: Recovery.release_failed_turn(recovery, identity)
                snapshot = dict(instance_id="member", tasks=[dict(team_id="team", task=task)])
                def run():
                    b.tasks(recovery, Mock(), "@worker:test", dict(AGENTTEAMS_AGENT_ROLE="worker"), snapshot)
                error = bridge.acp.TransportClosed if outcome != "cancelled" else bridge.Stopped
                with patch.object(b, "run", side_effect=error) as infer, \
                        patch.object(bridge, "worker", return_value=dict(execution="id", context={})):
                    if outcome == "cancelled":
                        run()
                        recovery.release_failed_turn.assert_not_called()
                        continue
                    if outcome == "unavailable":
                        recovery.checkpoint.side_effect = [OSError("offline"), None]
                        with self.assertRaises(OSError):
                            run()
                    else:
                        with self.assertRaises(error):
                            run()
                    run()
                    self.assertEqual(infer.call_count, 1)
                    if outcome == "unknown":
                        recovery.checkpoint.assert_not_called()
                        continue
                    self.assertTrue(recovery.checkpoint.call_args.kwargs["release"])
                    self.assertEqual(recovery.checkpoint.call_args.kwargs["expected_identity"]["generation"], 1)
                    count = recovery.checkpoint.call_count
                    execution["generation"] += 1
                    with self.assertRaises(error):
                        run()
                    run()
                    self.assertEqual(infer.call_count, 2)
                    self.assertEqual(recovery.checkpoint.call_count, count)

    def test_failed_card_send_retries_without_restart(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        owner = bridge.Bridge(db, account.Login())
        gate = Interaction(Mock(), "!one:test", "@bot:test", "@admin:test", {}, "@admin:test")
        gate.receipts = owner
        gate.client.sync.return_value = {"next_batch": "before"}
        for key, sends, status in [
            ("lost-ack", [OSError("unknown delivery")], "cancelled"),
            ("lost-close", ["$pending", OSError("offline")], "expired"),
        ]:
            with self.subTest(key=key):
                gate.client.send_content.side_effect = sends
                def card(state):
                    return {APPROVAL: dict(request_id=key, status=state)}
                with self.assertRaises(OSError):
                    gate.wait(key, card, self.fail, timeout=0)
                sink = Mock()
                owner.retire_waiters(sink, "@other:test")
                sink.send_content.assert_not_called()
                sink.send_content.side_effect = [OSError("still offline"), "$sent"]
                for _ in range(3):
                    owner.retire_waiters(sink, "@bot:test")
                self.assertEqual(sink.send_content.call_count, 2)
                for sent in sink.send_content.call_args_list:
                    self.assertEqual(sent.args, ("!one:test", card(status), "agy/" + key + "/" + status))
                self.assertEqual(db.execute("SELECT count(*) FROM waiters").fetchone()[0], 0)

    def test_approval_receipt_retry_does_not_replay_permission(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        owner = bridge.Bridge(db, account.Login())
        client = Mock()
        client.request.return_value = {"joined": {"@admin:test": {}, "@bot:test": {}}}
        gate = Interaction(client, "!one:test", "@bot:test", "@admin:test",
                           {"member": {"personalRoomId": "!one:test"}}, "@admin:test")
        gate.receipts = owner
        client.sync.side_effect = self.approver(client)
        client.send_content.side_effect = ["$pending", OSError("lost response")]
        args = dict(ServerName="team", ToolName="read_text", Arguments={"path": "test.txt"})
        call = dict(name="call_mcp_tool", toolCallId="request", rawInput=args, args=args)
        frame = dict(toolCall=call, options=[dict(kind="allow_once", optionId="yes")])
        with patch("interactions.approval_mode", return_value="ask"):
            with self.assertRaises(OSError):
                gate.permission(frame)
            sent = client.send_content.call_args.args
            self.assertEqual(sent[1][APPROVAL]["status"], "approved")
            sink = Mock()
            owner.retire_waiters(sink, "@bot:test")
            owner.retire_waiters(sink, "@bot:test")
            sink.send_content.assert_called_once_with(*sent)
            self.assertIsNone(gate.permission(frame))
            self.assertEqual(client.send_content.call_count, 2)

    def test_old_waiter_is_retired_by_the_same_member(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        first = bridge.Bridge(db, account.Login())
        client = Mock()
        gate = Interaction(client, "!one:test", "@bot:test", "@admin:test", {}, "@admin:test")
        gate.receipts = first
        client.sync.side_effect = [{"next_batch": "before"}, RuntimeError("transport lost")]
        client.send_content.side_effect = ["$pending", OSError("offline")]
        with self.assertRaises(OSError):
            gate.ask(question="Pick")
        pending = client.send_content.call_args_list[0].args[1]["org.agentteams.run"]["blocks"][0]
        self.assertEqual(pending["status"], "pending")
        restored = bridge.Bridge(db, account.Login())
        sink = Mock()
        restored.retire_waiters(sink, "@other:test")
        sink.send_content.assert_not_called()
        restored.retire_waiters(sink, "@bot:test")
        restored.retire_waiters(sink, "@bot:test")
        sink.send_content.assert_called_once()
        room, content, txn = sink.send_content.call_args.args
        self.assertEqual(room, "!one:test")
        self.assertEqual(content["org.agentteams.run"]["blocks"][0], dict(pending, status="cancelled"))
        self.assertEqual(txn, "agy/" + pending["confirmation_id"] + "/cancelled")
        bridge.Bridge(db, account.Login()).retire_waiters(sink, "@bot:test")
        sink.send_content.assert_called_once()

    def test_managed_recovery_delivery(self):
        import inbox
        import hashlib
        import io
        from urllib.error import HTTPError
        managed = object.__new__(inbox.Managed)
        managed.own = "@bot:test"
        managed.bridge, managed.client, managed.matrix = Mock(), Mock(), Mock()
        matrix, client = managed.matrix, managed.client
        identity = dict(instance_id="instance", process_id="process", generation=1, event_key="key")
        body = "saved response"
        checkpoint = dict(delivery="pending", version=1, reply_txn="txn", reply_attempt={"state": "ready"},
                          result=dict(size=len(body), sha256=hashlib.sha256(body.encode()).hexdigest()))
        matrix.message_claim.return_value = dict(identity=identity, recovery="deliver", saved_result=body,
                                                 execution=dict(checkpoint=checkpoint))
        def bind(current, cp):
            client.send_content.assert_not_called()
            return dict(execution=dict(**current, runtime="antigravity", state="active", checkpoint=cp))
        matrix.message_checkpoint.side_effect = bind
        def request(method, path, data):
            if path.endswith("/m.room.encryption/"):
                raise HTTPError(path, 404, "", {}, io.BytesIO(b'{"errcode":"M_NOT_FOUND"}'))
            if path.endswith("/whoami"):
                return dict(user_id=managed.own, device_id="dev")
            if "/messages?" in path:
                return dict(chunk=[dict(sender=managed.own, type="m.room.message", event_id="$sent",
                            content={"org.agentteams.reply_txn": "txn", "msgtype": "m.text", "body": body})])
            self.fail(path)
        client.request.side_effect = request
        client.send_content.return_value = "$sent"
        msg = dict(room_id="!room:test", event_id="$source")
        managed.message("key", "room", msg, {})
        matrix.message_checkpoint.assert_called_once()
        matrix.message_delivered.assert_called_once_with(identity, "$sent")
        self.assertEqual(client.send_content.call_args.args[1]["m.relates_to"]["m.in_reply_to"]["event_id"], "$source")
        checkpoint["reply_attempt"] = dict(state="sending", user_id=managed.own, device_id="old")
        managed.message("key", "room", msg, {})
        self.assertEqual(matrix.message_delivered.call_count, 2)
        client.send_content.assert_called_once()
        managed.bridge.run.assert_not_called()
        checkpoint["result"]["sha256"] = "0" * 64
        with self.assertRaises(bridge.RecoveryConflict):
            managed.message("key", "room", msg, {})
        client.send_content.assert_called_once()

    def test_provider_pause(self):
        for failure, notice in [(bridge.acp.LoginRequired, "expired"), (bridge.acp.QuotaExhausted, "quota")]:
            login = account.Login()
            client = Mock()
            b = bridge.Bridge(sqlite3.connect(":memory:"), login)
            try:
                with patch.object(b, "execute", side_effect=failure("sensitive details")) as call:
                    for _ in range(2):
                        with self.assertRaises(InterruptedError):
                            b.run("key", "hello", {}, client=client, msg=dict(room_id="!one:test"))
                    call.assert_called_once()
                self.assertTrue(account.Login().paused())
                self.assertFalse(login.request("status", "")["authenticated"])
                client.send_text.assert_called_once()
                self.assertIn(notice, client.send_text.call_args.args[1])
                self.assertNotIn("sensitive", str(client.send_text.call_args))
            finally:
                (account.STATE / "paused").unlink(missing_ok=True)
                b.db.close()

    def test_public_roster(self):
        from turn import Turn
        class Directory(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer fixture":
                    return self.send_error(403)
                data = {"/api/v1/teams/team-api": dict(name="team-api", members=[
                            dict(name="developer", matrixUserID="@dev:test")]),
                        "/api/v1/teams": dict(teams=[dict(name="team-api", leaderName="lead")]),
                        "/api/v1/workers": dict(workers=[dict(name="lead", matrixUserID="@lead:test")])}
                if self.path not in data:
                    return self.send_error(404)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data[self.path]).encode())
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Directory) as api:
            threading.Thread(target=api.serve_forever, daemon=True).start()
            config = Path("/tmp/registered.yaml")
            config.write_text("team: {name: 研发小队, resourceName: team-api}")
            config.chmod(0o644)
            env = dict(TEAMHARNESS_RUNTIME_CONFIG=str(config), TEAMHARNESS_WORKSPACE="/tmp",
                       AGENTTEAMS_CONTROLLER_URL=f"http://127.0.0.1:{api.server_port}",
                       AGENTTEAMS_AUTH_TOKEN="fixture", AGENTTEAMS_MATRIX_DOMAIN="test",
                       AGENTTEAMS_MATRIX_USER_ID="@bot:test", PATH=os.environ["PATH"])
            for role, expected in (("leader", "@dev:test"), ("manager", "@lead:test"), ("worker", None)):
                env["AGENTTEAMS_AGENT_ROLE"] = role
                adapter = Turn(env, Mock(), dict(room_id="!room:test", sender="@user:test", event_id="$test"),
                               dict(role=role), lambda: False)
                if expected:
                    self.assertIn(expected, json.dumps(adapter.context["roster"]))
                else:
                    self.assertNotIn("roster", adapter.context)
            api.shutdown()

    @unittest.skipUnless(os.getenv("AGENTTEAMS_AGY_PROJECT_EXEC") == "1", "requires the coding profile")
    def test_project_tool_transport(self):
        context = dict(role="worker", execution="demo", context=dict(
            taskDirectory="/tmp/tasks/demo", outputDirectory="/tmp/tasks/demo/out"))
        rows = [dict(method="native/context", params=context),
                dict(jsonrpc="2.0", id=1, method="tools/list"),
                dict(jsonrpc="2.0", id=2, method="tools/call",
                     params=dict(name="execute_command", arguments=dict(command="git init -q && echo delivered")))]
        proc = subprocess.run(["/opt/venv/bin/python", "-I", "/opt/at/tools.py"],
                              user=account.TOOL_UID, group=account.TOOL_UID, extra_groups=[],
                              env=dict(AGENTTEAMS_AGENT_ROLE="worker", AGENTTEAMS_AGY_PROJECT_EXEC="1"),
                              input="".join(json.dumps(row) + "\n" for row in rows), capture_output=True,
                              check=True, text=True, timeout=20)
        listing, refused = map(json.loads, proc.stdout.splitlines())
        self.assertEqual(sum(t["name"] == "execute_command" for t in listing["result"]["tools"]), 1)
        self.assertTrue(refused.get("error") or refused.get("result", {}).get("isError"))
        from turn import Turn
        turn = Turn(dict(AGENTTEAMS_AGENT_ROLE="worker"), Mock(),
                    dict(room_id="!room:test", sender="@user:test", event_id="$test"),
                    context, lambda: False)
        turn.controls = Mock()
        with self.assertRaises(PermissionError):
            turn.dispatch(rows[-1], Mock())
        turn.allowed["once"] = dict(ServerName="team", ToolName="execute_command",
                                    Arguments=rows[-1]["params"]["arguments"])
        reply = turn.dispatch(rows[-1], Mock(side_effect=AssertionError("sent to ordinary MCP")))
        self.assertIn("exited 0. delivered", reply["result"]["content"][0]["text"])
        with self.assertRaises(PermissionError):
            turn.dispatch(rows[-1], Mock())

    def test_real_acp(self):
        settings = account.ROOT / ".gemini/antigravity-cli/settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text('{"modelProvider":"gemini"}')
        subprocess.run(["chown", "-R", "10301:10301", account.ROOT], check=True)
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model) as httpd:
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            def launch(*args):
                # Test transport only. Loopback is the only available interface.
                env = dict(PATH="/usr/local/bin:/usr/bin:/bin", HOME=str(account.ROOT),
                           GEMINI_API_KEY="offline-fixture",
                           GOOGLE_GEMINI_BASE_URL="http://fixture.invalid")
                # Exercise actual CLI routing through a loopback proxy fixture.
                with patch.dict(os.environ, {"AT_LOGIN_HTTP_PROXY": "http://127.0.0.1:" + str(httpd.server_port)}):
                    env.update(account.login_proxy())
                return subprocess.Popen(["agy", "--no-server", *args], cwd="/opt/at/empty",
                    user=10301, group=10301, extra_groups=[], env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, start_new_session=True)
            with patch.object(account, "launch", launch), patch.object(account, "signed_in", return_value=True):
                httpd.confirmed = 0
                for role in bridge.PROMPTS:
                    httpd.asked = False
                    env = dict(PATH=os.environ["PATH"], HOME="/tmp", AGENTTEAMS_AGENT_ROLE=role,
                               TEAMHARNESS_WORKSPACE="/tmp")
                    client = Mock()
                    config = Path("/tmp/approval.yaml")
                    config.write_text("member: {personalRoomId: '!one:test'}\ndesired: {approvalMode: ask}")
                    config.chmod(0o644)
                    env.update(TEAMHARNESS_RUNTIME_CONFIG=str(config), AGENTTEAMS_MATRIX_DOMAIN="test",
                               AGENTTEAMS_MATRIX_USER_ID="@bot:test")
                    waiting, release, other = threading.Event(), threading.Event(), threading.Event()
                    def sync(cursor, timeout):
                        if cursor:
                            waiting.set()
                            if not release.wait(45):
                                raise TimeoutError()
                        return self.approver(client)(cursor, timeout)
                    client.sync.side_effect = sync
                    client.send_text.side_effect = lambda room, *a, **k: other.set() if room == "!two:test" else None
                    client.request.return_value = {"joined": {"@admin:test": {}, "@bot:test": {}}}
                    b = bridge.Bridge(sqlite3.connect(":memory:", check_same_thread=False), account.Login())
                    b.assets.current = {"demo": "fixture-skill-snapshot"}
                    def submit(i, room):
                        msg = dict(room_id=room, event_id=f"${i}", sender="@admin:test", body="hello")
                        return b.sessions.submit(("direct", room), b.chat, client, msg, env)
                    try:
                        self.assertTrue(submit(0, "!one:test"))
                        self.assertTrue(waiting.wait(20))
                        self.assertFalse(submit(2, "!one:test"))
                        self.assertTrue(submit(1, "!two:test"))
                        self.assertTrue(other.wait(20))
                        self.assertEqual(client.send_text.call_count, 1)
                    finally:
                        release.set()
                        for thread in list(b.sessions.active.values()):
                            thread.join(20)
                    self.assertFalse(b.sessions.active)
                    self.assertEqual(client.send_text.call_count, 2)
                    for i, room in enumerate(["!one:test", "!two:test", "!one:test"]):
                        msg = dict(room_id=room, event_id=f"${i}", sender="@admin:test", body="hello")
                        b.chat(client, msg, env)
                        b.chat(client, msg, env)
                        self.assertEqual(client.send_text.call_args.args[1], "offline reply")
                    self.assertEqual(client.send_text.call_count, 3)
                    b.context_member = role, "fixture"
                    stats = b.context("!two:test", "get")
                    self.assertEqual(stats["status"], "ready")
                    self.assertGreater(stats["window_tokens"], 0)
                    self.assertEqual(b.db.execute("SELECT count(distinct v) FROM state WHERE k LIKE 'session/%'").fetchone()[0], 2)
                    for (ref,) in b.db.execute("SELECT v FROM state WHERE k LIKE 'session/%'"):
                        self.assertTrue(journal.digest(ref))
                        inputs = [json.loads(line) for line in journal.transcript(ref).read_text().splitlines()]
                        self.assertEqual(sum("fixture-skill-snapshot" in row.get("content", "") for row in inputs
                                             if row.get("type") == "USER_INPUT" and row.get("status") == "DONE"), 1)
                        with self.assertRaises(bridge.RecoveryConflict):
                            journal.evidence(ref, "absent-source")
                    b.db.close()
                    self.assertEqual([call.args[1][APPROVAL]["status"] for call in client.send_content.call_args_list
                                      if APPROVAL in call.args[1]], ["pending", "approved"])
                    blocks = [call.args[1]["org.agentteams.run"]["blocks"][0] for call in client.send_content.call_args_list
                              if "org.agentteams.run" in call.args[1]]
                    self.assertEqual([b["status"] for b in blocks], ["running", "succeeded"])
                self.assertEqual(httpd.confirmed, 3)
                # A rejected call can close the CLI turn with no assistant text.
                # The Matrix decision is already visible. Never replay this input.
                httpd.asked = False
                def reject(cursor, timeout):
                    batch = self.approver(client)(cursor, timeout)
                    if cursor:
                        batch["rooms"]["join"]["!one:test"]["timeline"]["events"][-1]["content"][ANSWER]["answer"] = "rejected"
                    return batch
                client.reset_mock()
                client.sync.side_effect = reject
                b = bridge.Bridge(sqlite3.connect(":memory:"), account.Login())
                msg = dict(room_id="!one:test", event_id="$rejected", sender="@admin:test", body="hello")
                b.chat(client, msg, env)
                b.chat(client, msg, env)
                self.assertEqual([call.args[1][APPROVAL]["status"] for call in client.send_content.call_args_list
                                  if APPROVAL in call.args[1]], ["pending", "rejected"])
                self.assertFalse(any("org.agentteams.run" in call.args[1] for call in client.send_content.call_args_list))
                self.assertEqual(httpd.confirmed, 3)
                b.db.close()
                client.sync.side_effect = sync
                client.reset_mock()
                httpd.asked, httpd.task, httpd.after_terminal = False, True, 0
                # Substitute only the Controller command in this disposable test.
                # Verify trusted binding through the real public Task protocol.
                fake = Path("/tmp/bin/agt")
                fake.parent.mkdir()
                fake.parent.chmod(0o755)
                notice = ("已受理「Review」，接下来在任务房间规划和执行。"
                          "[查看任务](#workbench/tasks/main-1/collaboration?room=%21task%3Atest)")
                fixture = dict(ok=True, sourceEventId="$create", displayText=notice,
                               task=dict(id="main-1", title="Review", kind="main", status="planned", roomId="!task:test"),
                               notification=dict(recipient="lead", status="queued", eventId="notice"))
                fake.write_text("#!/bin/sh\nset -eu\ntest \"$AGENTTEAMS_ORIGIN_EVENT_ID\" = '$create'\n"
                                "test \"$AGENTTEAMS_REQUESTER_USER_ID\" = '@admin:test'\n"
                                "echo '" + json.dumps(fixture) + "'\n")
                fake.chmod(0o755)
                env.update(AGENTTEAMS_AGENT_ROLE="team_leader", PATH="/tmp/bin:" + os.environ["PATH"])
                b = bridge.Bridge(sqlite3.connect(":memory:"), account.Login())
                msg = dict(room_id="!one:test", event_id="$create", sender="@admin:test", body="Review")
                b.chat(client, msg, env)
                self.assertEqual(client.send_text.call_args.args[1], notice)
                self.assertEqual(httpd.after_terminal, 0)
                b.db.close()
            httpd.shutdown()
        self.assertIn("call_mcp_tool", Model.seen)
        self.assertFalse(Model.seen - {"manage_task", "list_resources", "read_resource", "call_mcp_tool"})


    def test_trace(self):
        with patch.dict(os.environ, AGENTTEAMS_OTEL_ENABLED="true", AGENTTEAMS_OTEL_CAPTURE_CONTENT="false",
                        OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:1"):
            import sys
            sys.path.insert(0, "/opt/agentteams/scripts/lib/telemetry")
            import at_telemetry
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
            sink = InMemorySpanExporter()
            provider = at_telemetry.configure(local_only=True)
            provider.add_span_processor(SimpleSpanProcessor(sink))
            tracing.configure()
            adapter = Mock(metadata=dict(room_id="!test", task_id="t"), env=dict(AGENTTEAMS_AGENT_ROLE="worker"))
            with tracing.turn("session", adapter, "hidden-prompt") as finish:
                with tracing.tool(adapter, "health", "key", {}) as complete:
                    complete(dict(content="hidden-output"))
                finish("hidden-result", None)
            tool, root = sink.get_finished_spans()
            self.assertEqual(tool.parent.span_id, root.context.span_id)
            self.assertEqual(root.attributes["agentteams.task.id"], "t")
            self.assertNotIn("hidden-", str([dict(t.attributes) for t in [tool, root]]))


if __name__ == "__main__":
    unittest.main()
