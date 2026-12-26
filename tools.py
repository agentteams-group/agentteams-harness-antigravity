"""Run the role-filtered TeamHarness MCP server outside the login identity."""
import json
import os
import re
import subprocess
import sys

if os.getuid() != 10302:
    raise SystemExit("unexpected tool identity")
sys.path[:0] = ["/opt/at", "/opt/agentteams/scripts/lib", "/opt/agentteams/plugins/teamharness"]
import workspace
import remote
from mcp import server
from mcp.common import task_native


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

def main():
    initial = json.loads(sys.stdin.readline())
    remotes = remote.assigned(initial.pop("bindings", {}))
    if sys.argv[1:] == ["--prepare"]:
        if initial.get("operation") == "output_index":
            print(json.dumps(workspace.output_index(initial["context"])))
        elif initial.get("operation") == "catalog":
            context = initial["context"]
            print(json.dumps(catalog(server.list_tools, context, remotes)))
        else:
            print(json.dumps(task_native.invoke(initial)))
        return 0
    if initial.get("method") != "native/context":
        raise ValueError("missing native context")
    context = initial["params"]
    base_tools, base_call = server.list_tools, server.call_tool

    def schemas():
        return catalog(base_tools, context, remotes)

    names = {tool["name"] for tool in schemas()}
    def invoke(name, arguments=None, **kwargs):
        if name == "_native_remote_policy" and arguments["binding"] in names:
            binding = remotes[arguments["binding"]]
            policy = dict(read_only=binding.read_only(arguments["args"]))
            return dict(content=[dict(type="text", text=json.dumps(policy))])
        if name not in names:
            raise ValueError("tool outside this phase")
        if name in remotes:
            return remotes[name].call(arguments or {}, context.get("context", {}).get("scratchDirectory"))
        if name in {"write_text", "read_text", "run_python"}:
            try:
                text = workspace.invoke(context, name, arguments)
                return dict(content=[dict(type="text", text=text)])
            except (ValueError, KeyError, TypeError, OSError) as exc:
                return dict(isError=True, content=[dict(type="text", text=str(exc) if type(exc) is ValueError and (name == "run_python" or str(exc).startswith("Inspect the recovered output")) else "Check task path and size.")],
                            _meta=dict(confirmed=True))
        if name != "task":
            return base_call(name, arguments, **kwargs)
        if arguments.get("action") == "plan" and context.get("planning") and not str(arguments.get("overview") or "").strip():
            return dict(isError=True, content=[dict(type="text", text="Provide a planning overview.")],
                        _meta=dict(confirmed=True))
        try:
            outcome = task_native.invoke(dict(operation="task", arguments=arguments, context=context))
        except task_native.NativeTaskValidationError:
            return dict(isError=True, content=[dict(type="text", text="Invalid Task arguments or binding.")],
                        _meta=dict(confirmed=True))
        context.update(outcome.get("contextUpdate") or {})
        visible = task_native.model_result(outcome)
        result = outcome.get("result", {})
        return dict(content=[dict(type="text", text=json.dumps(visible, ensure_ascii=False))],
                    isError=result.get("ok") is False,
                    _meta=dict(phaseComplete=outcome.get("phaseComplete"), receiptId=outcome.get("receiptId"),
                               refreshed=outcome.get("refreshedInputs"), update=outcome.get("contextUpdate"),
                               display=outcome.get("displayText"), confirmed=(outcome.get("effect") or result.get("effect")) == "none" or bool(outcome.get("refreshedInputs"))))

    server.list_tools, server.call_tool = schemas, invoke
    return server.main()


def catalog(base_tools, context, remotes):
    tools = list(base_tools())
    if any(context.get(key) for key in ("planning", "review", "completion", "leaderCheck")):
        return [tool for tool in tools if tool["name"] == "task"]
    tools.extend(workspace.schemas(context))
    for name in remotes:
        tools.append(dict(name=name, description="Use {} to list assigned tools, then supply tool and arguments.",
                          inputSchema=dict(type="object", additionalProperties=False,
                                           properties=dict(tool=dict(type="string"), arguments=dict(type="object")))))
    fields = {"question": {"type": "string"}, "multi_select": {"type": "boolean"},
              "options": {"type": "array", "items": {"type": "string"}}}
    item = dict(type="object", required=["question"], additionalProperties=False, properties=fields)
    tools.append(dict(name="ask_human", description=(
        "Ask one question with question, options and multi_select, or use questions for up to eight "
        "questions in one card. Omit options for free text. Never request credentials."),
        inputSchema=dict(type="object", additionalProperties=False,
                         properties={**fields, "questions": dict(type="array", items=item)})))
    return tools


raise SystemExit(main())
