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
import acp
import bridge


class Model(http.server.BaseHTTPRequestHandler):
    seen = set()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for tool in body.get("tools", []):
            self.seen.update(f["name"] for f in tool.get("functionDeclarations", []))
        msg = {"candidates": [{"content": {"role": "model", "parts": [{"text": "offline reply"}]},
                               "finishReason": "STOP"}]}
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


class Native(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.listdir("/sys/class/net") != ["lo"] or list(account.VOLUME.iterdir()):
            raise RuntimeError("expected offline disposable container")
        account.prepare()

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
                input=b'{"id":1,"method":"tools/list"}\n', env=env, user=10302, group=10302, extra_groups=[])
            tools = {tool["name"] for tool in json.loads(out)["result"]["tools"]}
            self.assertEqual("antigravity_member" in tools, role == "manager")
            self.assertEqual("message" in tools, role != "worker")
            self.assertIn("task", tools)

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
                for role in bridge.PROMPTS:
                    env = dict(PATH=os.environ["PATH"], HOME="/tmp", AGENTTEAMS_AGENT_ROLE=role,
                               TEAMHARNESS_WORKSPACE="/tmp")
                    client = Mock()
                    b = bridge.Bridge(sqlite3.connect(":memory:"), account.Login())
                    for i, room in enumerate(["!one:test", "!two:test", "!one:test"]):
                        msg = dict(room_id=room, event_id=f"${i}", sender="@admin:test", body="hello")
                        b.chat(client, msg, env)
                        b.chat(client, msg, env)
                        self.assertEqual(client.send_text.call_args.args[1], "offline reply")
                    self.assertEqual(client.send_text.call_count, 3)
                    self.assertEqual(b.db.execute("SELECT count(distinct v) FROM state WHERE k LIKE 'session/%'").fetchone()[0], 2)
                    b.db.close()
            httpd.shutdown()
        self.assertIn("call_mcp_tool", Model.seen)
        self.assertFalse(Model.seen - {"manage_task", "list_resources", "read_resource", "call_mcp_tool"})


if __name__ == "__main__":
    unittest.main()
