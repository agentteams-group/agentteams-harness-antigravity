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
    action = args.get("action", "")
    op, _, role = action.partition("_")
    if role not in ("manager", "worker"):
        raise ValueError()
    provider = "antigravity-" + role
    if op in ("create", "update"):
        cmd = [op, role, "--name", name]
        if op == "create":
            cmd.extend(["--runtime", "antigravity"])
        if op == "update" and not {"nativeModel", "nativeEffort"}.intersection(args):
            raise ValueError()
        for field, flag in (("nativeModel", "--native-model"), ("nativeEffort", "--native-effort")):
            if field in args:
                value = args[field]
                if not isinstance(value, str) or (value and not re.fullmatch("[a-z0-9][a-z0-9._-]{0,95}", value)):
                    raise ValueError()
                cmd.append(flag + "=" + value)
    elif op == "models":
        cmd = ["gateway", "native-models", provider, name]
    elif op == "authorize":
        cmd = ["gateway", "secure-input", provider, name, "--recipient", os.environ["AT_PRIVATE_RECIPIENT"]]
    else:
        raise ValueError()
    result = subprocess.run(["/usr/local/bin/agt", *cmd], capture_output=True, timeout=50, check=True)
    if op == "create":
        return "Member created. Request a private authorization card."
    if op == "update":
        return "Member preferences updated. Changes apply on the next turn after config sync."
    if op == "models":
        return json.dumps(json.loads(result.stdout))
    marker = result.stdout.decode().strip()
    if not re.fullmatch(r"\[secure_input:[0-9a-f]{32}\]", marker):
        raise ValueError()
    return marker


if os.getenv("AGENTTEAMS_AGENT_ROLE") == "manager" and os.getenv("AT_PRIVATE_RECIPIENT"):
    original_list, original_call = server.list_tools, server.call_tool

    def tools():
        return original_list() + [{
            "name": "antigravity_member",
            "description": "Create, configure or authorize Antigravity members. Leader uses worker. List models for a signed-in member. For authorization reply only with the returned card marker.",
            "inputSchema": {"type": "object", "required": ["action", "name"], "properties": {
                "action": {"enum": [op + "_" + role for op in ("create", "update", "models", "authorize") for role in ("worker", "manager")], "type": "string"},
                "name": {"type": "string"},
                "nativeModel": {"type": "string", "description": "Base model ID without thinking suffix. Omit to preserve, empty resets."},
                "nativeEffort": {"type": "string", "enum": ["", "low", "medium", "high", "xhigh"],
                                 "description": "Omit to preserve, empty resets to account default."}}}}]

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
        if name == "execute_command":
            return dict(isError=True, content=[dict(type="text", text="Project dispatch requires an approved turn")])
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


if __name__ == "__main__":
    raise SystemExit(main())
