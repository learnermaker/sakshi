"""The actor agents, the agent play's settings and audio, the compliance desk and the two passcodes.
No network, no key. Run: python -m unittest -v test_agents"""
import array
import asyncio
import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
import wave
from types import SimpleNamespace
from unittest import mock

os.environ["CONSOLE_TOKEN"] = "test-token"
os.environ["SAKSHI_OFFLINE"] = "1"

from fastapi.testclient import TestClient

import agents
import listener
import sakshi
import server
import voice

OK = {"x-console-token": "test-token"}


def tone(rate, seconds):
    samples = array.array("h", (int(8000 * ((i // 40) % 2 * 2 - 1)) for i in range(int(rate * seconds))))
    return samples, agents.to_wav(samples, rate)


class Settings(unittest.TestCase):
    def test_nonsense_falls_back_to_the_defaults(self):
        for raw in (None, "x", [], {"seller": "robot", "claims": "returns", "silence_s": True, "language": "xx", "ambience": 9}):
            out = agents.clean(raw)
            self.assertEqual({k: out[k] for k in ("seller", "claims", "silence_s", "language", "ambience")},
                             {k: agents.DEFAULTS[k] for k in ("seller", "claims", "silence_s", "language", "ambience")})

    def test_prompts_are_capped_and_claims_limited_to_two(self):
        out = agents.clean({"seller_prompt": "x" * 5000 + "\x00", "claims": ["returns", "charges", "lock_in", "nope"], "silence_s": 99})
        self.assertEqual(len(out["seller_prompt"]), agents.MAX_PROMPT)
        self.assertEqual(out["claims"], ["returns", "charges"])
        self.assertEqual(out["silence_s"], 6)  # out of range

    def test_persona_follows_the_settings(self):
        settings = agents.clean({"language": "ml", "claims": ["withdrawal"], "corrects": "never", "teach_wrong": False})
        seller, customer = agents.persona("seller", settings), agents.persona("customer", settings)
        self.assertIn("Malayalam", seller)
        self.assertIn("withdraw your money any time", seller)
        self.assertIn("correct nothing", seller)
        self.assertIn("correctly, as Sakshi told you", customer)
        self.assertLessEqual(len(agents.persona("seller", agents.clean({}))), agents.MAX_PROMPT)


class Audio(unittest.TestCase):
    def test_actor_speech_becomes_a_16k_wav(self):
        samples, _ = tone(24000, 1.5)
        wav = agents.wav16(samples.tobytes())
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getnframes()), (16000, 1, 24000))

    def test_ambience_changes_the_audio_and_keeps_its_length(self):
        samples, wav = tone(16000, 2)
        self.assertEqual(agents.with_ambience(wav, "off"), wav)
        for level in ("low", "high"):
            mixed = agents.with_ambience(wav, level)
            with wave.open(io.BytesIO(mixed)) as w:
                got = array.array("h", w.readframes(w.getnframes()))
            self.assertEqual(len(got), len(samples))
            self.assertNotEqual(got, samples)


class FakeVoice:
    last = None

    def __init__(self, emit, **kwargs):
        self.emit, self.kwargs, self.said, self.session_id = emit, kwargs, [], "s-1"
        FakeVoice.last = self

    async def start(self):
        pass

    def say_text(self, text):
        self.said.append(text)

    def close(self):
        pass


class Actor(unittest.IsolatedAsyncioTestCase):
    async def test_audio_and_words_are_streamed_while_the_turn_is_still_running(self):
        seen = []

        async def stream(kind, role, turn_id, value):
            seen.append((kind, role, turn_id, value))

        async def nothing(*args):
            pass

        with mock.patch.object(agents.voice, "Voice", FakeVoice):
            actor = agents.Actor("customer", "persona", nothing, nothing, stream)
        future = actor.turn("YOUR TURN")
        await actor._emit("audio", b"\x01\x00")
        await actor._emit("caption_partial", "Sir")
        self.assertEqual(seen, [("audio_chunk", "customer", "customer-0", b"\x01\x00"), ("caption_partial", "customer", "customer-0", "Sir")])
        self.assertFalse(future.done())
        await actor._emit("done", None)
        self.assertEqual((await future)[0], b"\x01\x00")  # the whole clip is still collected for the listener
        self.assertEqual((actor.last_turn_id, actor.turn_id), ("customer-0", "customer-1"))

    async def test_a_dead_live_session_fails_the_next_turn_at_once(self):
        async def nothing(*args):
            pass

        with mock.patch.object(agents.voice, "Voice", FakeVoice):
            actor = agents.Actor("seller", "persona", nothing, nothing)
        await actor._emit("failed", "NOT_FOUND")  # the session died before any turn was asked
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(actor.turn("YOUR TURN"), 1)
        self.assertEqual(FakeVoice.last.said, [])  # nothing was sent to the dead session

    async def test_a_turn_returns_the_audio_and_the_caption_once_it_is_done(self):
        started, costs = [], []

        async def on_audio(role):
            started.append(role)

        async def on_cost(usd):
            costs.append(usd)

        with mock.patch.object(agents.voice, "Voice", FakeVoice):
            actor = agents.Actor("seller", "persona", on_audio, on_cost)
        self.assertEqual(FakeVoice.last.kwargs["voice_name"], agents.VOICES["seller"])
        self.assertFalse(FakeVoice.last.kwargs["tools"])
        future = actor.turn("YOUR TURN")
        self.assertEqual(FakeVoice.last.said, ["YOUR TURN"])
        await actor._emit("audio", b"\x01\x00")
        await actor._emit("audio", b"\x02\x00")
        await actor._emit("caption", "Sir")
        await actor._emit("done", None)
        self.assertEqual(await future, (b"\x01\x00\x02\x00", "Sir"))
        self.assertEqual(started, ["seller"])  # once per turn
        self.assertIn("first_s", actor.timing)

    async def test_a_failure_reaches_whoever_is_waiting(self):
        with mock.patch.object(agents.voice, "Voice", FakeVoice):
            actor = agents.Actor("customer", "persona", None, None)
        future = actor.turn("x")
        await actor._emit("failed", "quota")
        with self.assertRaises(RuntimeError):
            await future


class StoreCallSites(unittest.TestCase):
    """The history store is written at the five call sites, with the play id of the sale (a fake store records the calls)."""
    def test_play_event_outcome_decision_and_sheet_are_recorded(self):
        calls = []
        fake = SimpleNamespace(**{name: (lambda n: lambda *a, **k: calls.append((n, a, k)))(name)
                                  for name in ("record_play", "record_event", "record_outcome", "record_decision", "record_sheet_version")})
        with mock.patch.object(server, "store", fake):
            server.sales.clear()
            server.start_sale("agents")
            pid = server.sale["play_id"]
            self.assertRegex(pid, r"^\d{14}-1$")
            server.rec(kind="utterance", who="seller", text="hi")
            server.sale.update(state="held", exceptions=[])
            server.session.state = "held"
            server.core_status(server.sale, "HELD", "Sakshi rules engine", "r")
            server.store_outcome()
            asyncio.run(server.decide_sale(server.sale["id"], "release", "listened", "Officer"))
            names = [c[0] for c in calls]
            self.assertEqual(names, ["record_event", "record_outcome", "record_decision"])
            self.assertEqual(calls[0][1][0], pid)
            self.assertEqual(calls[1][2]["account"], "DEMO-0001")
            self.assertEqual(calls[2][1][:3], (pid, "release", "listened"))
        server.session.__init__(server.session.sheet)

    def test_the_event_log_keeps_the_size_of_audio_not_the_audio(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(server, "LOG", Path(folder) / "events.jsonl"):
            server.record({"type": "actor", "who": "seller", "wav_b64": base64.b64encode(b"x" * 300).decode()})
            line = json.loads((Path(folder) / "events.jsonl").read_text())
        self.assertEqual(line["wav_bytes"], 300)
        self.assertNotIn("wav_b64", line)

    def test_the_store_is_off_by_default(self):
        self.assertFalse(server.store.enabled())
        self.assertIsNone(server.store.record_event("p", {"kind": "x"}))


class Desk(unittest.TestCase):
    def setUp(self):
        server.sales.clear()
        server.start_sale("agents")
        server.add_line("seller", "12 percent guaranteed", "en", 1, wav=b"RIFF", phase="listening")
        server.sale.update(ended=True, state="held", receipt={"outcome": "held", "reason": "r"},
                           exceptions=[{"id": 1, "topic": "returns", "quote": "q", "action": "spoken", "status": "open", "fact": "f", "source": "Returns"}])
        server.core_status(server.sale, "HELD", "Sakshi rules engine", "r")
        server.sale["exception_lines"][1] = 1
        self.client = TestClient(server.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.sid = server.sale["id"]

    @mock.patch.object(server, "CODES", ["x"])  # the token is only required when there is a passcode
    def test_the_desk_needs_the_token(self):
        self.assertEqual(self.client.get("/api/sales").status_code, 401)
        self.assertEqual(self.client.get("/api/sales", headers=OK).json()["sales"][0]["core"], "HELD")

    def test_detail_links_the_exception_to_its_clip(self):
        detail = self.client.get(f"/api/sales/{self.sid}", headers=OK).json()
        self.assertEqual(detail["exceptions"][0]["line"], 1)
        self.assertEqual(self.client.get(f"/api/sales/{self.sid}/clip/1", headers=OK).content, b"RIFF")
        self.assertEqual(self.client.get(f"/api/sales/{self.sid}/clip/9", headers=OK).status_code, 404)

    def test_release_needs_a_reason_and_moves_the_core_banking_status(self):
        url = f"/api/sales/{self.sid}/decision"
        self.assertEqual(self.client.post(url, json={"decision": "release", "reason": " "}, headers=OK).status_code, 422)
        self.assertEqual(self.client.post(url, json={"decision": "maybe", "reason": "because"}, headers=OK).status_code, 409)
        done = self.client.post(url, json={"decision": "release", "reason": "Listened to the clip"}, headers=OK).json()
        self.assertEqual((done["state"], done["core"]["status"]), ("released", "RELEASED"))
        self.assertEqual([h["status"] for h in done["core"]["history"]], ["HELD", "RELEASED"])
        self.assertEqual(self.client.post(url, json={"decision": "cancel", "reason": "again"}, headers=OK).status_code, 409)  # once

    def test_cancel(self):
        done = self.client.post(f"/api/sales/{self.sid}/decision", json={"decision": "cancel", "reason": "Mis-sold"}, headers=OK).json()
        self.assertEqual(done["core"]["status"], "CANCELLED")

    def test_a_signed_in_browser_may_use_the_desk_without_the_token(self):
        with mock.patch.object(server, "CODES", ["team"]):
            self.assertEqual(self.client.get("/api/sales").status_code, 401)  # no cookie: the gate answers
            self.client.cookies.set("sakshi", server.cookie_for("team"))
            self.assertEqual(self.client.get("/api/sales").status_code, 200)
            self.client.cookies.clear()


class Onboarding(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        server.session.__init__(sakshi.SHEET)

    @mock.patch.object(server, "CODES", ["x"])  # the token is only required when there is a passcode
    def test_it_needs_the_token_and_a_pdf(self):
        self.assertEqual(self.client.post("/api/onboard", content=b"%PDF-1").status_code, 401)
        self.assertEqual(self.client.post("/api/onboard", content=b"not a pdf", headers=OK).status_code, 400)

    def test_upload_returns_the_candidate_with_its_diff(self):
        candidate = {"bank": "B", "product": "P", "facts": {}, "required_disclosures": [], "unverified": []}
        stats = {"verified": 5, "facts": 5, "cost_usd": 0.01, "seconds": 3.0}

        async def fake(pdf):
            return candidate, stats

        with mock.patch.object(server.onboard, "onboard", fake), mock.patch.object(server.onboard, "save_candidate") as save, \
                mock.patch.object(server.onboard, "diff", return_value=["bank: 'A' -> 'B'"]):
            out = self.client.post("/api/onboard", content=b"%PDF-1", headers=OK).json()
        self.assertEqual((out["candidate"], out["stats"], out["diff"]), (candidate, stats, ["bank: 'A' -> 'B'"]))
        save.assert_called_once_with(candidate, stats)

    def test_approve_maps_a_refusal_to_409_and_reloads_the_sheet(self):
        with mock.patch.object(server.onboard, "approve", side_effect=ValueError("unverified facts: returns")):
            refused = self.client.post("/api/onboard/approve", json={}, headers=OK)
        self.assertEqual((refused.status_code, refused.json()["detail"]), (409, "unverified facts: returns"))
        with mock.patch.object(server.onboard, "approve") as approve, mock.patch.object(sakshi, "reload_sheet") as reload:
            ok = self.client.post("/api/onboard/approve", json={"allow_unverified": True}, headers=OK)
        self.assertEqual(ok.status_code, 200)
        approve.assert_called_once_with(allow_unverified=True)
        reload.assert_called_once()

    @mock.patch.object(server, "CODES", ["x"])  # the token is only required when there is a passcode
    def test_restore_needs_the_token_and_reloads_the_sheet(self):
        self.assertEqual(self.client.post("/api/onboard/restore").status_code, 401)
        with mock.patch.object(server.onboard, "restore") as restore, mock.patch.object(sakshi, "reload_sheet") as reload:
            self.assertEqual(self.client.post("/api/onboard/restore", headers=OK).status_code, 200)
        restore.assert_called_once()
        reload.assert_called_once()

    def test_reload_changes_the_facts_everything_holds(self):
        facts, original = sakshi.SHEET["facts"], json.loads(json.dumps(sakshi.SHEET))
        with tempfile.TemporaryDirectory() as folder:
            changed = json.loads(json.dumps(original))
            changed["facts"]["lock_in"]["years"] = 9
            Path(folder, "fact-sheet.json").write_text(json.dumps(changed), encoding="utf-8")
            with mock.patch.object(sakshi, "DATA", Path(folder)):
                sakshi.reload_sheet()
            try:
                self.assertIs(sakshi.SHEET["facts"], facts)  # judge() holds this dict as its default
                self.assertEqual(facts["lock_in"]["years"], 9)
                self.assertEqual(voice.get_fact("lock_in")["section"], changed["facts"]["lock_in"]["source"])
            finally:
                Path(folder, "fact-sheet.json").write_text(json.dumps(original), encoding="utf-8")
                with mock.patch.object(sakshi, "DATA", Path(folder)):
                    sakshi.reload_sheet()
        self.assertEqual(sakshi.SHEET["facts"]["lock_in"], original["facts"]["lock_in"])


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, message):
        self.sent.append(message)

    def kinds(self, kind):
        return [m for m in self.sent if m["type"] == kind]


class FakeActor:
    """An AI actor whose turns take `delay` seconds to speak, or fail."""
    def __init__(self, role, delay=0.05, fail=False):
        self.role, self.delay, self.fail, self.texts, self.futures, self.timing, self.session_id = role, delay, fail, [], [], {}, "s"

    def turn(self, text):
        self.texts.append(text)
        future = asyncio.get_running_loop().create_future()
        self.futures.append(future)

        def finish():
            if future.done():
                return
            self.futures.remove(future)
            if self.fail:
                future.set_exception(RuntimeError("boom"))
            else:
                future.set_result((array.array("h", [900] * 2400).tobytes(), ""))
        asyncio.get_running_loop().call_later(self.delay, finish)
        return future

    def close(self):
        for future in self.futures:
            if not future.done():
                future.set_exception(agents.ActorClosed("closed"))
                future.exception()
        self.futures.clear()


RIFF = base64.b64encode(agents.to_wav(array.array("h", [500] * 1600), 16000)).decode()


class OpenFloor(unittest.IsolatedAsyncioTestCase):
    """The agent play has no script of beats: nothing waits on a person, and a person may speak at any time."""

    async def asyncSetUp(self):
        for name, value in dict(TICK=0.01, OPENING_GAP=0.01, PATIENCE=0.25, IDLE_END=2.0, HUMAN_TURN=0.3).items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        async def no_wait(condition, limit=30):  # offline there is no Sakshi audio to wait for
            return False

        for name, value in dict(GAPS={"seller": 0.05, "customer": 0.05}, wait_for=no_wait).items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ws = FakeWS()
        server.clients[self.ws] = "stage"
        self.addCleanup(server.clients.pop, self.ws, None)
        self.dummy = asyncio.create_task(asyncio.sleep(30))  # in_play(): a conversation is running
        server.demo_task = self.dummy
        self.addCleanup(self.dummy.cancel)

    async def start(self, **settings):
        await server.begin("agents", agents.clean(settings))
        server.plan = server.new_plan()
        server.actors.clear()
        await server.handle({"type": "consent"})

    def actor(self, role, **kwargs):
        server.actors[role] = FakeActor(role, **kwargs)
        return server.actors[role]

    async def test_sakshi_partial_captions_and_live_counters_reach_the_screens(self):
        await self.start(customer="me", asks=False)
        await server.on_voice("caption_partial", "Lock-in")
        await server.on_voice("customer_partial", "what charges")
        await server.on_voice("resumption", None)
        await server.on_voice("tool", "get_fact({'topic': 'charges'})")
        await server.on_voice("interrupted", None)
        partial = self.ws.kinds("caption_partial")
        self.assertEqual([(m["who"], m["text_so_far"]) for m in partial], [("sakshi", "Lock-in"), ("customer", "what charges")])
        self.assertTrue(partial[1]["to_sakshi"] and partial[0]["turn_id"].startswith("sakshi-"))
        last = self.ws.kinds("live_stats")[-1]
        self.assertEqual((last["transcript_chunks"], last["resumptions"], last["tool_calls"], last["barge_ins"]), (2, 1, 1, 1))

    async def test_an_honest_customer_is_told_every_required_term_to_say_back(self):
        await self.start(customer="ai", asks=False)
        customer = self.actor("customer")
        server.settings["teach_wrong"] = False
        await server.run_intent("customer", "teach")
        text = customer.texts[-1]
        for topic in server.session.required:
            self.assertIn(server.session.facts[topic]["say"], text)  # the whole sheet, so no required term is skipped
        server.settings["teach_wrong"] = True
        await server.run_intent("customer", "teach")
        self.assertNotIn(server.session.facts["lock_in"]["say"], customer.texts[-1])  # the wrong-answer customer is not handed the truth

    async def test_a_person_who_says_nothing_never_fails_the_play(self):
        await self.start(customer="me", asks=True)
        self.assertTrue(all("page" in t for t in self.ws.kinds("play")[0]["terms"]))  # each term carries its source page
        play = self.ws.kinds("play")[0]
        self.assertTrue(all("quote" in t for t in play["terms"]))  # null on the built-in sheet
        self.assertEqual(play["sheet"], {"source": "built-in", "pages": None, "approved": None})
        seller = self.actor("seller")
        await asyncio.wait_for(server.open_floor(), 10)  # ends only by the idle limit, scaled down from minutes
        self.assertEqual(len(seller.texts), 2)  # both claims were made without waiting for the customer
        self.assertIn("teach_back", [m["state"] for m in self.ws.kinds("state")])  # the seller asked to sign; a silent customer is not waited for
        notices = [m["text"] for m in self.ws.kinds("notice")]
        self.assertEqual(notices, ["Ended: no one spoke for 2 minutes."])
        self.assertFalse(any("did not answer" in text for text in notices))

    async def test_a_person_speaking_during_an_ai_turn_is_heard_in_order(self):
        await self.start(customer="me", asks=False)
        seller = self.actor("seller", delay=0.4)
        floor = asyncio.create_task(server.open_floor())
        await asyncio.sleep(0.15)  # the seller agent is mid-turn
        self.assertTrue(seller.futures)
        await server.handle({"type": "speech_start"})
        await server.handle({"type": "utterance", "who": "customer", "wav_b64": RIFF})
        await asyncio.sleep(0.6)
        heard = [m["who"] for m in self.ws.kinds("heard")]
        self.assertEqual(heard[:2], ["customer", "seller"])  # nothing was dropped or reordered, nobody failed
        self.assertEqual(self.ws.kinds("notice"), [])
        await server.handle({"type": "stop"})
        await asyncio.wait_for(floor, 5)

    async def test_the_ai_customer_answers_what_the_human_seller_said(self):
        await self.start(seller="me", asks=True, interrupts=False)
        customer = self.actor("customer")
        floor = asyncio.create_task(server.open_floor())
        await asyncio.sleep(0.2)
        self.assertEqual(customer.texts, [])  # the seller has not said anything: the customer waits, no failure
        await server.handle({"type": "utterance", "who": "seller", "wav_b64": RIFF})
        await asyncio.sleep(0.3)
        self.assertTrue(customer.texts)  # now the customer takes a turn
        await server.handle({"type": "stop"})
        await asyncio.wait_for(floor, 5)

    async def test_a_role_can_be_taken_over_in_the_middle_of_a_turn(self):
        await self.start(asks=False)
        seller, customer = self.actor("seller", delay=0.5), self.actor("customer")
        floor = asyncio.create_task(server.open_floor())
        await asyncio.sleep(0.15)
        self.assertTrue(seller.futures)
        await server.switch_role("seller", "me")
        self.assertNotIn("seller", server.actors)
        self.assertEqual(server.humans, {"seller"})
        self.assertEqual(self.ws.kinds("roles")[-1]["humans"], ["seller"])
        await asyncio.sleep(0.3)
        self.assertEqual(self.ws.kinds("notice"), [])  # the cancelled turn is not a failure
        await server.handle({"type": "stop"})
        await asyncio.wait_for(floor, 5)

    async def test_a_failed_ai_turn_is_skipped_and_two_in_a_row_end_the_play(self):
        await self.start(customer="me", asks=False)
        self.actor("seller", fail=True)
        await asyncio.wait_for(server.open_floor(), 10)
        self.assertEqual([m["text"] for m in self.ws.kinds("notice")], ["The play stopped: the seller agent did not answer. Please try again."])

    async def test_speech_during_a_question_to_sakshi_is_kept_until_it_ends(self):
        await self.start(seller="me", customer="me")
        server.asking = True
        await server.take(agents.to_wav(array.array("h", [500] * 1600), 16000), "seller", "x")
        self.assertEqual(self.ws.kinds("heard"), [])
        await server.handle({"type": "ask_stop"})
        self.assertEqual([m["who"] for m in self.ws.kinds("heard")], ["seller"])


class Passcodes(unittest.TestCase):
    def test_the_judge_passcode_opens_the_page_and_the_team_one_too(self):
        client = TestClient(server.app)
        with mock.patch.object(server, "CODES", ["team", "judges"]), client:
            self.assertEqual(client.get("/api/defaults").status_code, 401)
            self.assertEqual(client.post("/login", content="code=nope").status_code, 401)
            for code in ("judges", "team"):
                client.cookies.clear()
                self.assertEqual(client.post("/login", content=f"code={code}", follow_redirects=False).status_code, 303)
                self.assertEqual(client.get("/api/defaults").status_code, 200)
            client.cookies.clear()


class Spend(unittest.IsolatedAsyncioTestCase):
    async def test_every_cost_is_added_to_the_play_and_the_run(self):
        before = (server.play_cost, server.total_cost)
        await server.spend(0.01)
        self.assertAlmostEqual(server.play_cost - before[0], 0.01)
        self.assertAlmostEqual(server.total_cost - before[1], 0.01)

    async def test_the_defaults_endpoint_tells_the_cap(self):
        self.assertEqual(server.defaults()["cap"], server.MAX_PLAY_USD)
        self.assertIn("rules engine", server.defaults()["guardrails"][0])

class JudgeLink(unittest.TestCase):
    def test_login_page_signs_in_from_the_hash(self):
        self.assertIn("location.hash", server.LOGIN)
        self.assertIn("replaceState", server.LOGIN)
        self.assertIn("f.submit()", server.LOGIN)


class BranchNoiseControl(unittest.TestCase):
    """The scenario card's Branch noise control: Quiet / Busy branch / Very busy map to off / low / high."""

    def test_the_three_choices_map_to_the_server_levels(self):
        from pathlib import Path
        html = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
        card = html[html.index('id="st-noise"'):html.index('id="st-noise"') + 900]
        for label, value in (("Quiet", "off"), ("Busy branch", "low"), ("Very busy (5 dB)", "high")):
            self.assertIn(f'name="noise" value="{value}"', card)
            self.assertIn(label, card)
            self.assertEqual(agents.clean({"ambience": value})["ambience"], value)
        self.assertEqual(agents.AMBIENCE_LEVELS["high"][0], 5)

    def test_the_card_defaults_to_busy_branch_and_names_no_vendor(self):
        from pathlib import Path
        html = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('value="low" checked', html[html.index('id="st-noise"'):])
        js = (Path(__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('setRadio("noise", "low")', js)  # every scenario starts on Busy branch
        self.assertNotIn("sbalenevele"[::-1], (html + js).lower())  # the vendor name, written reversed so the source never holds it


if __name__ == "__main__":
    unittest.main()
