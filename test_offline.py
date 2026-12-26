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


class Coordination(unittest.TestCase):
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


class Native(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.listdir("/sys/class/net") != ["lo"] or list(account.VOLUME.iterdir()):
            raise RuntimeError("expected offline disposable container")
        account.prepare()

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
            self.assertEqual(rooms["!original:test"], "personal")
            self.assertEqual(rooms.get("!assistant:test"), "personal" if role == "team_leader" else None)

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
                    loaded = assets.skills("worker", {"skills": ["custom"]}, "demo", prefix, cache)
                    self.assertEqual(loaded["custom"], prefix)
                    self.assertIn("task-execution", loaded)
                    self.assertNotIn("resource-management", loaded)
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

    def test_remote(self):
        url = "https://gateway.test"
        binding = {"name": "git", "url": url + "/mcp-servers/git/mcp"}
        session = remote.Remote(binding, url, "fixture")
        with self.assertRaises(ValueError):
            remote.Remote(dict(binding, url="https://untrusted.test/mcp-servers/git/mcp"), url, "fixture")
        schema = dict(name="read", inputSchema={"type": "object"})
        init = [dict(protocolVersion="2025-06-18"), None, dict(tools=[schema])]
        result = dict(content=[dict(type="text", text="ok")], _meta={"confirmed": True})
        with patch.object(session, "send", side_effect=[*init, remote.LostSession(), *init, result]) as send:
            self.assertEqual(session.call({"tool": "read"}, None), dict(content=result["content"], isError=False))
            self.assertEqual(send.call_count, 8)
        with patch.object(session, "send", side_effect=TimeoutError) as send:
            with self.assertRaises(TimeoutError):
                session.call({"tool": "read"}, None)
            send.assert_called_once()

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
                           GOOGLE_GEMINI_BASE_URL="http://127.0.0.1:" + str(httpd.server_port))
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
                httpd.asked, httpd.task, httpd.after_terminal = False, True, 0
                # Substitute only the Controller command in this disposable test.
                # Verify trusted binding through the real public Task protocol.
                fake = Path("/tmp/bin/agt")
                fake.parent.mkdir()
                fake.parent.chmod(0o755)
                fixture = dict(ok=True, sourceEventId="$create",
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
                self.assertIn("main-1", client.send_text.call_args.args[1])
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
