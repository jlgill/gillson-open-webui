"""
title: Lens workspace agent tracing
description: Agent and tool spans for Lens using Open WebUI's OpenTelemetry provider. Content capture is opt-in.
version: 0.2.2
"""

import json
import logging
import os
import time
from dataclasses import dataclass, field

from opentelemetry import context, trace
from opentelemetry.trace import Link, Span, StatusCode
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)


@dataclass
class Step:
    span: Span
    start: int
    first: int = 0
    last: int = 0
    end: int = 0
    calls: set[str] = field(default_factory=set)


@dataclass
class Turn:
    root: Span
    start: int
    steps: list[Step] = field(default_factory=list)
    resumes: int = 0
    resuming: bool = False


def turn_key(metadata, body):
    chat = metadata.get("chat_id") or body.get("chat_id")
    if not chat or chat == "local":
        chat = metadata.get("session_id") or body.get("session_id")
    message = (
        metadata.get("message_id") or metadata.get("assistant_message_id") or body.get("message_id") or body.get("id")
    )
    return (chat, message) if isinstance(chat, str) and isinstance(message, str) and chat and message else None


def saved_chat(chat):
    return (
        isinstance(chat, str)
        and chat not in ("", "local")
        and not chat.startswith(("temporary:", "local:", "channel:", "folder:"))
    )


def text_of(content):
    """Text parts only, so images and files are never exported."""
    if isinstance(content, list):
        return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return content


def epoch(value):
    if type(value) not in (float, int) or not 0 < value < 1e14:
        return None
    return round(value * (1e6 if value > 1e11 else 1e9))


def timing(call, result, step):
    for item in (call, result):
        start = epoch(item.get("started_at"))
        end = epoch(item.get("ended_at"))
        duration = item.get("duration")
        if start and end and end >= start:
            return start, end, "exact"
        if type(duration) in (float, int) and 0 <= duration < 86400 and (start or end):
            ns = round(duration * 1e9)
            if start:
                return start, start + ns, "duration"
            if end >= ns:
                return end - ns, end, "duration"
    start = epoch(call.get("started_at")) or epoch(result.get("started_at"))
    if start:
        return start, max(start, step.end), "start-exact"
    return step.last or step.start, step.end, "window-approximate"


def failed(call, result):
    if any(item.get("status") in ("failed", "error", "incomplete", "cancelled") for item in (call, result)):
        return True
    output = text_of(result.get("output"))
    if isinstance(output, str):
        output = output.strip()
        if output.lower().startswith(("error:", "exception:")):
            return True
        if output.startswith("{"):
            try:
                output = json.loads(output)
            except json.JSONDecodeError:
                return False
    return isinstance(output, dict) and bool(output.get("error"))


class Filter:
    class Valves(BaseModel):
        enabled: bool = False
        turn_ttl_seconds: int = Field(default=3600, ge=60)
        capture_content: bool = Field(
            default=False, description="Send prompts, responses, tool arguments and tool results to Lens."
        )
        max_content_chars: int = Field(default=32000, ge=1000, description="Truncation limit per captured value.")
        webui_url: str = Field(
            default="", description="Public https address of Open WebUI, to link each trace to its chat."
        )
        agent_version: str = Field(
            default="",
            description="Build SHA stamped as agent.version on the root span; defaults to WEBUI_BUILD_HASH when empty or dev-build.",
        )
        deployment_environment: str = Field(
            default="lens-eval",
            description="Stamped as deployment.environment on the root span; set to 'lens-eval' for eval runs (falls back to DEPLOYMENT_ENVIRONMENT when empty).",
        )

    def __init__(self):
        self.valves = self.Valves()
        self.tracer = trace.get_tracer("open_webui.lens")
        self.turns: dict[tuple[str, str], Turn] = {}
        self.active = context.create_key("lens_step")

    def _capture(self, span, key, value):
        if not self.valves.capture_content or value in (None, ""):
            return
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=str)
        excess = len(value) - self.valves.max_content_chars
        if excess > 0:
            value = f"{value[: self.valves.max_content_chars]}\n[truncated {excess} characters]"
        span.set_attribute(key, value)

    def _restore(self, turn):
        # A streaming task can inherit the request context, but not reset its token.
        binding = context.get_value(self.active)
        if binding and binding[0] is turn and trace.get_current_span() is binding[1]:
            context.attach(binding[2])

    def _close(self, turn, now):
        self._restore(turn)
        if turn.steps and not turn.steps[-1].end:
            step = turn.steps[-1]
            step.end = now
            step.span.end(end_time=now)

    async def inlet(self, body, __metadata__=None, __model__=None):
        if not self.valves.enabled:
            return body
        meta = __metadata__ or body.get("metadata") or {}
        key = turn_key(meta, body)
        if not key:
            log.debug("Lens: no stable turn identity")
            return body
        chat_id = meta.get("chat_id") or body.get("chat_id")
        # The collector keeps model messages for any traced turn, so unsaved chats are not traced at all.
        if not saved_chat(chat_id):
            return body
        now = time.time_ns()
        for old_key, old in list(self.turns.items()):
            if now - old.start > self.valves.turn_ttl_seconds * 10**9:
                self._close(old, now)
                old.root.set_status(StatusCode.ERROR, "abandoned")
                old.root.end(end_time=now)
                del self.turns[old_key]
        if key in self.turns:
            turn = self.turns[key]
            turn.resuming = True
            turn.resumes += 1
            turn.root.set_attribute("owui.resumes", turn.resumes)
            return body

        model = __model__ or meta.get("model") or {}
        info = model.get("info") or {}
        agent = str(info.get("id") or model.get("id") or body.get("model") or "unknown")
        name = str(info.get("name") or model.get("name") or agent)
        attrs = {
            # Lens reads input.value and output.value with its OpenInference decoder.
            "openinference.span.kind": "AGENT",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.id": agent,
            "gen_ai.agent.name": name,
            "owui.base_model": str(info.get("base_model_id") or agent),
            "owui.message_id": key[1],
            "owui.chat_id": key[0],
        }
        # Lens requires these on the root to join the trace to its eval agent run.
        build = self.valves.agent_version or os.getenv("WEBUI_BUILD_HASH", "")
        build = build.strip()
        if build and build != "dev-build":
            attrs["agent.version"] = build
        environment = (self.valves.deployment_environment or os.getenv("DEPLOYMENT_ENVIRONMENT", "")).strip()
        if environment:
            attrs["deployment.environment"] = environment
        source_chat = key[0]
        for label, ids in (
            ("available", (info.get("meta") or {}).get("skillIds")),
            ("activated", body.get("skill_ids")),
        ):
            if isinstance(ids, list) and ids:
                attrs[f"owui.skills.{label}"] = [sid for sid in ids if isinstance(sid, str)]

        parent = context.Context()
        links = []
        if meta.get("internal"):
            from open_webui.models.chats import Chats

            try:
                chat = await Chats.get_chat_by_id(meta["chat_id"])
            except (OSError, TimeoutError):
                log.exception("Lens: internal chat lookup failed")
                return body
            details = getattr(chat, "meta", None) or {}
            if details.get("type") == "subagent":
                # Subagent chats are internal; link to the conversation the user actually sees.
                source_chat = details.get("parent_chat_id") or source_chat
                parent_key = (details.get("parent_chat_id"), details.get("parent_message_id"))
                caller = self.turns.get(parent_key)
                attrs["owui.delegation"] = "background" if details.get("mode") == "background" else "foreground"
                if caller:
                    anchor = caller.steps[-1].span if caller.steps else caller.root
                    if attrs["owui.delegation"] == "background":
                        links.append(Link(anchor.get_span_context()))
                    else:
                        parent = trace.set_span_in_context(anchor, parent)
                else:
                    attrs["owui.parent_missing"] = True
                    log.warning("Lens: subagent parent not active in this worker")
        if self.valves.webui_url:
            attrs["agent.source.type"] = "custom"
            attrs["agent.source.url"] = f"{self.valves.webui_url.rstrip('/')}/c/{source_chat}"
        root = self.tracer.start_span(name, context=parent, attributes=attrs, links=links, start_time=now)
        if root.is_recording():
            user = next((m for m in reversed(body.get("messages") or []) if m.get("role") == "user"), {})
            self._capture(root, "input.value", text_of(user.get("content")))
            self.turns[key] = Turn(root, now)
        return body

    async def request(self, body, __metadata__=None):
        meta = __metadata__ or body.get("metadata") or {}
        turn = self.turns.get(turn_key(meta, body))
        if not self.valves.enabled or not turn:
            return body
        if turn.resuming:
            turn.resuming = False
            if meta.get("tool_approval_resume") == "tools" and turn.steps:
                return body
        now = time.time_ns()
        self._close(turn, now)
        parent = trace.set_span_in_context(turn.root)
        if not turn.steps:
            prepare = self.tracer.start_span(
                "Prepare request",
                context=parent,
                start_time=turn.start,
                attributes={"openinference.span.kind": "CHAIN", "owui.source_count": len(meta.get("sources") or [])},
            )
            if meta.get("sources"):
                retrieval = self.tracer.start_span(
                    "Knowledge retrieval",
                    context=trace.set_span_in_context(prepare),
                    start_time=now,
                    attributes={"openinference.span.kind": "RETRIEVER", "owui.timing": "unavailable"},
                )
                retrieval.end(end_time=now)
            prepare.end(end_time=now)
        index = len(turn.steps) + 1
        span = self.tracer.start_span(
            f"Agent step {index}",
            context=parent,
            start_time=now,
            attributes={"openinference.span.kind": "CHAIN", "owui.step": index},
        )
        turn.steps.append(Step(span, now))
        # OWUI's instrumented HTTP client injects W3C traceparent from this context.
        previous = context.get_current()
        binding = context.set_value(self.active, (turn, span, previous), previous)
        context.attach(trace.set_span_in_context(span, binding))
        return body

    async def stream(self, event, __metadata__=None):
        turn = self.turns.get(turn_key(__metadata__ or {}, {}))
        if not turn or not turn.steps:
            return event
        self._restore(turn)
        if not self.valves.enabled or not isinstance(event, dict):
            return event
        step = turn.steps[-1]
        step.last = time.time_ns()
        if not step.first:
            step.first = step.last
            step.span.set_attribute("owui.first_chunk_ms", (step.first - step.start) / 1e6)
        if event.get("error"):
            step.span.set_status(StatusCode.ERROR, "stream error")
        for choice in event.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            for call in (choice.get("delta") or {}).get("tool_calls") or []:
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    step.calls.add(call["id"])
            if choice.get("finish_reason"):
                step.span.set_attribute("owui.finish_reason", str(choice["finish_reason"]))
        return event

    def _tools(self, turn, items):
        calls = {}
        intervals = []
        failures = 0
        index = 0
        after_output = False
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = item.get("call_id") or item.get("id")
            if not isinstance(cid, str):
                continue
            if item.get("type") == "function_call":
                if after_output:
                    index = min(index + 1, len(turn.steps) - 1)
                    after_output = False
                calls[cid] = (item, index)
                continue
            if item.get("type") != "function_call_output" or cid not in calls:
                continue
            call, fallback = calls.pop(cid)
            after_output = not call.get("hidden")
            name = str(call.get("name") or (call.get("function") or {}).get("name") or "tool")
            start = epoch(call.get("started_at")) or epoch(item.get("started_at"))
            step = next((s for s in turn.steps if cid in s.calls), None)
            if not step and start:
                step = next((s for s in reversed(turn.steps) if s.start <= start <= s.end), None)
            step = step or turn.steps[fallback]
            start, end, quality = timing(call, item, step)
            if call.get("hidden") and quality == "window-approximate":
                start = end = step.start
                quality = "unavailable"
            if quality in ("exact", "duration"):
                intervals.append((start, end))
            error = failed(call, item)
            attrs = {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": name,
                "gen_ai.tool.call.id": cid,
                "owui.timing": quality,
                "owui.outcome": "failed" if error else str(item.get("status") or "unknown"),
            }
            if name == "view_skill":
                arguments = call.get("arguments") or (call.get("function") or {}).get("arguments")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except json.JSONDecodeError:
                        log.debug("Lens: malformed view_skill arguments")
                        arguments = None
                if isinstance(arguments, dict) and isinstance(arguments.get("id"), str):
                    attrs["owui.skill.id"] = arguments["id"]
                attrs["owui.skill.source"] = "preload" if call.get("hidden") else "model"
                attrs["owui.skill.state"] = (
                    "failed" if error else ("loaded" if item.get("status") == "completed" else "unknown")
                )
            span = self.tracer.start_span(
                name, context=trace.set_span_in_context(step.span), attributes=attrs, start_time=start
            )
            self._capture(
                span,
                "gen_ai.tool.call.arguments",
                call.get("arguments") or (call.get("function") or {}).get("arguments"),
            )
            self._capture(span, "gen_ai.tool.call.result", text_of(item.get("output")))
            if error:
                failures += 1
                span.set_status(StatusCode.ERROR, "tool failed")
            span.end(end_time=end)

        # Union excludes idle gaps and counts concurrent execution only once.
        wall = right = 0
        for start, end in sorted(intervals):
            wall += max(0, end - max(start, right))
            right = max(right, end)
        turn.root.set_attributes(
            {
                "owui.tool_failures": failures,
                "owui.measured_tools": len(intervals),
                "owui.tool_wall_ms": wall / 1e6,
                "owui.tool_work_ms": sum(end - start for start, end in intervals) / 1e6,
            }
        )

    async def outlet(self, body, __metadata__=None):
        turn = self.turns.pop(turn_key(__metadata__ or body.get("metadata") or {}, body), None)
        if not turn:
            return body
        now = time.time_ns()
        self._close(turn, now)
        try:
            assistant = next((m for m in reversed(body.get("messages") or []) if m.get("role") == "assistant"), {})
            if assistant.get("error") or body.get("error"):
                turn.root.set_status(StatusCode.ERROR, "assistant error")
            self._capture(turn.root, "output.value", text_of(assistant.get("content")))
            if self.valves.enabled and turn.steps:
                self._tools(turn, assistant.get("output") or [])
        finally:
            turn.root.end(end_time=now)
        return body
