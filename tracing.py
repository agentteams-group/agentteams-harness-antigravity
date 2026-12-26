"""Expose ACP turns and tool boundaries without attributing hidden model calls."""
from contextlib import contextmanager
import os
import sys

telemetry = None


def configure():
    global telemetry
    if os.getenv("AGENTTEAMS_OTEL_ENABLED", "").lower() != "true":
        return
    sys.path.insert(0, "/opt/agentteams/scripts/lib/telemetry")
    import at_telemetry
    at_telemetry.configure()
    telemetry = at_telemetry


@contextmanager
def turn(session, adapter, prompt):
    if not telemetry:
        yield lambda *_: None
        return
    from at_runtime_adapters import bind
    fields = telemetry.turn_fields(session, metadata=adapter.metadata)
    fields["agentteams.role"] = adapter.env["AGENTTEAMS_AGENT_ROLE"]
    with bind(fields), telemetry.operation("worker.turn", attributes={
            **fields, "langfuse.observation.type": "agent", "agentteams.telemetry.adapter": "antigravity"}) as span:
        adapter.trace = fields, span
        telemetry.set_io(span, input=prompt)
        def finish(answer, usage):
            telemetry.set_io(span, output=answer)
            for key, label in (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens")):
                value = (usage or {}).get(key)
                if type(value) is int:
                    span.set_attribute("gen_ai.usage." + label, value)
        yield finish


@contextmanager
def tool(adapter, name, key, arguments):
    if not telemetry or not getattr(adapter, "trace", None):
        yield lambda *_: None
        return
    from at_runtime_adapters import bind
    from opentelemetry import trace
    fields, parent = adapter.trace
    with bind(fields), trace.use_span(parent), telemetry.operation("tool." + name, attributes={
            "gen_ai.tool.name": name, "gen_ai.tool.call.id": key, "langfuse.observation.type": "tool"}) as span:
        telemetry.set_io(span, input=arguments)
        def finish(result):
            telemetry.set_io(span, output=result.get("content"))
            if result.get("isError"):
                span.set_status(trace.StatusCode.ERROR)
        yield finish
