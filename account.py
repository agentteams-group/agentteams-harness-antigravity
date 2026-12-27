"""Root-only control socket. The model and MCP servers never receive this socket."""
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

VOLUME = Path("/var/lib/antigravity")
ROOT = VOLUME / "home"
STATE = VOLUME / "state"
CONTROL = Path("/dev/shm/at-native")
SOCKET = str(CONTROL / "control")
LOGIN_UID = 10301
TOOL_UID = 10302


def prepare():
    if os.getuid() != 0 or not VOLUME.is_mount():
        raise RuntimeError("private login mount required")
    os.umask(0o077)
    CONTROL.mkdir(mode=0o700, exist_ok=True)
    if CONTROL.is_symlink() or CONTROL.stat().st_uid or CONTROL.stat().st_mode & 0o077:
        raise RuntimeError("unsafe control directory")
    VOLUME.chmod(0o710)
    os.chown(VOLUME, 0, LOGIN_UID)
    for child in (STATE, ROOT):
        child.mkdir(mode=0o700, exist_ok=True)
        if child.is_symlink():
            raise RuntimeError("unsafe volume")
    if STATE.stat().st_uid or STATE.stat().st_mode & 0o077:
        raise RuntimeError("unsafe journal")
    ROOT.chmod(0o700)
    os.chown(ROOT, LOGIN_UID, LOGIN_UID)
    # Never start the model in a checkout with user-supplied agents or hooks.
    Path("/opt/at/empty").mkdir(mode=0o755, exist_ok=True)
    Path("/opt/at/empty").chmod(0o555)
    root = Path("/opt/at/empty")
    agent = root / ".agents/agents/agentteams.md"
    for path in (agent.parent.parent, agent.parent):
        path.mkdir(exist_ok=True)
        if path.is_symlink() or path.stat().st_uid:
            raise RuntimeError("untrusted agent directory")
        path.chmod(0o555)
    if agent.is_symlink() or (agent.exists() and agent.stat().st_uid):
        raise RuntimeError("untrusted agent")
    agent.write_bytes(Path("/opt/at/at.md").read_bytes())
    agent.chmod(0o444)
    hooks = root / ".agents/hooks.json"
    if hooks.is_symlink() or (hooks.exists() and hooks.stat().st_uid):
        raise RuntimeError("untrusted hooks")
    hooks.write_text(json.dumps({"agentteams": {"PreInvocation": [
        {"type": "command", "command": "/opt/venv/bin/python -I /opt/at/before_model.py"}]}}))
    hooks.chmod(0o444)
    marker = Path("/run/at-terminal")
    marker.mkdir(exist_ok=True)
    os.chown(marker, 0, LOGIN_UID)
    marker.chmod(0o710)
    if set(root.rglob("*")) != {agent.parent.parent, agent.parent, agent, hooks}:
        raise RuntimeError("untrusted native working directory")
    for uid in (TOOL_UID, LOGIN_UID):
        # The tool identity cannot traverse the login mount or control socket.
        for path in ([ROOT, CONTROL] if uid == TOOL_UID else [CONTROL]):
            if subprocess.run(["/usr/bin/test", "-x", str(path)], user=uid,
                              group=uid, extra_groups=[]).returncode != 1:
                raise RuntimeError("credential isolation check failed")


def login_proxy():
    # Never inherit ambient Docker proxy settings or pass login routing to tools.
    return {key: os.environ["AT_LOGIN_" + key]
             for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
             if os.environ.get("AT_LOGIN_" + key)}


def launch(*args):
    return subprocess.Popen(
        ["/usr/local/bin/agy", "--no-server", *args],
        env={**login_proxy(), "HOME": str(ROOT), "PATH": "/usr/local/bin:/usr/bin:/bin",
             "LANG": "C.UTF-8", "TERM": "dumb", "NO_COLOR": "1"},
        user=LOGIN_UID, group=LOGIN_UID, extra_groups=[], umask=0o077,
        cwd="/opt/at/empty", start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE if "--no-browser" in args else subprocess.DEVNULL)


def signed_in():
    with launch("login", "--status") as proc:
        try:
            proc.communicate(timeout=12)
            return proc.returncode == 0
        except subprocess.TimeoutExpired:
            proc.kill()
            return False


def login_failure(output):
    lower = output.lower()
    if b"not currently available in your location" in lower:
        return {"reason": "region_unavailable"}
    if (b"verification required" in lower or b"verify account:" in lower
            or (b"verification" in lower and b"https://accounts.google.com/v3/signin/" in output)):
        result = {"reason": "verification_required"}
        for raw in re.findall(rb'https://accounts\.google\.com/v3/signin/[^\s\x1b<>"]+', output):
            if len(raw) <= 8192 and raw.isascii() and b"\\" not in raw:
                result["url"] = raw.decode("ascii")
                break
        return result
    return {}


def google_url(text):
    for raw in re.findall(r'https://[^\s\x1b<>"]+', text):
        url = urlsplit(raw)
        if url.netloc == "accounts.google.com" and url.path.startswith("/o/oauth2/"):
            return raw
    return None


class Login:
    def __init__(self):
        self.epoch = int((STATE / "epoch").read_text()) if (STATE / "epoch").exists() else 0
        self.lock = threading.RLock()
        self.proc = None
        self.ticket = None
        self.url = None

    def paused(self):
        return (STATE / "paused").exists()

    def pause(self, epoch, reason):
        with self.lock:
            if self.epoch != epoch or self.paused():
                return False
            (STATE / "paused").write_text(reason)
            (CONTROL / "matrix").unlink(missing_ok=True)
            return True

    def invalidate(self):
        # A failed logout or partial sign-in may leave the previous CLI account usable.
        # Stop work across restarts until a new sign-in passes the CLI status check.
        (STATE / "paused").write_text("login")
        (CONTROL / "matrix").unlink(missing_ok=True)
        self.epoch += 1
        (STATE / "epoch").write_text(str(self.epoch))

    def clear(self, ticket):
        with self.lock:
            if self.proc and self.ticket == ticket:
                if self.proc.poll() is None:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
                self.proc.stdout.close()
                self.proc.stdin.close()
                self.proc.stderr.close()
                self.proc = self.ticket = self.url = None

    def request(self, action, ticket, code=""):
        with self.lock:
            if action == "logout":
                self.invalidate()
                self.clear(self.ticket)
                with launch("logout") as proc:
                    try:
                        proc.communicate(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        raise
                    if proc.returncode or signed_in():
                        raise RuntimeError("logout failed")
                return {"authenticated": False}
            if action == "status":
                return {"authenticated": not self.paused() and signed_in()}
            if not re.fullmatch("[0-9a-f]{32}", ticket):
                raise ValueError()
            if action == "models":
                if self.paused() or not signed_in():
                    raise RuntimeError("sign-in required")
                import acp
                return {"models": acp.available_models()}
            if action == "cancel":
                self.clear(ticket)
                return {"cancelled": True}
            if action == "start":
                if self.proc and self.proc.poll() is not None:
                    self.clear(self.ticket)
                if self.proc:
                    if ticket != self.ticket:
                        raise RuntimeError("busy")
                    return {"url": self.url}
                self.ticket = ticket
                self.proc = launch("login", "--no-browser")
                timer = threading.Timer(600, self.clear, args=(ticket,))
                timer.daemon = True
                timer.start()
                try:
                    data = b""
                    deadline = time.monotonic() + 15
                    while len(data) < 32768:
                        wait = max(0, deadline - time.monotonic())
                        if not select.select([self.proc.stdout], [], [], wait)[0]:
                            break
                        chunk = os.read(self.proc.stdout.fileno(), 4096)
                        if not chunk:
                            break
                        data += chunk
                        self.url = google_url(data.decode(errors="ignore"))
                        if self.url and self.url.encode() + b"\n" in data:
                            return {"url": self.url}
                    raise RuntimeError("login unavailable")
                except Exception:
                    self.clear(ticket)
                    raise
            if action == "submit" and self.proc and self.ticket == ticket:
                try:
                    if not code or len(code) > 4096 or any(c.isspace() for c in code):
                        raise ValueError()
                    self.invalidate()
                    out, err = self.proc.communicate((code + "\n").encode(), timeout=35)
                    failure = login_failure(out + b"\n" + err)
                    if failure:
                        return {"authenticated": False, **failure}
                    ok = self.proc.returncode == 0 and signed_in()
                    if ok:
                        (STATE / "paused").unlink(missing_ok=True)
                    return {"authenticated": ok}
                finally:
                    self.clear(ticket)
            raise ValueError()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.connection.settimeout(5)
            result = self.server.login.request(**json.loads(self.rfile.readline(8192)))
        except Exception:
            result = {"error": "authorization unavailable"}
        self.wfile.write(json.dumps(result).encode() + b"\n")


def serve():
    prepare()
    Path(SOCKET).unlink(missing_ok=True)
    with socketserver.UnixStreamServer(SOCKET, Handler) as server:
        server.login = Login()
        server.serve_forever()


def client(action, ticket=""):
    request = {"action": action, "ticket": ticket}
    if action == "submit":
        if not re.fullmatch("[0-9a-f]{32}", ticket):
            raise ValueError()
        request["code"] = sys.stdin.readline(4098).removesuffix("\n")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(55)
        sock.connect(SOCKET)
        sock.sendall(json.dumps(request).encode() + b"\n")
        result = json.loads(sock.makefile("rb").readline(16384))
    print(json.dumps(result))
    return int("error" in result)


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        serve()
    else:
        sys.exit(client(*sys.argv[1:]))
