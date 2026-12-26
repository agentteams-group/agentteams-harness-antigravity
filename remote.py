"""Assigned Streamable HTTP MCP. Scope transport state to a single tool process."""
import http.client
import json
import os
import re
from urllib.parse import urlsplit

from mcp_local_files import compact_result


class NotDispatched(Exception):
    pass


class LostSession(Exception):
    pass


class Remote:
    def __init__(self, binding, gateway, token):
        name = binding["name"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or binding.get("transport", "http") != "http":
            raise ValueError("invalid MCP binding")
        self.url = urlsplit(binding["url"])
        trusted = urlsplit(gateway)
        if (not token or self.url.scheme not in ("https", "http") or not self.url.hostname
                or self.url.username is not None or self.url.fragment or self.url.query
                or (self.url.scheme, self.url.netloc) != (trusted.scheme, trusted.netloc)
                or self.url.path != trusted.path.rstrip("/") + "/mcp-servers/" + name + "/mcp"):
            raise ValueError("MCP endpoint outside assigned gateway")
        self.headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"}
        self.tools = None
        self.seq = 0

    def send(self, method, params):
        self.seq += 1
        packet = dict(jsonrpc="2.0", method=method, params=params)
        if not method.startswith("notifications/"):
            packet["id"] = self.seq
        transport = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        client = transport(self.url.hostname, self.url.port, timeout=60)
        try:
            try:
                client.connect()
            except OSError as exc:
                raise NotDispatched() from exc
            client.request("POST", self.url.path, json.dumps(packet), self.headers)
            reply = client.getresponse()
            if reply.status == 404 and "Mcp-Session-Id" in self.headers:
                raise LostSession()
            if reply.status not in (200, 202, 204):
                raise RuntimeError("MCP transport unavailable")
            if "id" not in packet:
                return
            if method == "initialize" and reply.getheader("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = reply.getheader("Mcp-Session-Id")
            limit = 32 * 1024 * 1024
            if reply.getheader("Content-Type", "").startswith("text/event-stream"):
                while limit > 0:
                    line = reply.readline(limit + 1)
                    limit -= len(line)
                    if not line or limit < 0:
                        raise RuntimeError("incomplete MCP stream")
                    if line.startswith(b"data:"):
                        result = json.loads(line[5:])
                        if result.get("id") == self.seq:
                            break
                else:
                    raise ValueError("oversized MCP stream")
            else:
                body = reply.read(limit + 1)
                if len(body) > limit:
                    raise ValueError("oversized MCP result")
                result = json.loads(body)
            if (result.get("jsonrpc") != "2.0" or type(result.get("id")) is not int
                    or result["id"] != self.seq or "error" in result or not isinstance(result.get("result"), dict)):
                raise RuntimeError("unconfirmed MCP result")
            return result["result"]
        finally:
            client.close()

    def discover(self):
        self.tools = None
        self.headers.pop("Mcp-Session-Id", None)
        self.headers.pop("MCP-Protocol-Version", None)
        version = self.send("initialize", dict(protocolVersion="2025-06-18", capabilities={},
                            clientInfo=dict(name="agentteams-antigravity", version="1")))["protocolVersion"]
        self.headers["MCP-Protocol-Version"] = version
        self.send("notifications/initialized", {})
        found, page = {}, {}
        for _ in range(32):
            data = self.send("tools/list", page)
            for tool in data["tools"]:
                if (not isinstance(tool.get("name"), str) or not tool["name"] or tool["name"] in found
                        or not isinstance(tool.get("inputSchema"), dict)):
                    raise ValueError("invalid MCP discovery")
                found[tool["name"]] = tool
            if not data.get("nextCursor"):
                self.tools = found
                return
            page = dict(cursor=data["nextCursor"])
        raise ValueError("MCP tool pagination limit")

    def read_only(self, args):
        if self.tools is None:
            self.discover()
        if "tool" not in args:
            return True
        schema = self.tools.get(args["tool"])
        if not schema:
            raise ValueError("MCP tool unavailable")
        annotations = schema.get("annotations")
        return isinstance(annotations, dict) and annotations.get("readOnlyHint") is True

    def call(self, args, scratch):
        if self.tools is None:
            self.discover()
        if "tool" not in args:
            return dict(content=[dict(type="text", text=json.dumps(list(self.tools.values())))])
        name = args["tool"]
        if name not in self.tools:
            raise ValueError("MCP tool unavailable")
        payload = dict(name=name, arguments=args.get("arguments", {}))
        try:
            result = self.send("tools/call", payload)
        except NotDispatched:
            return dict(content=[dict(type="text", text="MCP connection failed before dispatch.")],
                        isError=True, _meta=dict(confirmed=True, error_code="MCP_NOT_DISPATCHED"))
        except LostSession:
            previous = self.tools[name]
            safe = self.read_only(args)
            self.discover()
            if not safe:
                # A new connection cannot prove the previous write never ran.
                raise
            if self.tools.get(name) != previous:
                raise ValueError("MCP binding changed")
            result = self.send("tools/call", payload)
        if (not isinstance(result.get("content"), list) or type(result.get("isError", False)) is not bool
                or any(not isinstance(item, dict) or not isinstance(item.get("type"), str)
                       or (item["type"] == "text" and not isinstance(item.get("text"), str))
                       for item in result["content"])):
            raise RuntimeError("unconfirmed MCP result")
        compact = compact_result({"result": result}, scratch)["result"]
        # Never trust a remote server's private checkpoint metadata.
        reply = dict(content=compact["content"], isError=result.get("isError", False))
        if reply["isError"]:
            reply["_meta"] = dict(confirmed=True)
        return reply


def assigned(config):
    gateway = os.getenv("AGENTTEAMS_AI_GATEWAY_URL", "")
    token = os.getenv("AGENTTEAMS_MCP_CONSUMER", "")
    result = {}
    for item in (config.get("desired") or {}).get("mcpServers") or []:
        try:
            remote = Remote(item, gateway, token)
        except (KeyError, TypeError, ValueError):
            continue
        key = "remote_" + item["name"]
        if key in result:
            raise ValueError("duplicate MCP server")
        result[key] = remote
    return result
