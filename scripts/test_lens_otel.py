import asyncio
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from config.functions.lens_otel_filter import Filter


class LensTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        self.sink = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(self.sink))
        self.filter = Filter()
        self.filter.tracer = provider.get_tracer("open_webui.lens")
        self.meta = {"chat_id": "chat", "message_id": "first"}
        self.body = {"model": "base", "messages": [{"role": "user", "content": "PRIVATE"}]}

    async def start(self, meta, name):
        model = {"id": name, "name": name, "info": {"base_model_id": "base"}}
        await self.filter.inlet(self.body, meta, model)
        await self.filter.request(self.body, meta)

    async def test_workspace_identity_and_async_w3c_parentage(self):
        await self.start(self.meta, "disabled")
        self.assertFalse(self.filter.turns)
        self.filter.valves.enabled = True
        tracer = self.filter.tracer
        propagator = TraceContextTextMapPropagator()

        async def agent(name):
            meta = dict(self.meta, message_id=name)
            before = trace.get_current_span()
            await self.start(meta, name)
            await asyncio.sleep(0)
            with tracer.start_as_current_span("POST") as client:
                headers = {}
                propagator.inject(headers)
                model = tracer.start_span("base", context=propagator.extract(headers))
                model.end()
            await self.filter.stream({"choices": []}, meta)
            self.assertIs(trace.get_current_span(), before)
            await self.filter.outlet(self.body, meta)
            return client.get_span_context().trace_id

        ids = await asyncio.gather(agent("writer"), agent("editor"))
        self.assertNotEqual(*ids)
        for name, tid in zip(("writer", "editor"), ids):
            spans = {s.name: s for s in self.sink.get_finished_spans() if s.context.trace_id == tid}
            self.assertEqual(spans[name].attributes["gen_ai.agent.id"], name)
            self.assertEqual(spans[name].attributes["owui.base_model"], "base")
            self.assertEqual(len(spans), 5)
            for parent, child in ((name, "Agent step 1"), ("Agent step 1", "POST"), ("POST", "base")):
                self.assertEqual(spans[child].parent.span_id, spans[parent].context.span_id)

    async def test_overlapping_tools_resume_and_privacy(self):
        self.filter.valves.enabled = True
        await self.start(self.meta, "agent")
        await self.filter.stream({"choices": [{"delta": {"tool_calls": [{"id": "a"}, {"id": "b"}]}}]}, self.meta)
        await self.start(dict(self.meta, tool_approval_resume="tools"), "agent")
        await self.filter.request(self.body, self.meta)
        output = [
            {
                "type": "function_call",
                "call_id": "a",
                "name": "lookup",
                "arguments": "PRIVATE",
                "started_at": 100.25,
                "ended_at": 100.5,
            },
            {"type": "function_call", "call_id": "b", "name": "view_skill", "started_at": 100, "ended_at": 101},
            {"type": "function_call_output", "call_id": "b", "status": "completed", "output": "PRIVATE"},
            {"type": "function_call_output", "call_id": "a", "status": "failed", "started_at": 99, "ended_at": 102},
            {"type": "function_call", "call_id": "c", "name": "unknown"},
            {"type": "function_call_output", "call_id": "c", "output": "Error: PRIVATE"},
        ]
        await self.filter.outlet({"messages": [{"role": "assistant", "output": output}]}, self.meta)
        spans = {s.name: s for s in self.sink.get_finished_spans()}
        self.assertNotIn("Agent step 3", spans)
        self.assertEqual(spans["agent"].attributes["owui.resumes"], 1)
        for name, duration in (("lookup", 250), ("view_skill", 1000)):
            span = spans[name]
            self.assertEqual(span.end_time - span.start_time, duration * 10**6)
            self.assertEqual(span.parent.span_id, spans["Agent step 1"].context.span_id)
        self.assertEqual(spans["unknown"].parent.span_id, spans["Agent step 2"].context.span_id)
        self.assertEqual(spans["unknown"].attributes["owui.timing"], "window-approximate")
        self.assertEqual(spans["view_skill"].attributes["owui.skill.state"], "loaded")
        self.assertEqual(spans["lookup"].status.status_code, trace.StatusCode.ERROR)
        self.assertEqual(spans["agent"].attributes["owui.tool_failures"], 2)
        self.assertEqual(spans["agent"].attributes["owui.tool_wall_ms"], 1000)
        self.assertEqual(spans["agent"].attributes["owui.tool_work_ms"], 1250)
        self.assertNotIn("PRIVATE", "".join(s.to_json() for s in spans.values()))

    async def test_preload_does_not_advance_step_or_invent_execution(self):
        self.filter.valves.enabled = True
        await self.filter.inlet(
            {"skill_ids": ["research"]}, self.meta, {"id": "agent", "info": {"meta": {"skillIds": ["research"]}}}
        )
        await self.filter.request(self.body, self.meta)
        await self.filter.stream({}, self.meta)
        await self.filter.request(self.body, self.meta)
        items = [
            {
                "type": "function_call",
                "call_id": "p",
                "name": "view_skill",
                "hidden": True,
                "arguments": '{"id":"research","extra":"PRIVATE"}',
            },
            {"type": "function_call_output", "call_id": "p", "status": "completed"},
            {"type": "function_call", "call_id": "q", "name": "query"},
            {"type": "function_call_output", "call_id": "q", "started_at": 1700000000000, "duration": 0.125},
        ]
        await self.filter.outlet({"messages": [{"role": "assistant", "output": items}]}, self.meta)
        spans = {s.name: s for s in self.sink.get_finished_spans()}
        skill = spans["view_skill"]
        self.assertEqual(skill.attributes["owui.skill.id"], "research")
        self.assertEqual(skill.attributes["owui.skill.state"], "loaded")
        self.assertEqual(skill.attributes["owui.timing"], "unavailable")
        self.assertNotIn("PRIVATE", skill.to_json())
        self.assertEqual(spans["query"].parent.span_id, spans["Agent step 1"].context.span_id)
        self.assertEqual(spans["query"].start_time, 1700000000000000000)
        self.assertEqual(spans["agent"].attributes["owui.tool_wall_ms"], 125)

    async def test_content_capture_and_source_link(self):
        self.filter.valves.enabled = True
        self.filter.valves.capture_content = True
        self.filter.valves.max_content_chars = 1000
        self.filter.valves.webui_url = "https://owui.example/"
        self.body["messages"] = [
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": [{"type": "text", "text": "ask"}, {"type": "image_url", "image_url": "IMG"}]},
        ]
        await self.start(self.meta, "agent")
        output = [
            {"type": "function_call", "call_id": "a", "name": "lookup", "arguments": '{"q":"x"}'},
            {"type": "function_call_output", "call_id": "a", "output": [{"type": "input_text", "text": "y" * 1500}]},
        ]
        await self.filter.outlet(
            {"messages": [{"role": "assistant", "content": "answer", "output": output}]}, self.meta
        )
        spans = {s.name: s for s in self.sink.get_finished_spans()}
        root = spans["agent"].attributes
        self.assertEqual(root["openinference.span.kind"], "AGENT")
        self.assertEqual((root["input.value"], root["output.value"]), ("ask", "answer"))
        self.assertEqual(root["agent.source.url"], "https://owui.example/c/chat")
        tool = spans["lookup"].attributes
        self.assertNotIn("openinference.span.kind", tool)
        self.assertEqual(tool["gen_ai.tool.call.arguments"], '{"q":"x"}')
        self.assertEqual(tool["gen_ai.tool.call.result"], "y" * 1000 + "\n[truncated 500 characters]")

    async def test_eval_identity_attributes(self):
        self.filter.valves.enabled = True

        def root(name):
            return next(s for s in self.sink.get_finished_spans() if s.name == name).attributes

        async def run(name, **env):
            meta = dict(self.meta, message_id=name)
            with patch.dict("os.environ", env, clear=False):
                await self.start(meta, name)
            await self.filter.outlet(self.body, meta)

        await run("from-env", WEBUI_BUILD_HASH="abc123")
        self.assertEqual(root("from-env")["agent.version"], "abc123")
        self.assertEqual(root("from-env")["deployment.environment"], "lens-eval")
        self.filter.valves.agent_version = "override-sha"
        self.filter.valves.deployment_environment = "staging"
        await run("explicit")
        self.assertEqual(root("explicit")["agent.version"], "override-sha")
        self.assertEqual(root("explicit")["deployment.environment"], "staging")
        self.filter.valves.agent_version = ""
        self.filter.valves.deployment_environment = ""
        await run("dev", WEBUI_BUILD_HASH="dev-build", DEPLOYMENT_ENVIRONMENT="")
        self.assertNotIn("agent.version", root("dev"))
        self.assertNotIn("deployment.environment", root("dev"))

    async def test_unsaved_chats_are_not_traced(self):
        self.filter.valves.enabled = True
        for chat in ("local", "local:abc", "temporary:abc", "channel:abc"):
            await self.start({"chat_id": chat, "session_id": "s", "message_id": "m"}, "agent")
        self.assertFalse(self.filter.turns)

    async def test_delegation(self):
        self.filter.valves.enabled = True
        self.filter.valves.webui_url = "https://owui.example"
        await self.start(self.meta, "caller")
        parent = trace.get_current_span().get_span_context()
        for mode in ("foreground", "background"):
            details = dict(type="subagent", mode=mode, parent_chat_id="chat", parent_message_id="first")
            chats = SimpleNamespace(get_chat_by_id=AsyncMock(return_value=SimpleNamespace(meta=details)))
            meta = {"internal": True, "chat_id": mode, "message_id": "child"}
            with patch.dict(sys.modules, {"open_webui.models.chats": SimpleNamespace(Chats=chats)}):
                await self.start(meta, mode)
                await self.filter.outlet(self.body, meta)
            self.assertEqual(trace.get_current_span().get_span_context(), parent)
        await self.filter.outlet(self.body, self.meta)
        spans = {s.name: s for s in self.sink.get_finished_spans()}
        self.assertEqual(spans["background"].attributes["agent.source.url"], "https://owui.example/c/chat")
        self.assertEqual(spans["foreground"].parent, parent)
        self.assertNotEqual(spans["background"].context.trace_id, parent.trace_id)
        self.assertEqual(spans["background"].links[0].context, parent)
