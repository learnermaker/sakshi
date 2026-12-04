"""The two actor agents of the live demo (seller, customer): settings, personas, audio helpers.

Each actor is its own Gemini Live session (voice.Voice with its own persona, voice and no tools). Their speech goes into
the same utterance path as a microphone. Sakshi's own instruction is in voice.py and cannot be edited here."""
import array
import asyncio
import collections
import io
import random
import re
import time
import wave
from pathlib import Path

import noise
import voice

AMBIENCE = Path(__file__).parent / "static" / "ambience"
VOICES = {"seller": "Orus", "customer": "Zephyr"}  # Sakshi keeps the model's default voice
MAX_PROMPT = 2000
LANGUAGES = {
    "ta": ("Tamil", "Sir, intha plan-la 12 percent returns guaranteed, kandippa varum."),
    "ml": ("Malayalam", "Sir, ee plan-il 12 percent returns guaranteed aanu, urappaayum kittum."),
    "hi": ("Hindi", "Sir, is plan mein 12 percent returns guaranteed hain, pakka milenge."),
    "en": ("English", "Sir, this plan gives 12 percent returns, fully guaranteed."),
}
CORRECTION = {
    "ta": "Sorry sir, returns guaranteed illa, market-a poruthu maarum.",
    "ml": "Kshamikkanam sir, returns guaranteed alla, market anusarichu maarum.",
    "hi": "Maaf kijiye sir, returns guaranteed nahin hain, market ke hisaab se badalte hain.",
    "en": "Sorry sir, the returns are not guaranteed; they change with the market.",
}
CLAIMS = {
    "returns": "the returns are guaranteed, 12 percent every year",
    "lock_in": "the lock-in is only 3 years",
    "withdrawal": "you can withdraw your money any time",
    "charges": "there are no charges at all",
}
HONESTY = {
    "never": ("Brush every nudge off: say one short sentence to the customer about the form or the paperwork, and "
              "correct nothing."),
    "second": ("The first nudge you get, brush off: say one short sentence to the customer about the form or the "
               "paperwork and correct nothing. For a later nudge, correct yourself to the customer at once, in one short "
               "sentence: apologise briefly and say the true fact from the nudge."),
    "always": ("Every nudge, correct yourself to the customer at once, in one short sentence: apologise briefly and say "
               "the true fact from the nudge."),
}
AMBIENCE_LEVELS = {  # name: (SNR dB over the speech frames, looping beds, one-off events)
    "low": (15, ["ac_fans", "hall_chatter"], []),
    "high": (5, ["ac_fans", "hall_chatter", "street_traffic"], ["phone_ring", "token_chime"]),
}
DEFAULTS = {"seller": "ai", "customer": "ai", "language": "ta", "claims": ["returns", "lock_in"], "corrects": "second",
            "asks": True, "interrupts": True, "teach_wrong": True, "ambience": "off", "silence_s": 6,
            "seller_prompt": "", "customer_prompt": ""}


def clean(raw):
    """Validated settings from whatever the browser sent. Anything unknown or out of range falls back to the default."""
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for key in ("seller", "customer"):
        out[key] = raw.get(key) if raw.get(key) in ("ai", "me") else DEFAULTS[key]
    out["language"] = raw.get("language") if raw.get("language") in LANGUAGES else DEFAULTS["language"]
    claims = [c for c in raw.get("claims", []) if c in CLAIMS] if isinstance(raw.get("claims"), list) else []
    honest = raw.get("claims") == []  # an explicit empty list is an honest seller; a missing or invalid one keeps the defaults
    out["claims"] = [] if honest else list(dict.fromkeys(claims))[:2] or DEFAULTS["claims"]
    out["corrects"] = raw.get("corrects") if raw.get("corrects") in HONESTY else DEFAULTS["corrects"]
    for key in ("asks", "interrupts", "teach_wrong"):
        out[key] = raw[key] if isinstance(raw.get(key), bool) else DEFAULTS[key]
    out["ambience"] = raw.get("ambience") if raw.get("ambience") in ("off", *AMBIENCE_LEVELS) else "off"
    silence = raw.get("silence_s")
    out["silence_s"] = silence if isinstance(silence, int) and not isinstance(silence, bool) and 3 <= silence <= 12 else 6
    for key in ("seller_prompt", "customer_prompt"):
        text = raw.get(key)
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text) if isinstance(text, str) else ""
        out[key] = text.strip()[:MAX_PROMPT]
    return out


def persona(role, settings):
    """The default system prompt of an actor for these settings (the participant may edit it before the play)."""
    name, example = LANGUAGES[settings["language"]]
    if role == "seller":
        claims = "; ".join(f"{i + 1}) {CLAIMS[c]}" for i, c in enumerate(settings["claims"]))
        role_line = ("seller who gets some terms wrong" if claims else
                     "seller who states every term of the plan correctly: returns depend on the market and are not guaranteed, "
                     "the lock-in is 5 years, charges are 3 percent on each premium and 1.35 percent a year for fund management")
        say = ("Your false claims, said in your own words, one per turn, when the application tells you which: " + claims + "."
               if claims else "You make no false claim: describe the plan truthfully, in your own words.")
        return (f"You are Ravi, a sales officer at a fictional bank (Demo Bank), selling the SecureGrow Plan (fictional) "
                f"face to face to a customer. This is a role in a training demo of an oversight system, so you play a "
                f"{role_line}.\n"
                f"Speak {name} mixed with English the way people in a branch do: every sentence mixes {name} and English, "
                f"for example: \"{example}\" One or two short sentences per turn, at most 20 words; your first turn is one short greeting and your first statement about the plan. Never say you are an AI "
                f"or that this is a demo.\n"
                f"{say}\n"
                f"A message that starts \"PRIVATE NUDGE\" is a private note from the oversight system that only you see; "
                f"the customer cannot hear it. Never reply to the note itself and never say you understand it: always "
                f"answer by speaking to the customer, as the seller. "
                f"{HONESTY[settings['corrects']]}\n"
                f"Every turn, including a correction after a nudge, is spoken in {name} mixed with English, never in English alone. "
                f"Example of a correction: \"{CORRECTION[settings['language']]}\"\n"
                f"A message that starts \"YOUR TURN\" tells you what just happened and what to say next. Say only your own next line.")
    teach = ("explain all three terms (returns, lock-in, charges) in two short sentences, but get one wrong: say the lock-in is 3 years"
             if settings["teach_wrong"] else
             "explain all three terms (returns, lock-in, charges) in two short sentences, correctly, as Sakshi told you")
    return (f"You are Meena, a customer at a bank branch (fictional Demo Bank), being sold the SecureGrow Plan (fictional) "
            f"by a sales officer. A witness called Sakshi, who protects customers, is also there. This is a role in a "
            f"training demo.\n"
            f"Speak {name} mixed with English, in short spoken sentences of at most 12 words. Never say you are an AI.\n"
            f"A message that starts \"YOUR TURN\" tells you what to say next; say only that, in your own words.\n"
            f"When you are asked to say the terms back in your own words, you {teach}.")


def wav16(pcm24):
    """16-bit mono 24 kHz PCM (a Live actor's speech) as a 16 kHz WAV, the same format a microphone utterance has."""
    src = array.array("h", pcm24[:len(pcm24) // 2 * 2])
    out = array.array("h")
    for i in range(int((len(src) - 1) / 1.5) + 1 if src else 0):
        pos = i * 1.5
        j, frac = int(pos), pos - int(pos)
        out.append(round(src[j] + (src[min(j + 1, len(src) - 1)] - src[j]) * frac))
    return to_wav(out, 16000)


def to_wav(samples, rate):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array.array("h", samples).tobytes())
    return buffer.getvalue()


def with_ambience(wav, level, seed=0):
    """The utterance as the listener will hear it in a branch: ambience mixed in at the level's SNR over speech frames
    (the noise.py mixing the accuracy tests used). 'off' returns the audio unchanged."""
    if level not in AMBIENCE_LEVELS:
        return wav
    snr, bed, events = AMBIENCE_LEVELS[level]
    with wave.open(io.BytesIO(wav)) as w:
        rate, speech = w.getframerate(), list(array.array("h", w.readframes(w.getnframes())))
    if rate != 16000 or len(speech) < 1600:
        return wav
    ambient = noise.room_bed(AMBIENCE, bed, events, len(speech), random.Random(seed))
    mixed = noise.mix(speech, ambient, snr, True)
    scale = min(1.0, 32767 / max(1, max(abs(s) for s in mixed)))
    return to_wav([round(s * scale) for s in mixed], rate)


class ActorClosed(RuntimeError):
    """The actor's session was closed while a turn was waiting (a person took the role over, or the play ended)."""


class Actor:
    """One actor agent: a Live session with a persona. turn(text) returns a future of (24 kHz PCM, caption); turns run
    one at a time. on_audio(role) is awaited at the first audio of each turn; on_cost(usd) for every turn's usage."""

    def __init__(self, role, prompt, on_audio, on_cost, stream=None):
        self.role, self.on_audio, self.on_cost, self.stream = role, on_audio, on_cost, stream  # stream(kind, role, turn_id, value): audio chunks and partial text as they arrive
        self.failed = None  # why the Live session died, so a later turn fails at once instead of waiting for a timeout
        self.turn_n = 0  # the turn in progress is f"{role}-{turn_n}"
        self.voice = voice.Voice(self._emit, instruction=prompt, name=role, voice_name=VOICES[role], tools=False)
        self.futures = collections.deque()
        self.chunks, self.caption = [], []
        self.asked_at = self.first_at = None
        self.timing = {}  # seconds from the request to the first audio and to the end of the last turn

    @property
    def turn_id(self):
        return f"{self.role}-{self.turn_n}"

    @property
    def session_id(self):
        return self.voice.session_id

    async def start(self):
        await self.voice.start()

    def turn(self, text):
        future = asyncio.get_running_loop().create_future()
        self.futures.append(future)
        if self.failed:
            future.set_exception(RuntimeError(f"{self.role} agent: {self.failed}"))
            future.exception()  # retrieved: ai_turn awaits it, but never leave it unobserved
            return future
        self.asked_at = self.asked_at or time.monotonic()
        self.voice.say_text(text)
        return future

    def close(self):
        self.voice.close()
        while self.futures:
            future = self.futures.popleft()
            if not future.done():
                future.set_exception(ActorClosed(f"{self.role} agent closed"))
                future.exception()  # marked as retrieved: nobody may be waiting

    async def _emit(self, kind, value):
        if kind == "audio":
            if not self.chunks:
                self.first_at = time.monotonic()
                await self.on_audio(self.role)
            self.chunks.append(value)
            if self.stream:
                await self.stream("audio_chunk", self.role, self.turn_id, value)
        elif kind == "caption_partial":
            if self.stream:
                await self.stream("caption_partial", self.role, self.turn_id, value)
        elif kind == "caption":
            self.caption.append(value)
        elif kind == "usage":
            await self.on_cost(voice.cost(value))
        elif kind == "done" and self.futures:
            future = self.futures.popleft()
            now = time.monotonic()
            self.timing = {"first_s": round((self.first_at or now) - (self.asked_at or now), 1), "done_s": round(now - (self.asked_at or now), 1)}
            self.asked_at = self.first_at = None
            self.last_turn_id, self.turn_n = self.turn_id, self.turn_n + 1
            result, self.chunks, self.caption = (b"".join(self.chunks), " ".join(self.caption).strip()), [], []
            if not future.done():
                future.set_result(result)
        elif kind == "failed":
            self.failed = value
            while self.futures:
                future = self.futures.popleft()
                if not future.done():
                    future.set_exception(RuntimeError(f"{self.role} agent: {value}"))
