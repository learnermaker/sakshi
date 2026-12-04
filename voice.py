"""Sakshi's voice: a Gemini Live agent run with the Agent Development Kit. It speaks only when told to or asked."""
import asyncio
import logging
import os
import time

from google.adk.agents import Agent
from google.adk.agents.live_request_queue import LiveRequestQueue
from google.adk.agents.run_config import RunConfig
from google.adk.runners import InMemoryRunner
from google.adk.tools import FunctionTool
from google.genai import types

import sakshi
from google.adk.models.google_llm import Gemini

MODEL = os.environ.get("VOICE_MODEL", "gemini-3.8-live")
LANGUAGE = {"ta": "Tamil mixed with English", "ml": "Malayalam mixed with English",
            "hi": "Hindi mixed with English", "en": "simple English"}
INSTRUCTION = """You are Sakshi, a calm, polite witness at a bank desk, protecting the customer of a fictional bank.
- A text message starting "SPEAK in <language>." is an instruction from the application. Say the statement that
  follows to the customer in that language. Keep every number exactly. Add nothing and accuse nobody.
  Say only the words of that statement: never add another term, answer or reminder, even one you know from earlier in
  the conversation. When the statement asks the customer something, stop after asking and wait for their answer.
- When the customer asks a question aloud, call get_fact and answer only from what it returns, briefly, in the
  customer's language, naming the fact sheet section and page (as get_fact returns them). If it has no fact, say you cannot verify that, ask them to
  get it in writing and ask the seller to show it in the product document.
- Never say a sale is approved or refused. Never give financial advice. Call get_fact at most twice per question."""


# Shorter prompt for the cost test (step 5). Not the default until a run shows it behaves the same.
SHORT_INSTRUCTION = """You are Sakshi, a polite witness at a bank desk.
- "SPEAK in <language>. Statement: <statement>": say the statement in that language, numbers exact, nothing added.
- If the customer asks a question, call get_fact and answer only from it, briefly, in their language, naming the section.
  No fact: say you cannot verify it.
- Never approve or refuse a sale or give advice."""


LIVE_PRICE = {("in", "TEXT"): 0.75, ("in", "AUDIO"): 3.00, ("out", "TEXT"): 4.50, ("out", "AUDIO"): 12.00}  # US$ per million


def cost(usage):
    """US$ of one Live turn from its usage_metadata, by modality (text and audio are priced apart)."""
    total = 0.0
    for direction, details in (("in", usage.prompt_tokens_details), ("out", usage.candidates_tokens_details)):
        for item in details or []:
            name = getattr(item.modality, "name", str(item.modality)).upper()
            total += (item.token_count or 0) * LIVE_PRICE[(direction, name if name == "AUDIO" else "TEXT")] / 1e6
    return total


def get_fact(topic: str) -> dict:
    """The official term of the product. topic: returns, lock_in, withdrawal, charges or bundling."""
    fact = sakshi.SHEET["facts"].get(str(topic))
    if not fact:
        return {"status": "error", "retryable": False, "message": "No such term. Say you cannot verify it, and ask the seller to show it in the product document."}
    return {"status": "ok", "retryable": False, "message": fact["say"], "section": fact["source"],
            "page": fact.get("evidence", {}).get("page")}


_model = None


def shared_model():
    """One model object for every agent: ADK keeps its API clients per model object and per loop, and building a client
    (credentials, TLS context) blocks the event loop for seconds on Windows, so each session must not build its own."""
    global _model
    _model = _model or Gemini(model=MODEL)
    return _model


def warm_clients():
    """Build the shared clients now (at server start) instead of inside the first play."""
    try:
        model = shared_model()
        for client in (model.api_client, model._live_api_client):
            client._api_client._access_token()  # loads the credentials and a first token
    except Exception as error:  # harmless: the first play then pays for it
        logging.warning("client warm-up failed: %s", type(error).__name__)


def build_agent(instruction=INSTRUCTION, name="sakshi", tools=True):
    if not tools:
        return Agent(name=name, model=shared_model(), instruction=instruction)
    tool = FunctionTool(get_fact)
    tool.behavior = types.Behavior.BLOCKING  # the answer needs the fact first
    return Agent(name=name, model=shared_model(), instruction=instruction, tools=[tool])


class Voice:
    """One Live session. emit(kind, value) is awaited for audio, captions, tool calls, usage and failures.
    compress and instruction are switches for the cost test; the defaults are what the server uses."""

    def __init__(self, emit, compress=True, instruction=INSTRUCTION, name="sakshi", voice_name=None, tools=True):
        self.emit, self.compress, self.instruction = emit, compress, instruction
        self.marks = {"start": time.monotonic()}  # for the timing log
        self.name, self.voice_name, self.tools = name, voice_name, tools  # an actor agent has its own name, voice and no tools
        self.session_id = None
        self.queue = self.task = None
        self.waiting, self.speaking = [], False
        self.usage = None  # the latest usage_metadata of the turn in progress
        self.partial = {"caption": "", "customer": ""}  # transcription so far, per direction, for the *_partial events

    async def start(self):
        runner = InMemoryRunner(agent=build_agent(self.instruction, self.name, self.tools), app_name=self.name)
        session = await runner.session_service.create_session(app_name=self.name, user_id="demo")
        self.session_id = session.id
        self.queue = LiveRequestQueue()
        speech = types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice_name))) if self.voice_name else None
        config = RunConfig(
            response_modalities=["AUDIO"], speech_config=speech,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            session_resumption=types.SessionResumptionConfig(),
            context_window_compression=(types.ContextWindowCompressionConfig(sliding_window=types.SlidingWindow())
                                        if self.compress is True else self.compress or None))  # or a ready config
        events = runner.run_live(user_id="demo", session_id=session.id, live_request_queue=self.queue,
                                 run_config=config)
        self.task = asyncio.create_task(self._listen(events))
        self.marks = {"start": time.monotonic()}
        
    def say(self, text, language="en", sample=()):
        manner = ("Speak colloquially, the way these speakers do, keeping English product words as they use them. "
                  "Their last lines, for the style only: " + " / ".join(sample) + ". ") if sample and language != "en" else ""
        if language != "en":  # the words of the apology are the model's, in the conversation's language
            manner += "If the statement begins with an apology for interrupting, say a short, polite, colloquial one in that language instead of translating it word for word. State the fact neutrally: do not add words that minimise or stress it. Never say: English \"only, just, definitely\"; Tamil \"mattum, thaan, dhaan\"; Malayalam \"maathram\"; Hindi \"sirf, bas\". Keep the sentence mostly in that language, with English only for product terms and numbers. "
        self.waiting.append(f"SPEAK in {LANGUAGE.get(language, LANGUAGE['en'])}. {manner}Statement: {text}")
        self._next()

    def say_text(self, text):
        """A plain text turn (an actor agent is told what happened and speaks as its persona)."""
        self.waiting.append(text)
        self._next()

    def send_audio(self, pcm):
        if self.queue:
            self.queue.send_realtime(types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))

    def close(self):
        if self.queue:
            self.queue.close()
        if self.task:
            self.task.cancel()
        self.queue, self.waiting, self.speaking = None, [], False

    def _next(self):
        # One instruction at a time: a second text turn would cut off the first.
        if self.queue and self.waiting and not self.speaking:
            self.speaking = True
            self._mark("text_sent")
            self.queue.send_content(types.Content(role="user", parts=[types.Part(text=self.waiting.pop(0))]))

    async def _listen(self, events):
        try:
            async for event in events:
                await self.handle(event)
            await self.emit("failed", "the voice session ended")
        except asyncio.CancelledError:
            raise
        except Exception as error:  # any SDK or network fault must reach the screen, not vanish in a task
            logging.exception("voice session failed")
            await self.emit("failed", type(error).__name__)
        self.queue = None

    def _mark(self, name):
        if name not in self.marks:
            self.marks[name] = time.monotonic()
            logging.info("timing %s %s +%.1fs", self.name, name, self.marks[name] - self.marks["start"])

    async def handle(self, event):
        self._mark("first_event")
        if event.error_code:
            await self.emit("failed", str(event.error_code))
        if getattr(event, "usage_metadata", None):
            self.usage = event.usage_metadata  # reported with the messages; the last one before turn_complete is kept
        update = getattr(event, "live_session_resumption_update", None)
        if update and getattr(update, "new_handle", None):
            await self.emit("resumption", None)  # the server gave a fresh handle: the session can be resumed from here
        if getattr(event, "go_away", None):
            await self.emit("go_away", None)
        if event.interrupted:
            await self.emit("interrupted", None)
        for part in (event.content.parts if event.content and event.content.parts else []):
            if part.inline_data and part.inline_data.data:
                self._mark("first_audio")
                await self.emit("audio", part.inline_data.data)
            if part.function_call:
                await self.emit("tool", f"{part.function_call.name}({part.function_call.args})")
        for kind, heard in (("caption", event.output_transcription), ("customer", event.input_transcription)):
            if not heard:
                continue
            if heard.text and not heard.finished:  # a chunk of the transcription: the screen shows it as it arrives
                self.partial[kind] += heard.text
                await self.emit(kind + "_partial", self.partial[kind])
            if heard.finished:
                self.partial[kind] = ""
                if heard.text:
                    await self.emit(kind, heard.text)
        if event.turn_complete or event.interrupted:
            if self.usage:
                await self.emit("usage", self.usage)
                self.usage = None
            self.speaking = False
            await self.emit("done", None)
            self._next()
