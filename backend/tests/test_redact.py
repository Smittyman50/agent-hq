"""Secrets are masked before tool calls are stored or exported (audit B8): saved traces,
approval requests, the sentry's tool call log, and Phoenix spans."""

from __future__ import annotations

import json

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlmodel import select

from app import db, redact, runtime, telemetry
from app.models import Job, JobTrace


def test_values_under_secret_keys_and_token_shapes_are_masked():
    got = redact.value({"host": "pve1", "password": "hunter2", "apiKey": "abc123",
                        "nested": [{"client_secret": "s3cr3t", "max_tokens": 400}],
                        "cmd": 'curl -H "Authorization: Bearer abcdefghij0123" https://x',
                        "note": "key sk-proj-abcdefghijklmnopqrstuvwx and ghp_abcdefghijklmnopqrstuvwxyz0123"})
    assert got["host"] == "pve1" and got["password"] == redact.MASK and got["apiKey"] == redact.MASK
    assert got["nested"][0] == {"client_secret": redact.MASK, "max_tokens": 400}
    assert "abcdefghij0123" not in got["cmd"] and "sk-proj" not in got["note"] and "ghp_" not in got["note"]
    text = redact.text('{"user": "admin", "password": "hunter2"} then \\"token\\": \\"xyz12345\\" and PASSWORD=foo123')
    assert "hunter2" not in text and "xyz12345" not in text and "foo123" not in text and "admin" in text
    # Ordinary words that look a bit like secret keys stay.
    assert redact.value({"author": "Mike", "shipping": "ground", "input_tokens": 12}) == \
        {"author": "Mike", "shipping": "ground", "input_tokens": 12}


def test_it_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("AHQ_TRACE_REDACT", "0")
    assert redact.value({"password": "x"}) == {"password": "x"}


async def test_saved_traces_are_masked(hq):
    a = await hq.agent(name="Ops")
    t = await hq.thread(a["id"])
    with db.session() as s:
        job = Job(origin_thread_id=t["id"], assignee_agent_id=a["id"], task="x")
        s.add(job)
        s.commit()
        job_id = job.id
    runtime.save_trace(job_id, [{"tool": "login", "args": "…", "args_full": {"user": "mike", "password": "hunter2"},
                                 "result": "ok", "result_full": "token=abcd1234efgh"}])
    with db.session() as s:
        full = s.get(JobTrace, job_id).steps
        brief = s.get(Job, job_id).meta["trace"]
    assert full[0]["args"] == {"user": "mike", "password": redact.MASK}
    assert "abcd1234efgh" not in json.dumps(full) and "hunter2" not in json.dumps(brief)


def test_spans_are_masked_before_export():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(telemetry._redacting(SimpleSpanProcessor(exporter)))
    tracer = provider.get_tracer("t")
    with tracer.start_as_current_span("execute_tool login", attributes={
            "tool_arguments": json.dumps({"username": "mike", "password": "hunter2"}),
            "input.value": "curl -H 'Authorization: Bearer abcdefghijklmnop'",
            "gen_ai.usage.input_tokens": 12}) as span:
        span.add_event("gen_ai.tool.message", {"content": '{"api_key": "k-123456789"}'})
    [s] = exporter.get_finished_spans()
    assert json.loads(s.attributes["tool_arguments"]) == {"username": "mike", "password": redact.MASK}
    assert "abcdefghijklmnop" not in s.attributes["input.value"]
    assert s.attributes["gen_ai.usage.input_tokens"] == 12
    assert "k-123456789" not in s.events[0].attributes["content"]
