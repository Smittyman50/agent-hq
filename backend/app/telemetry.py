"""OpenTelemetry for Arize Phoenix (directly or through an OpenTelemetry Collector).

Set OTEL_EXPORTER_OTLP_ENDPOINT (e.g. http://otel-collector:4318, OTLP over HTTP) and:

* Every agent run, model call and tool call becomes a span. The OpenInference span
  processor reshapes PydanticAI's spans into the conventions Phoenix renders natively
  (agent / LLM / tool spans with inputs, outputs and token counts).
* Each job runs inside a "job" span whose parent is the span that queued it. The W3C
  traceparent travels with the job through Valkey, so a conversation turn, its
  delegations on other machines and any background report all form one trace.
* Next actions (app/nextactions.py): each step of a planned request is a trace of its
  own ("next action ..."), like a goal turn, so it shows in Phoenix as soon as the step
  finishes instead of when the whole request does, which can be hours later. It links to
  the turn's trace and carries the same session.id, so the conversation's Phoenix session
  holds the turn and all its steps.
* A goal team member's task (an action the lead handed out, app/workitems.py), or any task
  delegated from a goal's conversation, is also a trace of its own, linked to the turn that
  handed it out, and every job of a goal carries agent_hq.goal_id. Inside the lead's trace
  it hid under a turn span that had ended minutes or hours before, so Phoenix's trace list
  showed nothing for the team member (seen 2026-12-03: Scarlett's 30 minutes on a goal).
* Every span inside a job carries session.id = the conversation ID (Phoenix groups
  them as a session) plus agent, job, kind, pool and worker attributes.
* Images (screenshots sent to vision models) are never put into spans.
* Secrets in span content (passwords, tokens, API keys in tool arguments, results and
  messages) are masked before export (app/redact.py; AHQ_TRACE_REDACT=0 turns it off).
  AHQ_TRACE_CONTENT=0 also leaves out prompts and replies.
* The MCP libraries (the MCP Python SDK and FastMCP) emit their own protocol spans for
  every tool listing and call ("MCP send tools/call ...", "server/discover", ...). They
  carry no OpenInference kind, so Phoenix shows them as "unknown", and they repeat what
  PydanticAI's execute_tool span already shows. They're left out unless AHQ_TRACE_MCP=1,
  which keeps them, labelled as tool or chain spans.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from contextvars import ContextVar
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.propagate import extract, inject

log = logging.getLogger("agent_hq.telemetry")
_enabled = False

TRACER = "agent_hq"

# Attributes stamped onto every span started while a job runs.
_job_attrs: ContextVar[dict[str, Any] | None] = ContextVar("ahq_job_attrs", default=None)


def current_job_attributes() -> dict[str, Any] | None:
    """The attributes of the job this code runs in (see job_span), or None outside one."""
    return _job_attrs.get()


def _job_attributes_processor():
    from opentelemetry.sdk.trace import SpanProcessor

    class JobAttributesProcessor(SpanProcessor):
        """Copies the current job's attributes onto every new span."""

        def on_start(self, span, parent_context=None) -> None:
            attrs = _job_attrs.get()
            if attrs:
                span.set_attributes(attrs)

    return JobAttributesProcessor()


# Instrumentation scopes of the MCP libraries' own protocol spans.
MCP_SCOPES = {"mcp-python-sdk", "fastmcp"}


def _scope(span) -> str:
    scope = getattr(span, "instrumentation_scope", None)
    return getattr(scope, "name", "") or ""


def _mcp_filter(inner, keep: bool):
    """Wraps the exporting processor: drops MCP protocol spans, or (keep) labels them."""
    from opentelemetry.sdk.trace import SpanProcessor

    class McpSpanFilter(SpanProcessor):
        def on_start(self, span, parent_context=None) -> None:
            if keep and _scope(span) in MCP_SCOPES:
                kind = "TOOL" if "tools/call" in (span.name or "") else "CHAIN"
                span.set_attribute("openinference.span.kind", kind)
            inner.on_start(span, parent_context)

        def on_end(self, span) -> None:
            if not keep and _scope(span) in MCP_SCOPES:
                return
            inner.on_end(span)

        def shutdown(self) -> None:
            inner.shutdown()

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return inner.force_flush(timeout_millis)

    return McpSpanFilter()


def _redact_attrs(attrs) -> dict[str, Any] | None:
    from . import redact

    if not attrs:
        return None
    out, changed = {}, False
    for k, v in attrs.items():
        if isinstance(v, str):
            nv = redact.json_text(v)
        elif isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
            nv = tuple(redact.json_text(x) for x in v)
        else:
            nv = v
        if redact.secret_key(k.rsplit(".", 1)[-1]) and isinstance(v, str) and v:
            nv = redact.MASK
        changed |= nv != v
        out[k] = nv
    return out if changed else None


def _redacting(inner):
    """Wraps the exporting processor: masks secrets in span and event attributes (tool
    arguments and results, messages) before a span leaves the process (audit B8; see
    app/redact.py). AHQ_TRACE_REDACT=0 turns it off."""
    from opentelemetry.sdk.trace import SpanProcessor

    class RedactingProcessor(SpanProcessor):
        def on_start(self, span, parent_context=None) -> None:
            inner.on_start(span, parent_context)

        def on_end(self, span) -> None:
            from . import redact

            if redact.enabled():
                try:
                    new = _redact_attrs(span.attributes)
                    if new is not None:
                        span._attributes = new
                    events = list(getattr(span, "_events", None) or ())
                    if events:
                        from opentelemetry.sdk.trace import Event

                        fixed = []
                        for e in events:
                            a = _redact_attrs(e.attributes)
                            fixed.append(Event(e.name, a, e.timestamp) if a is not None else e)
                        span._events = fixed
                except Exception as e:  # never lose a span over masking; drop its content instead
                    log.warning("could not mask a span (%s); sending it without attributes", e)
                    span._attributes = {}
            inner.on_end(span)

        def shutdown(self) -> None:
            inner.shutdown()

        def force_flush(self, timeout_millis: int = 30000) -> bool:
            return inner.force_flush(timeout_millis)

    return RedactingProcessor()


def setup_telemetry(service_suffix: str = "", *, exporter=None, force: bool = False) -> bool:
    """Configure tracing. `exporter` is for tests (e.g. an InMemorySpanExporter)."""
    global _enabled
    if _enabled and not force:
        return True
    if exporter is None and not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    from openinference.instrumentation.pydantic_ai import OpenInferenceSpanProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    from pydantic_ai import Agent
    from pydantic_ai.models.instrumented import InstrumentationSettings

    base = os.environ.get("OTEL_SERVICE_NAME", "agent-hq")
    service = f"{base}-{service_suffix}" if service_suffix else base
    attrs = {"service.name": service}
    # Phoenix files traces into the project named by this resource attribute ("default"
    # without it). The API and every worker share one project, whatever their service name.
    # OTEL_RESOURCE_ATTRIBUTES=openinference.project.name=... still wins if you set it.
    if "openinference.project.name" not in os.environ.get("OTEL_RESOURCE_ATTRIBUTES", ""):
        attrs["openinference.project.name"] = os.environ.get("PHOENIX_PROJECT_NAME") or base
    provider = TracerProvider(resource=Resource.create(attrs))
    # Order matters: stamp job attributes, reshape for Phoenix, then export.
    provider.add_span_processor(_job_attributes_processor())
    provider.add_span_processor(OpenInferenceSpanProcessor())
    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        export = BatchSpanProcessor(OTLPSpanExporter())
    else:
        export = SimpleSpanProcessor(exporter)
    keep_mcp = os.environ.get("AHQ_TRACE_MCP", "0") in ("1", "true", "yes")
    provider.add_span_processor(_mcp_filter(_redacting(export), keep_mcp))
    trace.set_tracer_provider(provider)
    include_content = os.environ.get("AHQ_TRACE_CONTENT", "1") not in ("0", "false", "no")
    Agent.instrument_all(InstrumentationSettings(
        tracer_provider=provider, include_binary_content=False, include_content=include_content))
    _enabled = True
    log.info("tracing enabled (%s)%s", service,
             f" -> {os.environ['OTEL_EXPORTER_OTLP_ENDPOINT']}" if exporter is None else "")
    return True


def current_traceparent() -> str | None:
    """W3C traceparent of the active span, to store on a job being queued."""
    carrier: dict[str, str] = {}
    inject(carrier)
    return carrier.get("traceparent")


@contextlib.contextmanager
def job_span(job, agent_name: str, worker: str):
    """Run a job inside a span continuing the trace that queued it."""
    attrs = {
        "session.id": job.origin_thread_id,
        "agent_hq.agent": agent_name,
        "agent_hq.agent_id": job.assignee_agent_id,
        "agent_hq.job_id": job.id,
        "agent_hq.job_kind": str(getattr(job.kind, "value", job.kind)),
        "agent_hq.pool": job.pool,
        "agent_hq.worker": worker,
        "agent_hq.attempt": job.attempts,
        "metadata": json.dumps({"agent": agent_name, "job_id": job.id, "pool": job.pool,
                                "worker": worker, "depth": job.depth}),
    }
    parent = extract({"traceparent": job.trace_parent}) if job.trace_parent else otel_context.Context()
    links: list[trace.Link] = []
    meta = job.meta or {}
    if meta.get("goal_id"):
        attrs["agent_hq.goal_id"] = meta["goal_id"]
        if meta.get("goal_action"):
            attrs["agent_hq.goal_action"] = meta["goal_action"]
    kind_value = str(getattr(job.kind, "value", job.kind))
    if meta.get("goal_action") or (meta.get("goal_id") and kind_value == "task"):
        queued_by = trace.get_current_span(parent).get_span_context()
        if queued_by.is_valid:
            links = [trace.Link(queued_by, {"agent_hq.link": "the lead's turn that handed out this action"})]
        parent = otel_context.Context()  # a trace of its own, listed as soon as it ends
    tracer = trace.get_tracer(TRACER)
    kind = attrs["agent_hq.job_kind"]
    token = _job_attrs.set(attrs)
    try:
        with tracer.start_as_current_span(
            f"{kind} {agent_name}", context=parent, kind=trace.SpanKind.CONSUMER, links=links,
            attributes={**attrs, "openinference.span.kind": "CHAIN" if kind == "turn" else "AGENT",
                        "input.value": job.task[:4000]},
        ) as span:
            yield span
    finally:
        _job_attrs.reset(token)


@contextlib.contextmanager
def step_span(plan: dict, step: dict, prompt: str):
    """One next action of a planned request (app/nextactions.py) as a trace of its own,
    linked to the job's span. Every span inside it carries the job's attributes, as a job
    span's do, plus the step's."""
    tracer = trace.get_tracer(TRACER)
    parent = trace.get_current_span().get_span_context()
    links = [trace.Link(parent, {"agent_hq.link": "the turn or task this step belongs to"})] \
        if parent.is_valid else []
    step_attrs = {"agent_hq.step": step["n"], "agent_hq.steps": len(plan["steps"]),
                  "agent_hq.step_title": step["title"][:200],
                  "agent_hq.step_restarts": int(step.get("restarts") or 0)}
    outer = _job_attrs.get() or {}
    token = _job_attrs.set({**outer, **step_attrs})
    try:
        with tracer.start_as_current_span(
            f"next action {step['n']}/{len(plan['steps'])} {plan['agent']}: {step['title'][:80]}",
            context=otel_context.Context(),  # a new trace: shows in Phoenix when this step ends
            kind=trace.SpanKind.INTERNAL, links=links,
            attributes={**outer, **step_attrs, "openinference.span.kind": "CHAIN",
                        "input.value": prompt[:4000]},
        ) as span:
            yield span
    finally:
        _job_attrs.reset(token)


def message_span(agent_name: str, text: str, step: int | None, waited_s: float,
                 interrupted: bool = False, now_waited_s: float | None = None) -> None:
    """A message you sent mid-request, as an event of its own in the turn's trace, at the
    moment the agent picked it up (app/steering.py). `waited_s` counts from when you sent it,
    `now_waited_s` from when you pressed Send now, which can be later."""
    where = f"before next action {step}" if step else "with the next model request"
    if interrupted:
        where = f"by interrupting next action {step}" if step else "by interrupting the run"
    attrs = {**(_job_attrs.get() or {}), "openinference.span.kind": "CHAIN",
             "input.value": text[:4000], "output.value": f"Picked up {where}",
             "agent_hq.message_waited_s": round(waited_s, 1), "agent_hq.interrupted": interrupted}
    if now_waited_s is not None:
        attrs["agent_hq.send_now_waited_s"] = round(now_waited_s, 1)
        attrs["output.value"] += (f", {now_waited_s:.1f}s after Send now was pressed "
                                  f"({waited_s:.1f}s after the message was sent)")
    if step:
        attrs["agent_hq.step"] = step
    with trace.get_tracer(TRACER).start_as_current_span(
            f"message from you picked up by {agent_name}", attributes=attrs) as span:
        span.set_status(trace.Status(trace.StatusCode.OK))


def finish_step_span(span, status: str, summary: str) -> None:
    """The step's result on its span: output, and an error status unless it finished."""
    if span is None or not span.is_recording():
        return
    span.set_attribute("agent_hq.step_status", status)
    span.set_attribute("output.value", f"[{status}] {summary}"[:4000])
    if status == "failed":
        span.set_status(trace.Status(trace.StatusCode.ERROR, summary[:200]))
    elif status == "done":
        span.set_status(trace.Status(trace.StatusCode.OK))


@contextlib.contextmanager
def launch_span(path: str):
    """The launch check of one file (app/deliveries.py), inside the tool call that sent it, so
    a trace shows that it ran and what it found. Pass the result to finish_launch_span."""
    with trace.get_tracer(TRACER).start_as_current_span(
            "launch check", attributes={**(_job_attrs.get() or {}), "openinference.span.kind": "CHAIN",
                                        "input.value": path}) as span:
        yield span


def finish_launch_span(span, launch: dict | None) -> None:
    status = (launch or {}).get("status") or "nothing to start"
    said = [f"{t['target']}: {t['status']}, {t['detail']}" + (f"\n{t['output']}" if t.get("output") else "")
            for t in (launch or {}).get("targets") or []] or [(launch or {}).get("detail") or ""]
    span.set_attribute("agent_hq.launch_status", status)
    span.set_attribute("output.value", f"[{status}] " + "\n".join(said)[:4000])
    if status == "failed":
        span.set_status(trace.Status(trace.StatusCode.ERROR, said[0][:200]))
    elif status not in ("unchecked", "still"):
        span.set_status(trace.Status(trace.StatusCode.OK))


@contextlib.contextmanager
def delivery_span(hook: str, ip: str):
    """A span for one webhook delivery. Jobs it queues continue this trace (they store the
    current traceparent), so Phoenix shows delivery -> turn -> delegations as one trace."""
    tracer = trace.get_tracer(TRACER)
    with tracer.start_as_current_span(
        f"webhook {hook}", kind=trace.SpanKind.SERVER,
        attributes={"openinference.span.kind": "CHAIN", "agent_hq.webhook": hook,
                    "agent_hq.webhook.ip": ip},
    ) as span:
        yield span


def set_output(span, value: Any) -> None:
    if span is not None and span.is_recording():
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        span.set_attribute("output.value", text[:4000])
