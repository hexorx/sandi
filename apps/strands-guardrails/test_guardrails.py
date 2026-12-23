import json
import unittest
from unittest.mock import patch

from guardrails import blocked, inspect
from guardrail_streaming import VERDICT_MARKER, stream_with_verdict
from litellm_guardrail import LocalPatternGuardrail
from main import _exception_proxy_verdict, _proxy_verdict, _without_verdict_marker, live_answer
from streaming import GuardedAnswer, ProxyGuardrailBlocked, demo_events


class GuardrailTests(unittest.TestCase):
    def test_pii_detector_blocks_and_reports_details(self):
        results = inspect("Contact me at demo@example.test")
        self.assertTrue(blocked(results))
        self.assertIn("character", next(item["details"] for item in results if item["decision"] == "block"))

    def test_safe_text_is_allowed_by_each_guardrail(self):
        self.assertFalse(blocked(inspect("Please summarize this fictional note.")))


class LiteLLMGuardrailTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_chunks_are_json_text_for_litellm_proxy(self):
        async def response():
            yield {"id": "stream-json", "choices": [{"index": 0, "delta": {"content": "Safe."}}]}

        chunks = [chunk async for chunk in stream_with_verdict(response())]
        # LiteLLM v1.80.11 JSON-encodes BaseModels, passes strings through, and
        # interpolates other values with Python repr. Parse exactly what its SSE
        # wrapper sends so a dict regression fails on its single quotes.
        proxy_data = [chunk if isinstance(chunk, str) else str(chunk) for chunk in chunks]
        parsed = [json.loads(chunk) for chunk in proxy_data]
        self.assertEqual(parsed[0]["choices"][0]["delta"]["content"].split(VERDICT_MARKER, 1)[0], "Safe.")
        marker = parsed[0]["choices"][0]["delta"]["content"].split(VERDICT_MARKER, 1)[1]
        self.assertEqual(json.loads(marker)["decision"], "allow")
        self.assertIn("\\u001eSANDI_GUARDRAIL:", chunks[0])

    async def test_allow_verdict_is_attached_before_a_later_usage_chunk(self):
        async def response():
            yield {"id": "stream-finish", "choices": [{"index": 0, "delta": {"content": "Safe."}, "finish_reason": "stop"}]}
            yield {"id": "stream-finish", "choices": [], "usage": {"completion_tokens": 1}}

        chunks = [json.loads(chunk) async for chunk in stream_with_verdict(response())]
        first_content = chunks[0]["choices"][0]["delta"]["content"]
        self.assertIn(VERDICT_MARKER, first_content)
        self.assertEqual(json.loads(first_content.split(VERDICT_MARKER, 1)[1])["decision"], "allow")

    async def test_blocked_stream_chunk_is_json_text_for_litellm_proxy(self):
        async def response():
            yield {"id": "stream-block", "choices": [{"index": 0, "delta": {"content": "demo@example.test"}}]}

        chunks = [chunk async for chunk in stream_with_verdict(response())]
        self.assertEqual(len(chunks), 1)
        parsed = json.loads(chunks[0])
        self.assertEqual(parsed["guardrail_verdict"]["decision"], "block")
        self.assertNotIn("demo@example.test", chunks[0])

    async def test_custom_pre_call_hook_allows_safe_prompt(self):
        callback = LocalPatternGuardrail()

        result = await callback.async_pre_call_hook(None, None, {
            "messages": [{"role": "user", "content": "Summarize this fictional note."}],
        }, "completion")

        self.assertEqual(result["messages"][0]["content"], "Summarize this fictional note.")

    async def test_custom_pre_call_hook_blocks_email_prompt(self):
        callback = LocalPatternGuardrail()

        with self.assertRaises(Exception) as raised:
            await callback.async_pre_call_hook(None, None, {
                "messages": [{"role": "user", "content": "Contact demo@example.test"}],
            }, "completion")

        self.assertEqual(raised.exception.status_code, 400)
        self.assertIn("email detector", str(raised.exception.detail))

    async def test_stream_hook_emits_allow_verdict_after_safe_chunks(self):
        callback = LocalPatternGuardrail()
        chunks = [
            {"id": "stream-1", "choices": [{"index": 0, "delta": {"content": "Safe answer."}, "finish_reason": None}]},
        ]

        async def response():
            for chunk in chunks:
                yield chunk

        result = [item async for item in callback.async_post_call_streaming_iterator_hook(None, response(), {})]

        terminal_chunk = json.loads(result[0])
        terminal_content = terminal_chunk["choices"][0]["delta"]["content"]
        answer, embedded_verdict = _without_verdict_marker(terminal_content)
        self.assertEqual(answer, "Safe answer.")
        self.assertEqual(terminal_chunk["choices"][0]["finish_reason"], "stop")
        verdict = terminal_chunk["guardrail_verdict"]
        self.assertEqual(embedded_verdict, verdict)
        self.assertEqual(verdict["decision"], "allow")
        self.assertEqual(verdict["guardrails"][0]["name"], "email detector")

    async def test_stream_hook_withholds_blocked_chunks_and_emits_verdict(self):
        callback = LocalPatternGuardrail()
        secret = "The fictional contact is demo@example.test."

        async def response():
            yield {"id": "stream-2", "choices": [{"index": 0, "delta": {"content": secret}, "finish_reason": None}]}

        result = [item async for item in callback.async_post_call_streaming_iterator_hook(None, response(), {})]

        self.assertEqual(len(result), 1)
        self.assertNotIn(secret, str(result))
        chunk = json.loads(result[0])
        self.assertEqual(chunk["choices"][0]["finish_reason"], "content_filter")
        verdict = chunk["guardrail_verdict"]
        self.assertEqual(verdict["decision"], "block")
        self.assertEqual(verdict["guardrails"][0]["name"], "email detector")
        marker = chunk["choices"][0]["delta"]["content"]
        self.assertTrue(marker.startswith(VERDICT_MARKER))
        self.assertEqual(json.loads(marker[len(VERDICT_MARKER):]), verdict)


class ProxyVerdictAdapterTests(unittest.TestCase):
    def test_exception_group_exposes_nested_proxy_verdict(self):
        verdict = {"guardrail_name": "local-pattern-guardrail", "decision": "block", "guardrails": []}

        class ProxyError(Exception):
            def __init__(self, body):
                self.body = body

        error = ExceptionGroup("unhandled errors in a TaskGroup", [ProxyError({"detail": verdict})])
        self.assertEqual(_exception_proxy_verdict(error), verdict)

    def test_strands_marker_is_removed_from_answer_and_adapted(self):
        verdict = {"guardrail_name": "local-pattern-guardrail", "decision": "allow", "guardrails": []}
        text = f"Safe answer.{VERDICT_MARKER}{json.dumps(verdict)}"

        answer, received_verdict = _without_verdict_marker(text)

        self.assertEqual(answer, "Safe answer.")
        self.assertEqual(received_verdict, verdict)

    def test_input_error_detail_is_the_proxy_verdict(self):
        verdict = {
            "guardrail_name": "local-pattern-guardrail",
            "decision": "block",
            "details": "Email detector blocked input.",
            "guardrails": [],
        }

        self.assertEqual(_proxy_verdict({"detail": verdict}), verdict)

    def test_live_bad_request_repr_exposes_proxy_verdict(self):
        verdict = {
            "guardrail_name": "local-pattern-guardrail",
            "decision": "block",
            "details": "Email detector blocked input.",
            "guardrails": [],
        }

        class BadRequestError(Exception):
            pass

        error = BadRequestError(f"Litellm_proxyException - {verdict!r}")
        self.assertEqual(_exception_proxy_verdict(error), verdict)


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_grouped_proxy_input_block_emits_guardrail_and_done_events(self):
        verdict = {
            "guardrail_name": "local-pattern-guardrail",
            "decision": "block",
            "details": "Email detector blocked input.",
            "guardrails": [{"name": "email detector", "decision": "block", "details": "Email detected."}],
        }

        class ProxyError(Exception):
            body = {"detail": verdict}

        class FailingAgent:
            def __init__(self, model):
                pass

            async def stream_async(self, prompt):
                raise ExceptionGroup("unhandled errors in a TaskGroup", [ProxyError()])
                yield  # Make this an async generator.

        with patch("main.Agent", FailingAgent):
            events = [chunk.decode() async for chunk in demo_events(
                "This passes local inspection.", mock=False,
                get_answer=lambda: live_answer("This passes local inspection."),
            )]

        self.assertIn('event: guardrail', events[0])
        self.assertIn('"stage":"input"', events[0])
        self.assertIn('"decision":"block"', events[0])
        self.assertIn('event: done', events[-1])

    async def test_stream_emits_tokens_and_final_guardrail_result(self):
        events = [chunk.decode() async for chunk in demo_events("Summarize this note.", mock=True)]
        self.assertTrue(any("event: token" in chunk for chunk in events))
        verdict = next(chunk for chunk in events if "event: guardrail" in chunk)
        self.assertIn('"decision":"allow"', verdict)
        self.assertIn('"name":"unsafe request filter"', verdict)

    async def test_blocked_path_emits_guardrail_result_and_no_token(self):
        events = [chunk.decode() async for chunk in demo_events("Email demo@example.test", mock=True)]
        self.assertFalse(any("event: token" in chunk for chunk in events))
        verdict = next(chunk for chunk in events if "event: guardrail" in chunk)
        self.assertIn('"decision":"block"', verdict)

    async def test_blocked_output_emits_details_without_leaking_tokens(self):
        async def answer_with_email():
            return GuardedAnswer(
                "The fictional contact is demo@example.test.",
                {
                    "guardrail_name": "local-pattern-guardrail",
                    "decision": "block",
                    "details": "Email address detected.",
                    "guardrails": [{
                        "name": "email detector", "decision": "block", "details": "Email address detected.",
                    }],
                },
            )

        events = [chunk.decode() async for chunk in demo_events(
            "Write a fictional memo.", mock=False, get_answer=answer_with_email,
        )]

        self.assertFalse(any("event: token" in chunk for chunk in events))
        verdict = next(chunk for chunk in events if "event: guardrail" in chunk)
        self.assertIn('"stage":"output"', verdict)
        self.assertIn('"name":"email detector","decision":"block"', verdict)
        self.assertNotIn("demo@example.test", "".join(events))

    async def test_live_input_block_adapts_proxy_verdict_without_local_reinspection(self):
        verdict = {
            "guardrail_name": "local-pattern-guardrail",
            "decision": "block",
            "details": "Email detector blocked input.",
            "guardrails": [{
                "name": "email detector", "decision": "block", "details": "Email detector blocked input.",
            }],
        }

        async def blocked_by_proxy():
            raise ProxyGuardrailBlocked(verdict)

        events = [chunk.decode() async for chunk in demo_events(
            "This prompt passes local inspection.", mock=False, get_answer=blocked_by_proxy,
        )]

        self.assertFalse(any("event: token" in chunk for chunk in events))
        self.assertIn('"stage":"input"', events[0])
        self.assertIn('"decision":"block"', events[0])


if __name__ == "__main__":
    unittest.main()
