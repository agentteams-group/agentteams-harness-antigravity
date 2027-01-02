"""An approved project command can use EnvProxy's TLS-only listener.

The project still has its own loopback-only network. A per-command Unix
socket carries TLS to one fixed destination. No caller-provided endpoint
is ever dialled here. The proxy validates the public upstream separately.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading

HANDLES = Path("/etc/agentteams-envproxy-handles.json")
CA = Path("/etc/agentteams-envproxy.pem")
ENDPOINT = "/run/agentteams/https.sock"
HELPER = "/run/agentteams/project_https.py"


def projected(*, inside=False):
    try:
        meta = HANDLES.lstat()
    except FileNotFoundError:
        return {}
    # The outer tool checks root ownership before mounting. Root appears
    # as the overflow UID in the project's unprivileged user namespace.
    if (not stat.S_ISREG(meta.st_mode) or (not inside and meta.st_uid) or meta.st_mode & 0o222
            or meta.st_size > 256 * 1024 or not CA.is_file()):
        raise ValueError("Invalid project HTTPS configuration")
    values = json.loads(HANDLES.read_bytes())
    if not isinstance(values, dict) or not values:
        raise ValueError("Missing project handles")
    for key, value in values.items():
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key) or not isinstance(value, str)
                or not (re.fullmatch("atp_[0-9a-f]{64}", value) or
                        (key.upper().endswith("_BASE_URL") and re.fullmatch(
                            r"https://atp-[0-9a-f]{32}(\.[A-Za-z0-9.-]+)?(/api)?(/v[0-9]+)?/?", value)))):
            raise ValueError("Invalid project handle")
    return values


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        source = self.request
        source.settimeout(15)
        try:
            if source.family == socket.AF_UNIX:
                target = socket.create_connection(("127.0.0.1", 18443), timeout=5)
            else:
                # CONNECT only establishes a TLS stream. SNI and Host are
                # matched by EnvProxy, which always connects on port 443.
                with source.makefile("rb", buffering=0) as reader:
                    head = reader.readline(1024)
                    if not re.fullmatch(rb"CONNECT [a-zA-Z0-9.-]+:443 HTTP/1\.[01]\r\n", head):
                        return
                    for _ in range(32):
                        if reader.readline(2048) == b"\r\n":
                            break
                    else:
                        return
                target = socket.socket(socket.AF_UNIX)
                target.settimeout(5)
                target.connect(ENDPOINT)
                source.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            with target:
                target.settimeout(15)
                while True:
                    ready, _, _ = select.select([source, target], [], [], 120)
                    if not ready:
                        return
                    for stream in ready:
                        data = stream.recv(65536)
                        if not data:
                            return
                        (target if stream is source else source).sendall(data)
        except OSError:
            return


def manifest(root):
    """Check the complete Skill, including scripts, against the turn snapshot."""
    if root.resolve() != root or not root.is_dir():
        raise ValueError("Invalid Skill cache")
    files = {}
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("Unsupported Skill file")
        with path.open("rb") as f:
            files[path.relative_to(root)] = hashlib.file_digest(f, "sha256").digest()
    return files


@contextmanager
def task_skills(cache, selected, tool_gid):
    """Only the trusted turn dispatcher can select the read-only Skill files."""
    values = projected()
    if not values:
        yield {}
        return
    with tempfile.TemporaryDirectory(prefix="at-project-skills-") as tmp:
        root = Path(tmp) / "assigned"
        root.mkdir()
        handles = Path(tmp) / "handles.json"
        handles.write_text(json.dumps(values))
        os.chown(handles, 0, tool_gid)
        handles.chmod(0o440)
        for name, expected in selected.items():
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
                raise ValueError("Invalid Skill name")
            source = cache / name
            if source.resolve() != source or source.is_symlink():
                raise ValueError("Invalid Skill cache")
            target = root / name
            shutil.copytree(source, target, symlinks=True)
            if manifest(target) != expected:
                raise ValueError("Skill changed during the turn")
            for path in (target, *target.rglob("*")):
                info = path.lstat()
                path.chmod(0o555 if path.is_dir() or info.st_mode & 0o111 else 0o444)
        root.chmod(0o555)
        os.chown(tmp, 0, tool_gid)
        os.chmod(tmp, 0o750)
        yield {"AGENTTEAMS_PROJECT_SKILLS": str(root), "AGENTTEAMS_PROJECT_HANDLES": str(handles)}


class LimitedThreads(socketserver.ThreadingMixIn):
    slots = threading.BoundedSemaphore(16)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class LocalProxy(LimitedThreads, socketserver.TCPServer):
    pass


class ToolRelay(LimitedThreads, socketserver.UnixStreamServer):
    pass


@contextmanager
def serving(server):
    with server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def project_channel():
    if not HANDLES.exists():
        yield [], []
        return
    handles = os.environ["AGENTTEAMS_PROJECT_HANDLES"]
    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / "https.sock")
        with serving(ToolRelay(path, Relay)):
            mounts = []
            for source, dest in ((path, ENDPOINT), (__file__, HELPER), (CA, CA), (handles, HANDLES)):
                mounts.extend(["--ro-bind", str(source), str(dest)])
            yield mounts, ["/usr/local/bin/python3", "-IBS", HELPER]


def command():
    env = dict(os.environ)
    env.update(projected(inside=True))
    for key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS"):
        env[key] = str(CA)
    server = LocalProxy(("127.0.0.1", 0), Relay)
    with serving(server):
        env["https_proxy"] = env["HTTPS_PROXY"] = "http://127.0.0.1:" + str(server.server_address[1])
        env["NODE_USE_ENV_PROXY"] = "1"
        return subprocess.run(sys.argv[1:], env=env).returncode


if __name__ == "__main__":
    sys.exit(command())
