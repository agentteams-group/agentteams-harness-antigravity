"""Run the role-filtered TeamHarness MCP server outside the login identity."""
import os
import re
import subprocess
import sys

if os.getuid() != 10302:
    raise SystemExit("unexpected tool identity")
sys.path[:0] = ["/opt/agentteams/scripts/lib", "/opt/agentteams/plugins/teamharness"]
from mcp import server

def manage(args):
    name = args.get("name", "")
    if not re.fullmatch("[a-z][a-z0-9-]{0,62}", name):
        raise ValueError()
    if args.get("action") == "create_worker":
        cmd = ["create", "worker", "--runtime", "antigravity", "--name", name]
    elif args.get("action") in ("authorize_worker", "authorize_manager"):
        provider = "antigravity-" + args["action"].split("_")[1]
        cmd = ["gateway", "secure-input", provider, name, "--recipient", os.environ["AT_PRIVATE_RECIPIENT"]]
    else:
        raise ValueError()
    result = subprocess.run(["/usr/local/bin/agt", *cmd], capture_output=True, timeout=30, check=True)
    if cmd[0] == "create":
        return "Worker created. Request a private authorization card."
    marker = result.stdout.decode().strip()
    if not re.fullmatch(r"\[secure_input:[0-9a-f]{32}\]", marker):
        raise ValueError()
    return marker


if os.getenv("AGENTTEAMS_AGENT_ROLE") == "manager" and os.getenv("AT_PRIVATE_RECIPIENT"):
    original_list, original_call = server.list_tools, server.call_tool

    def tools():
        return original_list() + [{
            "name": "antigravity_member",
            "description": "Create a requested worker or request sign-in. Reply only with the returned card marker.",
            "inputSchema": {"type": "object", "required": ["action", "name"], "properties": {
                "action": {"enum": ["create_worker", "authorize_worker", "authorize_manager"], "type": "string"},
                "name": {"type": "string"}}}}]

    def call(name, arguments=None, **kwargs):
        if name != "antigravity_member":
            return original_call(name, arguments, **kwargs)
        try:
            return {"content": [{"type": "text", "text": manage(arguments or {})}]}
        except Exception:
            return {"isError": True, "content": [{"type": "text", "text": "Member action failed"}]}

    server.list_tools, server.call_tool = tools, call

raise SystemExit(server.main())
