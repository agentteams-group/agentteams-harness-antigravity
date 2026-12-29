"""One unmodified agy process per turn. Project text and bounded tool progress into chat."""
import contextlib
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time

import account
import tracing


class TransportClosed(RuntimeError):
    """The native process lost its stream before returning a result."""


class PromptTimeout(TimeoutError):
    pass


class LoginRequired(Exception):
    pass


class QuotaExhausted(Exception):
    pass


@contextlib.contextmanager
def isolated_tools(env, workspace, adapter=None):
    # The CLI only gets the path to a one-turn Unix socket. Tool processes
    # cannot traverse this directory and never inherit the CLI's HOME.
    with tempfile.TemporaryDirectory(dir="/run") as directory, socket.socket(socket.AF_UNIX) as server:
        path = directory + "/mcp"
        server.bind(path)
        os.chown(path, account.LOGIN_UID, account.LOGIN_UID)
        os.chown(directory, 0, account.LOGIN_UID)
        os.chmod(directory, 0o710)
        server.listen(1)
        server.settimeout(0.25)
        done = threading.Event()

        def accept():
            while not done.is_set():
                try:
                    peer, _ = server.accept()
                except TimeoutError:
                    continue
                with peer:
                    with subprocess.Popen(
                        ["/usr/bin/setpriv", "--no-new-privs", "/opt/venv/bin/python", "-I",
                         "/opt/at/tools.py"], cwd=workspace, env=env, start_new_session=True,
                        user=account.TOOL_UID, group=account.TOOL_UID, extra_groups=[],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    ) as proc:
                        from turn import serve_tools
                        def close(proc=proc, peer=peer):
                            while proc.poll() is None and not done.wait(.1):
                                pass
                            if proc.poll() is None:
                                with contextlib.suppress(OSError):
                                    peer.shutdown(socket.SHUT_RDWR)
                                with contextlib.suppress(ProcessLookupError):
                                    os.killpg(proc.pid, signal.SIGKILL)
                        threading.Thread(target=close, daemon=True).start()
                        try:
                            serve_tools(peer, proc, adapter, done)
                        except (OSError, ValueError):
                            pass
                        finally:
                            if proc.poll() is None:
                                proc.kill()

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        try:
            yield {"name": "team", "command": "/opt/venv/bin/python",
                   "args": ["-I", "/opt/at/relay.py", path], "env": []}
        finally:
            done.set()
            thread.join(2)


class Session:
    def __init__(self, proc, cancelled, approval, adapter=None):
        self.adapter = adapter
        self.proc = proc
        self.cancelled = cancelled
        self.approval = approval
        self.events = queue.Queue(maxsize=256)
        self.seq = 0
        self.children = {}
        self.answer = []
        self.rejected = False
        self.session = None
        threading.Thread(target=self.read, daemon=True).start()

    def subagent_update(self, update):
        """Observe ACP dispatch only. A successful launch is not child completion."""
        key, status = update.get("toolCallId"), update.get("status")
        if not isinstance(key, str) or not key or len(key) > 256 or status not in (
                "pending", "in_progress", "completed", "failed"):
            return
        if update["sessionUpdate"] == "tool_call":
            args = update.get("rawInput") or update.get("args")
            if (key in self.children or update.get("name") != "invoke_subagent"
                    or not isinstance(args, dict)):
                return
            # Prompts and raw provider output can contain private model context.
            details = {k: args[k] for k in ("Role", "TypeName") if isinstance(args.get(k), str)}
            self.children[key] = (details, int(time.time() * 1000))
        elif update.get("name", "invoke_subagent") != "invoke_subagent":
            return
        if not self.children.get(key):
            return
        details, started = self.children[key]
        terminal = status in ("completed", "failed")
        if terminal:
            self.children[key] = None
        self.adapter.controls.progress("invoke_subagent", "agy-child-" + key, details, started,
                                       result={"dispatch": status} if terminal else None,
                                       failed=status == "failed")

    def read(self):
        try:
            for line in self.proc.stdout:
                packet = json.loads(line)
                if not isinstance(packet, dict):
                    break
                self.events.put(packet)
        except (UnicodeError, ValueError):
            # Report a closed stream without logging any raw provider input.
            pass
        finally:
            self.events.put(None)

    def send(self, **data):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **data}) + "\n").encode())
        self.proc.stdin.flush()

    def rpc(self, method, **params):
        self.seq += 1
        self.send(id=self.seq, method=method, params=params)
        # A healthy agent can work longer than any individual provider request.
        # Only an explicit operator limit bounds the full prompt.
        limit = int(os.environ.get("AGENTTEAMS_AGY_PROMPT_TIMEOUT_SECONDS", "0")) if method == "session/prompt" else 60
        deadline = time.monotonic() + limit if limit > 0 else float("inf")
        while time.monotonic() < deadline:
            if self.cancelled():
                if self.session:
                    self.send(method="session/cancel", params={"sessionId": self.session})
                raise InterruptedError()
            try:
                msg = self.events.get(timeout=.5)
            except queue.Empty:
                continue
            if msg is None:
                raise TransportClosed("ACP disconnected")
            data = msg.get("params", {})
            if "method" in msg:
                if "id" in msg:
                    if msg["method"] == "session/request_permission":
                        choice = {"outcome": "cancelled"}
                        if self.session and data.get("sessionId") == self.session:
                            before = time.monotonic()
                            option = self.approval(data)
                            deadline += time.monotonic() - before
                            self.rejected = bool(option) and any(
                                item.get("kind") == "reject_once" and item.get("optionId") == option
                                for item in data.get("options", []))
                            if option:
                                choice = {"outcome": "selected", "optionId": option}
                        self.send(id=msg["id"], result={"outcome": choice})
                    else:
                        self.send(id=msg["id"], error={"code": -32601, "message": "unsupported"})
                elif (msg["method"] == "session/update" and data.get("sessionId")
                      and data["sessionId"] == (params.get("sessionId") if method == "session/load" else self.session)):
                    update = data.get("update", {})
                    if update.get("sessionUpdate") == "usage_update" and self.adapter:
                        used, size = update.get("used"), update.get("size")
                        if type(used) is int and type(size) is int and 0 <= used <= size < 2**63 and size > 0:
                            self.adapter.context_usage = dict(used_tokens=used, window_tokens=size)
                    if method != "session/prompt":
                        continue
                    if (update.get("sessionUpdate") in ("tool_call", "tool_call_update")
                            and self.adapter and not self.adapter.terminal and not self.adapter.refresh):
                        self.subagent_update(update)
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        delta = update.get("content", {}).get("text")
                        if isinstance(delta, str) and delta:
                            self.answer.append(delta)
                            if self.adapter and not self.adapter.terminal and not self.adapter.refresh:
                                self.adapter.controls.stream(self.answer)
                continue
            if type(msg.get("id")) is not int or msg["id"] != self.seq:
                continue
            if "error" in msg:
                error = msg["error"]
                if not isinstance(error, dict):
                    raise RuntimeError("invalid ACP error")
                if error.get("code") == -32000:
                    raise LoginRequired()
                if (error.get("code") == 429 or
                        re.search(r"\b(quota|resource_exhausted|429)\b", str(error.get("message", "")), re.I)):
                    raise QuotaExhausted()
                raise RuntimeError("ACP request failed")
            if not isinstance(msg.get("result"), dict):
                raise RuntimeError("invalid ACP result")
            return msg["result"]
        raise PromptTimeout("ACP timeout")


class SelectionUnavailable(RuntimeError):
    """A requested account choice must never silently fall back."""


def model_catalog(result):
    """Expose only model identifiers, public labels and supported effort levels."""
    options = next((opt for opt in result.get("configOptions", []) if opt.get("id") == "model"), {})
    variants = {entry.get("modelId") for entry in result.get("models", {}).get("availableModels", [])}
    models = []
    for item in options.get("options", []):
        name, key = item.get("name"), item.get("value")
        if not isinstance(key, str) or not re.fullmatch("[a-z0-9][a-z0-9._-]{0,95}", key):
            continue
        levels = [level for level in ("low", "medium", "high", "xhigh") if key + "-" + level in variants]
        if key in variants or levels:
            label = name if isinstance(name, str) and name.isprintable() and len(name) <= 96 else key
            models.append({"id": key, "name": label, "efforts": levels})
    return models


def available_models():
    # Never query a real conversation, attach member tools, or send a prompt.
    with account.launch("acp", "--agent", "agentteams", "--disable-telemetry", "--log-file", "/dev/null") as proc:
        try:
            rpc = Session(proc, lambda: False, lambda _: None)
            rpc.rpc("initialize", protocolVersion=1, clientCapabilities={})
            return model_catalog(rpc.rpc("session/new", cwd="/opt/at/empty", mcpServers=[]))
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)


def apply_selection(rpc, result, model, effort):
    if not model and not effort:
        return
    # ACP recalculates the thinking menu when the model changes. Use the
    # returned menu, never concatenate an assumed model and level.
    def menu(response):
        return {item["id"]: item for item in response.get("configOptions", [])}

    options = menu(result)
    expected = model or options.get("model", {}).get("currentValue")
    for key, value in (("model", model), ("thought_level", effort)):
        if not value:
            continue
        choices = options.get(key, {}).get("options", [])
        if not any(item.get("value") == value for item in choices):
            raise SelectionUnavailable()
        try:
            changed = rpc.rpc("session/set_config_option", sessionId=rpc.session, configId=key, value=value)
        except (LoginRequired, QuotaExhausted, TransportClosed, PromptTimeout):
            raise
        except RuntimeError as error:
            raise SelectionUnavailable() from error
        options = menu(changed)
        if (options.get(key, {}).get("currentValue") != value or not expected
                or options.get("model", {}).get("currentValue") != expected):
            raise SelectionUnavailable()


def turn(prompt, workspace, env, session=None, cancelled=lambda: False, approval=lambda _: None, adapter=None):
    with isolated_tools(env, workspace, adapter) as mcp, account.launch(
        "acp", "--agent", "agentteams", "--disable-telemetry", "--log-file", "/dev/null"
    ) as proc:
        try:
            rpc = Session(proc, cancelled, approval, adapter)
            init = rpc.rpc("initialize", protocolVersion=1, clientCapabilities={})
            if init["protocolVersion"] != 1:
                raise RuntimeError("unsupported ACP version")
            config = dict(cwd="/opt/at/empty", mcpServers=[mcp])
            if adapter:
                adapter.context_usage = None
            if session:
                setup = rpc.rpc("session/load", sessionId=session, **config)
            else:
                setup = rpc.rpc("session/new", **config)
                session = setup["sessionId"]
            rpc.session = session
            apply_selection(rpc, setup, getattr(adapter, "native_model", ""), getattr(adapter, "native_effort", ""))
            if adapter:
                adapter.session = session
                from journal import transcript
                transcript(session)
                adapter.marker = Path("/run/at-terminal") / session
                adapter.marker.unlink(missing_ok=True)
            # Prefix all input, including slash commands, with a trusted role.
            text = "AgentTeams role: " + env["AGENTTEAMS_AGENT_ROLE"] + "\n" + prompt
            parts = [{"type": "text", "text": text}]
            if adapter and adapter.media:
                if init.get("agentCapabilities", {}).get("promptCapabilities", {}).get("image"):
                    parts.append(adapter.media)
                else:
                    parts[0]["text"] += "\nImage input unavailable in this session."
                adapter.media = None
            with tracing.turn(session, adapter, text) as finish:
                result = rpc.rpc("session/prompt", sessionId=session, prompt=parts)
                finish("".join(rpc.answer), result.get("usage"))
            if adapter and (adapter.terminal or adapter.refresh or adapter.redirect):
                return session, "", result.get("usage")
            # agy may finish silently after a human rejection. Acknowledge the
            # existing decision card instead of replaying the original input.
            if (rpc.rejected and not "".join(rpc.answer).strip() and not cancelled()
                    and result.get("stopReason") in {"end_turn", "cancelled"}):
                return session, "NO_REPLY", result.get("usage")
            if result.get("stopReason") != "end_turn" or not rpc.answer:
                raise RuntimeError("incomplete ACP turn")
            if adapter:
                adapter.controls.stream(rpc.answer, final=True)
            return session, "".join(rpc.answer), result.get("usage")
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            if getattr(adapter, "marker", None):
                adapter.marker.unlink(missing_ok=True)
