"""The live paths with stand-ins for Google: no network, no key. Run: python -m unittest -v test_live"""
import asyncio
import base64
import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ["CONSOLE_TOKEN"] = "test-token"
os.environ["SAKSHI_OFFLINE"] = "1"

from fastapi.testclient import TestClient
from google.genai import errors, types
from starlette.websockets import WebSocketDisconnect

import listener
import sakshi
import server
import voice

WAV = base64.b64encode(b"RIFF....WAVE").decode()
CLAIM = {"topic": "returns", "assertion": {"guaranteed": True}, "confidence": 0.9, "quote": "guaranteed"}
REPLY = json.dumps({"claims": [CLAIM], "language": "ta", "transcript": "guaranteed"})


def reply(text):
    usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=20, thoughts_token_count=5)
    return SimpleNamespace(text=text, usage_metadata=usage)


class FakeClient:
    def __init__(self, *answers):
        self.calls, answers = [], list(answers)

        async def generate_content(**kwargs):
            self.calls.append(kwargs)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return reply(answer)

        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))


class Listener(unittest.TestCase):
    def test_claims_and_tokens(self):
        client = FakeClient(REPLY)
        result = asyncio.run(listener.extract(b"RIFF", client))
        self.assertEqual((result["claims"], result["language"]), ([CLAIM], "ta"))
        self.assertEqual(result["tokens"], {"input": 100, "output": 25})
        config = client.calls[0]["config"]
        self.assertIsNone(config.temperature)  # deprecated for Gemini 3.x
        self.assertEqual(config.thinking_config.thinking_level, types.ThinkingLevel.LOW)

    def test_summary_keeps_only_numbers_from_the_receipt(self):
        receipt = {"key_terms": ["Lock-in is 5 years."], "outcome": "held"}
        good = json.dumps({"customer": "Lock-in is 5 years.", "customer_english": "The lock-in is 5 years.", "officer": "Review the held sale."})
        note = asyncio.run(listener.summarise(receipt, "ta", FakeClient(good)))
        self.assertEqual(note["officer"], "Review the held sale.")
        bad = json.dumps({"customer": "Lock-in is 3 years.", "officer": "ok"})
        with self.assertRaises(ValueError):
            asyncio.run(listener.summarise(receipt, "en", FakeClient(bad)))

    def test_falls_back_to_transcript_when_audio_with_schema_is_refused(self):
        refused = errors.ClientError(400, {"error": {"message": "unsupported"}})
        client = FakeClient(refused, "returns guaranteed", REPLY)
        result = asyncio.run(listener.extract(b"RIFF", client))
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(result["tokens"]["input"], 200)

    @staticmethod
    def timed_client(*plans):
        """plans: per call, (seconds to wait, answer or Exception). Records which calls were cancelled."""
        client, plans = SimpleNamespace(cancelled=[], n=0), list(plans)

        async def generate_content(**kwargs):
            client.n += 1
            mine = client.n
            wait, answer = plans.pop(0)
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                client.cancelled.append(mine)
                raise
            if isinstance(answer, Exception):
                raise answer
            return reply(answer)

        client.aio = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        return client

    def test_hedge_second_call_wins_and_first_is_cancelled(self):
        client = self.timed_client((5, REPLY), (0, REPLY))
        with mock.patch.object(listener, "HEDGE_AFTER", 0.05):
            result = asyncio.run(listener.extract(b"RIFF", client))
        self.assertEqual(result["hedge"], {"fired": True, "winner": 2})
        self.assertEqual(client.cancelled, [1])

    def test_no_hedge_when_the_first_call_is_quick(self):
        client = self.timed_client((0, REPLY))
        with mock.patch.object(listener, "HEDGE_AFTER", 0.5):
            result = asyncio.run(listener.extract(b"RIFF", client))
        self.assertEqual((result["hedge"], client.n), ({"fired": False, "winner": 1}, 1))

    def test_both_hedged_calls_failing_still_raises(self):
        boom = errors.ServerError(500, {"error": {"message": "down"}})
        client = self.timed_client((0.2, boom), (0, boom))
        with mock.patch.object(listener, "HEDGE_AFTER", 0.05), self.assertRaises(errors.ServerError):
            asyncio.run(listener.extract(b"RIFF", client))

    def test_bad_replies_raise(self):
        for text in ("not json", "[]", '{"claims": 3}', '{"claims": ["x"]}', None):
            with self.subTest(text=text), self.assertRaises(ValueError):
                listener.parse(text)


class Tracing(unittest.TestCase):
    def test_flush_is_safe_when_nothing_is_exported(self):
        import tracing
        tracing.flush()  # off locally: no error, no network

    def test_listener_call_is_a_span_with_its_tokens_and_hedge(self):
        from opentelemetry import trace
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        import tracing
        tracing.setup()
        memory = InMemorySpanExporter()
        trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(memory))
        asyncio.run(listener.extract(b"RIFF", FakeClient(REPLY)))
        span = [s for s in memory.get_finished_spans() if s.name == "listener.extract"][0]
        self.assertEqual((span.attributes["tokens.input"], span.attributes["hedge.fired"]), (100, False))
        self.assertEqual(len(tracing.trace_id(span)), 32)
        self.assertEqual(tracing.link("abc"), "")  # not exported off Cloud Run


class ListenerRetry(unittest.TestCase):
    def test_429_is_retried_once_then_raised(self):
        calls = []

        async def fake(client, contents):
            calls.append(1)
            raise errors.ClientError(429, {"error": {"message": "x", "status": "RESOURCE_EXHAUSTED"}}, None)

        async def run():
            with mock.patch.object(listener, "_hedged", fake), mock.patch.object(listener.asyncio, "sleep", mock.AsyncMock()):
                await listener._hedged_retry(None, [])
        with self.assertRaises(errors.ClientError):
            asyncio.run(run())
        self.assertEqual(len(calls), 2)

    def test_digest_names_each_topic_once_in_plain_words(self):
        receipt = {"claims": [{"topic": "lock_in", "verdict": "contradiction", "quote": "a"},
                              {"topic": "returns", "verdict": "contradiction", "quote": "b"},
                              {"topic": "lock_in", "verdict": "contradiction", "quote": "c"}],
                   "corrected_by_seller": ["lock_in", "lock_in"], "corrected_by_sakshi": ["returns"]}
        out = listener.digest(receipt)
        self.assertEqual(out["false_statements"], {"lock-in": 2, "returns": 1})
        self.assertEqual(out["topics_misstated"], 2)
        self.assertEqual(out["corrected_by_seller"], ["lock-in"])


class Voice(unittest.TestCase):
    def test_agent_builds_and_only_knows_the_fact_sheet(self):
        agent = voice.build_agent()
        self.assertEqual(agent.tools[0].behavior, types.Behavior.BLOCKING)
        self.assertEqual(voice.get_fact("lock_in")["message"], "There is a 5-year lock-in.")
        self.assertEqual(voice.get_fact("tax")["status"], "error")

    def test_one_instruction_at_a_time_and_events(self):
        sent, heard = [], []

        async def emit(kind, value):
            heard.append((kind, value))

        subject = voice.Voice(emit)
        subject.queue = SimpleNamespace(send_content=lambda c: sent.append(c.parts[0].text))
        subject.say("one", "ta")
        subject.say("two", "ta")
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("SPEAK in Tamil mixed with English. ") and sent[0].endswith("Statement: one"))
        self.assertIn("apology", sent[0])

        def event(**fields):
            base = dict(error_code=None, interrupted=None, content=None, output_transcription=None,
                        input_transcription=None, turn_complete=None)
            return SimpleNamespace(**{**base, **fields})

        audio = types.Content(parts=[types.Part(inline_data=types.Blob(data=b"pcm", mime_type="audio/pcm"))])
        asyncio.run(subject.handle(event(content=audio)))
        asyncio.run(subject.handle(event(output_transcription=types.Transcription(text="hi", finished=False))))
        asyncio.run(subject.handle(event(output_transcription=types.Transcription(text=" all", finished=False))))
        asyncio.run(subject.handle(event(input_transcription=types.Transcription(text="what", finished=False))))
        asyncio.run(subject.handle(event(output_transcription=types.Transcription(text="hi all", finished=True))))
        asyncio.run(subject.handle(event(turn_complete=True)))
        self.assertEqual(heard, [("audio", b"pcm"), ("caption_partial", "hi"), ("caption_partial", "hi all"),
                                 ("customer_partial", "what"), ("caption", "hi all"), ("done", None)])  # text so far, then the final caption
        self.assertEqual(len(sent), 2)

    def test_start_passes_a_valid_run_config(self):
        async def run():
            async def no_events(*args, **kwargs):
                self.assertEqual(kwargs["run_config"].response_modalities, ["AUDIO"])
                return
                yield

            async def emit(kind, value):
                pass

            with mock.patch.object(voice.InMemoryRunner, "run_live", no_events):
                subject = voice.Voice(emit)
                await subject.start()
                await subject.task

        asyncio.run(run())


class FakeVoice:
    last = None

    def __init__(self, emit):
        self.emit, self.said, self.pcm, self.queue, self.closed = emit, [], [], True, False
        FakeVoice.last = self

    async def start(self):
        pass

    def say(self, text, language, sample=()):
        self.said.append((language, text))

    def send_audio(self, pcm):
        self.pcm.append(pcm)

    def close(self):
        self.closed = True


class LiveServer(unittest.TestCase):
    def setUp(self):
        server.session, server.epoch, server.asking = sakshi.Session(), 0, False
        server.lock = asyncio.Lock()
        for patcher in (mock.patch.object(server, "LIVE", True), mock.patch.object(server.voice, "Voice", FakeVoice)):
            patcher.start()
            self.addCleanup(patcher.stop)
        client = TestClient(server.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.client = client

    def until(self, ws, kind, **match):
        while True:
            message = ws.receive_json()
            if message["type"] == kind and all(message.get(k) == v for k, v in match.items()):
                return message

    def test_utterance_nudges_then_speaks_in_the_speakers_language(self):
        async def extract(wav):
            return {"claims": [CLAIM], "language": "ta", "transcript": "guaranteed", "tokens": {}}

        with mock.patch.object(listener, "extract", extract), self.client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "consent"})
            self.until(ws, "state", state="listening")
            ws.send_json({"type": "utterance", "wav_b64": WAV})
            self.until(ws, "nudge")
            ws.send_json({"type": "utterance", "wav_b64": WAV})  # repeated, so not corrected
            self.assertTrue(self.until(ws, "speak")["voiced"])
            self.until(ws, "state", state="listening")
            self.assertEqual(FakeVoice.last.said[0][0], "ta")

    def test_language_is_the_most_heard_non_english_one(self):
        server.heard[:] = [("ta", "a"), ("en", "b"), ("ml", "c"), ("ta", "d"), ("en", "e")]
        self.assertEqual(server.conversation(), ("ta", ["d", "e"]))
        server.heard[:] = [("en", "only")]
        self.assertEqual(server.conversation()[0], "en")
        server.heard.clear()

    def test_result_after_consent_is_withdrawn_is_dropped(self):
        async def slow(wav):
            await asyncio.sleep(0.3)
            return {"claims": [CLAIM], "language": "ta", "transcript": "x", "tokens": {}}

        with mock.patch.object(listener, "extract", slow), self.client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "consent"})
            self.until(ws, "state", state="listening")
            ws.send_json({"type": "utterance", "wav_b64": WAV})
            ws.send_json({"type": "stop"})
            self.until(ws, "state", state="stopped")
            time.sleep(0.6)
            self.assertEqual((server.session.claims, server.session.state), ([], "stopped"))
            self.assertTrue(FakeVoice.last.closed)

    def test_listener_failure_says_it_could_not_check(self):
        async def broken(wav):
            raise ValueError("no")

        with mock.patch.object(listener, "extract", broken), self.client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "consent"})
            self.until(ws, "state", state="listening")
            ws.send_json({"type": "utterance", "wav_b64": WAV})
            self.until(ws, "notice")
            self.assertTrue(server.session.unverified)

    def test_asking_streams_audio_only_while_asking(self):
        chunk = base64.b64encode(b"\x01\x00" * 10).decode()
        with self.client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "consent"})
            self.until(ws, "state", state="listening")
            ws.send_json({"type": "audio", "pcm_b64": chunk})
            ws.send_json({"type": "ask_start"})
            self.until(ws, "asking", on=True)
            ws.send_json({"type": "audio", "pcm_b64": chunk})
            ws.send_json({"type": "ask_stop"})
            self.until(ws, "asking", on=False)
            self.assertEqual([len(p) for p in FakeVoice.last.pcm], [20, 32000])

    def test_passcode_protects_pages_api_and_socket(self):
        with mock.patch.object(server, "CODES", ["let-me-in"]):
            self.assertEqual(self.client.get("/api/cases").status_code, 401)
            with self.assertRaises(WebSocketDisconnect), self.client.websocket_connect("/ws") as ws:
                ws.receive_json()
            self.assertEqual(self.client.post("/login", content="code=wrong").status_code, 401)
            self.assertEqual(self.client.post("/login", content="code=let-me-in",
                                              follow_redirects=False).status_code, 303)
            self.assertEqual(self.client.get("/api/cases").status_code, 200)
            self.client.cookies.clear()


if __name__ == "__main__":
    unittest.main()
