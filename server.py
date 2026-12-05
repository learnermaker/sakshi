"""Web server: one conversation, four views, the compliance decision.

With a Google key (or enterprise settings) Gemini analyses the speech and Sakshi speaks; without, offline mode."""
import asyncio
import base64
import hmac
import json
import logging
import os
import secrets
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import Body, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from opentelemetry import context as otel_context
from opentelemetry import trace as otel_trace

import a2a_agent
import agents
import deskchat
import listener
import mcp_server
import modelarmor
import onboard
import sakshi
import service
import store
import tracing
import voice

HERE = Path(__file__).parent
LOG = HERE / "runtime" / "events.jsonl"
SILENCE_SECONDS = 6  # the default; a play can set 3 to 12
MAX_PLAY_USD = float(os.environ.get("MAX_PLAY_USD", "0.50"))  # a play stops here
LISTEN_TIMEOUT = 15
MAX_MESSAGE = 1_500_000  # about 30 s of 16 kHz mono WAV as base64
MAX_UTTERANCES = 300     # per conversation, to bound spend
MAX_DEMOS = int(os.environ.get("MAX_DEMOS", "200"))  # plays of the demo conversation per server run, to bound spend
# Judge mode: synthetic actor clips through the same path as the microphone. (clip, who, then)
DEMO = [("F1", "seller", "wait_silence"),                                  # false claim, not corrected: Sakshi speaks up
        ("@ask", None, None),                                              # customer asks, then interrupts the answer
        ("F7", "seller", "wait_tasks"), ("T1", "seller", "wait_tasks"),    # second false claim, the seller corrects himself
        ("@sign", None, "wait_silence"),
        ("DC1", "customer", "wait_tasks"), ("DC2", "customer", "wait_tasks"), ("DC3", "customer", "wait_tasks"),
        ("DC4", "customer", "wait_tasks"), ("DC5", "customer", "wait_tasks")]  # the customer teaches the terms back
ACTIVE = ("listening", "nudged", "teach_back")
CASES = {c["id"]: c for c in json.loads((sakshi.DATA / "claim-cases.json").read_text(encoding="utf-8"))["cases"]}
LIVE = os.environ.get("SAKSHI_OFFLINE") != "1" and bool(
    os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    or os.environ.get("GOOGLE_GENAI_USE_ENTERPRISE", "").upper() == "TRUE")
PASSCODE = os.environ.get("APP_PASSCODE", "")
JUDGE_PASSCODE = os.environ.get("JUDGE_PASSCODE", "")  # a second passcode for the judges, so it can be changed without touching ours
if os.environ.get("K_SERVICE") and not (PASSCODE and os.environ.get("CONSOLE_TOKEN")):
    raise SystemExit("Set APP_PASSCODE and CONSOLE_TOKEN before running on Cloud Run")
TOKEN = os.environ.get("CONSOLE_TOKEN") or secrets.token_urlsafe(12)
if not os.environ.get("CONSOLE_TOKEN"):
    print(f"Compliance console token for this run: {TOKEN}")
LOGIN = ('<!doctype html><meta name="viewport" content="width=device-width"><title>Sakshi</title>'
         '<form method="post" action="/login"><label>Passcode <input name="code" type="password" required></label> '
         '<button>Enter</button></form>'
         # a link ending #code=... signs in at once; the part after # never leaves the browser
         '<script>var c=new URLSearchParams(location.hash.slice(1)).get("code");if(c){history.replaceState(null,"",location.pathname);'
         'var f=document.forms[0];f.code.value=c;f.submit()}</script>')

app = FastAPI()


tracing.setup()
BOOT = time.strftime("%Y%m%d%H%M%S")  # makes play ids unique across deployments (the sale counter restarts at 1)


def rec(**event):
    """One history event of this play, fire-and-forget (the store is off unless SAKSHI_STORE=firestore)."""
    if sale is not None and sale.get("play_id"):
        store.record_event(sale["play_id"], event)


def store_outcome():
    if sale is not None and sale.get("play_id"):
        store.record_outcome(sale["play_id"], session.state, session.receipt(), summary or "", server_id=sale["id"],
                             account=(sale["core"] or {}).get("account"), exceptions=sale["exceptions"], trail=sale["trail"])
speak_span = nudge_ctx = None  # the open Sakshi-speaks span; the context of the utterance that last nudged


@app.on_event("startup")
async def _warm():
    if LIVE:  # building the Live clients blocks the loop for seconds; do it here, not in the first play
        voice.warm_clients()


def watch_reason(now, started, last_active, gone_since):
    """Why a conversation in progress must end now, or None. Independent of the floor loop, which a stuck voice turn can stall."""
    if now - started > MAX_PLAY_S:
        return f"Ended: a play lasts at most {int(MAX_PLAY_S // 60)} minutes."
    if gone_since is not None and now - gone_since > GONE_S:
        return "Ended: the screen was closed."
    if now - max(started, last_active) > IDLE_END:
        return "Ended: no one spoke for 2 minutes."
    return None


async def watchdog():
    gone = None
    while True:
        await asyncio.sleep(5)
        now = time.monotonic()
        if session.state not in ACTIVE:
            gone = None
            continue
        gone = None if clients else (gone or now)
        if speaker and speaker.speaking and now - max(started_at, activity) > 45:  # a voice turn that never ended
            logging.warning("voice turn never ended; freeing the floor")
            speaker.speaking = False
            speaker._next()
        reason = watch_reason(now, started_at, activity, gone)
        if reason:
            await abort(reason, "cap" if "at most" in reason else "no_screen" if "screen" in reason else "idle")


@app.on_event("startup")
async def _watch():
    app.state.watchdog = asyncio.create_task(watchdog())


@app.on_event("shutdown")
async def _unwatch():
    app.state.watchdog.cancel()


class Fresh(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"  # small files; never serve a stale script
        return response


app.mount("/static", Fresh(directory=HERE / "static"), name="static")
# ponytail: one in-memory conversation per server; move to Firestore keyed by session to run several.
session = sakshi.Session()
session.reteach = os.environ.get("LIVE_TEACHBACK", "1") == "1"  # Sakshi re-explains a missed teach-back term once (sakshi.Session defaults to off)
clients = {}  # websocket -> view
timer = speaker = spoke_since = None
spoke_after = "speech"
audio_n = done_audio = 0  # voice audio chunks so far, and the count when the last voice turn ended
interrupted_n = None      # the count when Live last reported an interruption
lock = asyncio.Lock()  # analyses and signing happen in the order the speech arrived
tasks = set()
epoch = utterances = 0  # epoch changes when consent starts or ends, so late results are dropped
heard = []  # (language, transcript) of every utterance this conversation
asking = False
demos, demo_task = 0, None
settings = agents.clean({})   # of the play in progress (or the last one)
play_mode = "idle"            # idle, agents (live actors) or replay (recorded clips)
actors = {}                   # role -> agents.Actor while an agent play runs
humans = set()                # roles played by the participant
play_cost = total_cost = 0.0  # US$ of this play, and of the server run
line_no = 0                   # numbers the spoken lines so a subtitle finds its line
said, asked = [], []          # Sakshi's spoken words, and the customer's questions to her, this play
sales, sale = [], None        # the compliance records (newest last), and the current one
MAX_SALES = 30
summary = None  # the closing note of the finished conversation, or None (then the plain receipt stands)


def record(message):
    # base64 audio goes to the screens only; the log keeps its decoded size
    logged = {(k[:-4] + "_bytes" if k.endswith("_b64") else k): (len(v) * 3 // 4 if k.endswith("_b64") and isinstance(v, str) else v)
              for k, v in message.items()}
    line = json.dumps({"at": datetime.now(timezone.utc).isoformat(), **logged}, ensure_ascii=False)
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("a", encoding="utf-8") as log:
        log.write(line + "\n")
    if os.environ.get("K_SERVICE"):
        print(line, flush=True)  # Cloud Logging picks up stdout


TRAIL = {"state": lambda m: f"State: {m['state']}", "nudge": lambda m: f"Seller privately nudged about {str(m['topic']).replace('_', '-')}",
         "corrected": lambda m: f"Seller corrected {str(m['topic']).replace('_', '-')}; Sakshi stayed silent",
         "speak": lambda m: f"Sakshi spoke up: {m['text']}",
         "claim": lambda m: f"Claim {m['verdict']}: {str(m['topic']).replace('_', '-')}, “{m['quote']}”",
         "exception": lambda m: f"Exception {m['id']}: {m['action']} ({str(m['topic']).replace('_', '-')})",
         "receipt": lambda m: f"Sale ended: {m['receipt']['outcome']}. {m['receipt']['reason']}"}


def trail(message):
    if sale is not None and message["type"] in TRAIL:
        sale["trail"].append({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "text": TRAIL[message["type"]](message)})


async def publish(messages):
    for message in messages:
        views = message.pop("to")
        if message["type"] != "audio":
            record(message)
            trail(message)
        for ws, view in list(clients.items()):
            if view in views:
                try:
                    await ws.send_json(message)
                except (RuntimeError, WebSocketDisconnect):
                    clients.pop(ws, None)


async def tell(views, kind, **fields):
    await publish([{"to": views, "type": kind, **fields}])


def in_play():
    return bool(demo_task and not demo_task.done())


async def spend(usd):
    """Every model cost of the play goes through here: shown on the stage, and the play stops at the cap."""
    global play_cost, total_cost
    play_cost, total_cost = play_cost + usd, total_cost + usd
    await tell(("stage",), "cost", usd=usd)
    rec(kind="cost", cost_usd=usd)
    if play_cost > MAX_PLAY_USD and in_play() and session.state in ACTIVE:
        spawn(abort(f"This play reached its cost limit of US${MAX_PLAY_USD:.2f}, so it was stopped.", "cost_limit"))


async def abort(text, why="stopped"):
    global stop_why
    stop_why = why  # the sale record says why it ended: idle, no_screen, cap, cost_limit, agent_failed
    await handle({"type": "stop"})
    await tell(sakshi.EVERYONE, "notice", text=text)


def next_line():
    global line_no
    line_no += 1
    return line_no


async def gloss(at_epoch, line, text, language):
    """English subtitle for one spoken line. Runs beside the pipeline: a failure or a delay costs only the subtitle."""
    if language == "en" or not text:
        return
    try:
        result = await asyncio.wait_for(listener.translate(text), LISTEN_TIMEOUT)
    except Exception:
        logging.warning("subtitle not written", exc_info=True)
        return
    if at_epoch == epoch:
        await tell(("stage", "compliance"), "gloss", line=line, text=result["english"])
        await spend(listener.cost(result["tokens"]))
        if sale is not None:
            for entry in sale["lines"]:
                if entry["id"] == line:
                    entry["gloss"] = result["english"]


async def respond(messages, since=None):
    """Publish what the session decided, and give Sakshi's voice anything it has to say."""
    global spoke_since, spoke_after
    texts = [m["text"] for m in messages if m["type"] == "speak"]
    for message in messages:  # which spoken line each exception is about, so the officer can listen to it
        if message["type"] == "exception" and sale is not None:
            sale["exception_lines"][message["id"]] = (sale["claim_line"].get(message["topic"]) if message["action"] == "spoken"
                                                      else sale["current_line"])
    for message in messages:
        if message["type"] == "speak":
            message["voiced"] = speaker is not None
    await publish(messages)
    for m in messages:
        if m["type"] == "claim":
            rec(kind="claim", who="seller", text=m["quote"], topic=m["topic"], verdict=m["verdict"])
        elif m["type"] == "nudge":
            rec(kind="nudge", who="sakshi", text=m["fact"], topic=m["topic"], quote=m["quote"])
        elif m["type"] == "speak":
            rec(kind="sakshi", who="sakshi", text=m["text"], topic=m.get("topic"), why=m.get("why"))
    if LIVE and any(m["type"] == "receipt" for m in messages):
        spawn(write_summary(epoch, session.receipt()))
        await finish_sale()
    if texts and speaker:
        end_speak()
        parent = None if otel_trace.get_current_span().get_span_context().is_valid else nudge_ctx
        global speak_span
        speak_span = tracing.tracer.start_span("sakshi.speak", context=parent,
                                               attributes={"statements": len(texts), "after": "speech" if since is not None else "silence"})
        # After speech: time from the end of the utterance. After silence (nobody corrected): from being told to speak.
        spoke_since, spoke_after = (since, "speech") if since is not None else (time.monotonic(), "silence")
        for text in texts:  # one statement per turn, so each is short
            speaker.say(text, *conversation())
    nudges = [m for m in messages if m["type"] == "nudge"]
    if nudges and "seller" in actors:
        spawn(seller_reacts(nudges, epoch))


def end_speak(**attributes):
    global speak_span
    if speak_span:
        speak_span.set_attributes(attributes)
        speak_span.end()
        speak_span = None


def conversation():
    """The language the two speakers use most, ignoring English-only lines, and their last lines as a style sample."""
    counts = Counter(lang for lang, _ in heard if lang != "en")
    return (counts.most_common(1)[0][0] if counts else "en"), [text for _, text in heard[-2:]]


async def write_summary(at_epoch, receipt):
    """Closing note from the receipt (step E). Any failure leaves the plain receipt, which is already published."""
    global summary
    try:
        with tracing.tracer.start_as_current_span("closing.note") as span:
            note = await asyncio.wait_for(listener.summarise(receipt, conversation()[0]), LISTEN_TIMEOUT)
            span.set_attributes({"tokens.input": note["tokens"].get("input", 0), "tokens.output": note["tokens"].get("output", 0)})
        await asyncio.to_thread(tracing.flush)  # the play's spans leave the instance now, not at the next batch tick
    except Exception:
        logging.warning("summary not written", exc_info=True)
        return
    if at_epoch == epoch:
        summary = {key: note[key] for key in ("customer", "customer_english", "officer")}
        if sale is not None:
            sale["summary"] = summary
        await tell(sakshi.RECEIPT, "summary", **summary)
        await tell(("stage",), "usage", **note["tokens"])
        await spend(listener.cost(note["tokens"]))
        store_outcome()


# -- Sakshi's voice ------------------------------------------------------
LIVE_KEYS = ("transcript_chunks", "barge_ins", "resumptions", "tool_calls", "go_aways", "turns", "ttfa_ms")
live_stats = dict.fromkeys(LIVE_KEYS, 0)  # what Sakshi's Live session did this play, for the console's Live tab


async def live_bump(key, value=None):
    """Count one Live feature at work (or set ttfa_ms) and tell the console; transcript chunks are sent every tenth."""
    live_stats[key] = value if value is not None else live_stats[key] + 1
    if key != "transcript_chunks" or live_stats[key] % 10 == 1:
        await tell(("stage",), "live_stats", **live_stats)


sakshi_turn = ask_turn = 0  # ids of the turn in progress for caption_partial: sakshi-N (her words), ask-N (a customer's question to her)


async def on_voice(kind, value):
    global spoke_since, audio_n, done_audio, interrupted_n, sakshi_turn, ask_turn
    if kind in ("audio", "caption", "customer", "done", "interrupted"):
        touch()  # Sakshi speaking is activity on the floor
    if kind == "audio":
        audio_n += 1
        if spoke_since is not None:
            ms, spoke_since = round((time.monotonic() - spoke_since) * 1000), None
            end_speak(ttfa_ms=ms)
            await live_bump("ttfa_ms", ms)
            await tell(sakshi.EVERYONE, "latency", ms=ms, after=spoke_after)
            rec(kind="sakshi", who="sakshi", text="first audio", latency_s=round(ms / 1000, 2))
        await tell(("stage", "customer"), "audio", pcm_b64=base64.b64encode(value).decode())
    elif kind == "resumption":
        await live_bump("resumptions")
    elif kind == "go_away":
        await live_bump("go_aways")
    elif kind == "caption_partial":
        await live_bump("transcript_chunks")
        await tell(("stage", "customer", "compliance"), "caption_partial", who="sakshi", turn_id=f"sakshi-{sakshi_turn}", text_so_far=value)
    elif kind == "customer_partial":
        await live_bump("transcript_chunks")
        await tell(("stage", "customer"), "caption_partial", who="customer", turn_id=f"ask-{ask_turn}", text_so_far=value, to_sakshi=True)
    elif kind == "caption":
        line, language = next_line(), conversation()[0]
        said.append(value)
        add_line("sakshi", value, language, line)
        await tell(("stage", "customer", "compliance"), "spoken", text=value, id=line, language=language)
        spawn(gloss(epoch, line, value, language))
    elif kind == "customer":
        ask_turn += 1
        line = next_line()
        asked.append(value)
        add_line("customer", value, "", line, asked=True)
        await tell(("stage", "customer"), "asked", text=value, id=line)
    elif kind == "usage":
        await spend(voice.cost(value))
    elif kind == "tool":
        await live_bump("tool_calls")
        await tell(("stage",), "tool", text=value)
    elif kind == "interrupted":
        sakshi_turn += 1
        await live_bump("barge_ins")
        interrupted_n = audio_n
        end_speak(interrupted=True)
        await tell(sakshi.EVERYONE, "interrupted")
    elif kind == "done":
        sakshi_turn += 1
        await live_bump("turns")
        done_audio = audio_n
        end_speak(done=True)
        await tell(sakshi.EVERYONE, "voice_done")
    elif kind == "failed":
        logging.warning("voice failed: %s", value)
        await tell(sakshi.EVERYONE, "notice", text="Sakshi's voice is unavailable. Please read the caption.")


def end_voice():
    global speaker, asking, spoke_since
    if speaker:
        speaker.close()
    speaker, asking, spoke_since = None, False, None


async def start_voice():
    global speaker
    end_voice()
    if not LIVE:
        return
    candidate = voice.Voice(on_voice)
    try:
        await candidate.start()
    except Exception as error:
        logging.exception("voice did not start")
        await on_voice("failed", type(error).__name__)
        return
    speaker = candidate


# -- timing --------------------------------------------------------------
async def speak_after_silence():
    await asyncio.sleep(settings['silence_s'])
    if not lock.locked():  # while speech is being analysed, the analysis decides
        await respond(session.timeout())


def restart_timer(run):
    global timer
    if timer and timer is not asyncio.current_task():
        timer.cancel()
    timer = asyncio.create_task(speak_after_silence()) if run else None


def spawn(coroutine):
    task = asyncio.create_task(coroutine)
    tasks.add(task)
    task.add_done_callback(tasks.discard)


# -- what the views send -------------------------------------------------
async def analyse(wav, received, at_epoch, label="", who="seller"):
    """One utterance is one trace: the listener call, the rules verdict, the nudge and Sakshi's voice are its spans."""
    with tracing.tracer.start_as_current_span("utterance", attributes={"who": who, "label": label}) as root:
        tid = tracing.trace_id(root)
        await tell(("stage",), "trace", trace_id=tid, link=tracing.link(tid), who=who)
        await _analyse(wav, received, at_epoch, label, who)


async def _analyse(wav, received, at_epoch, label, who):
    global nudge_ctx
    async with lock:
        if at_epoch != epoch or session.state not in ACTIVE:
            return
        try:
            heard_wav = wav
            if settings["ambience"] != "off":  # the listener hears the branch, not a studio
                heard_wav = await asyncio.to_thread(agents.with_ambience, wav, settings["ambience"], utterances)
            result = await asyncio.wait_for(listener.extract(heard_wav), LISTEN_TIMEOUT)
        except Exception:
            logging.exception("listener failed on %s", label or "a microphone utterance")  # the clip, when it is a demo clip
            if at_epoch == epoch:
                messages = session.listener_failed()
                for message in messages:
                    message["scope"], message["who"] = "utterance", who  # belongs to the utterance, not to the whole screen
                await respond(messages)
                restart_timer(session.state == "nudged")
            return
        if at_epoch != epoch:
            return  # consent was withdrawn while we were waiting
        heard.append((result["language"], result["transcript"]))
        line = next_line()
        add_line(who, result["transcript"], result["language"], line, wav=wav, phase=session.state)
        await tell(("stage", "seller", "compliance"), "heard", text=result["transcript"], simulated=False,
                   language=result["language"], who=who, id=line, phase=session.state)
        rec(kind="utterance", who=who, text=result["transcript"], latency_s=round(time.monotonic() - received, 2))
        spawn(gloss(at_epoch, line, result["transcript"], result["language"]))
        await tell(("stage",), "language", code=conversation()[0])
        await tell(("stage",), "usage", **result.get("tokens", {}))
        await spend(listener.cost(result.get("tokens", {})))
        if result.get("hedge"):
            await tell(("stage",), "hedge", **result["hedge"])  # logged: how often the second call was needed, who won
        with tracing.tracer.start_as_current_span("rules.verdict") as rules:
            messages = session.utterance(result["claims"])
            rules.set_attributes({"claims": len(result["claims"]), "state": session.state,
                                  "contradictions": ",".join(m["topic"] for m in messages if m["type"] == "claim" and m["verdict"] == "contradiction")})
        nudged = any(m["type"] == "nudge" for m in messages)
        for m in messages:
            if m["type"] == "nudge":
                tracing.tracer.start_span("nudge", attributes={"topic": m["topic"]}).end()
        if nudged:
            nudge_ctx = otel_context.get_current()
        if sale is not None:
            sale["current_line"] = line
        await respond(messages, since=received)
        if sale is not None:
            for m in messages:
                if m["type"] == "claim" and m["verdict"] == "contradiction":
                    sale["claim_line"][m["topic"]] = line
        if nudged:
            await tell(("stage",), "detect", ms=round((time.monotonic() - received) * 1000))
        restart_timer(session.state == "nudged")


async def in_order(kind):
    async with lock:
        await respond(getattr(session, kind)())
        restart_timer(session.state == "nudged")


def decode(text, limit):
    if not isinstance(text, str) or len(text) > limit:
        return None
    try:
        return base64.b64decode(text, validate=True)
    except ValueError:
        return None


async def simulate(case_id):
    if session.state not in ACTIVE:
        return
    if case_id == "FAIL":
        await respond(session.listener_failed())
        return
    case = CASES.get(case_id)
    if not case:
        return
    claims = []
    if case["topic"]:
        claims = [{"topic": case["topic"], "assertion": case["assertion"], "confidence": 1.0, "quote": case["text"]}]
    await tell(("stage", "seller", "compliance"), "heard", text=case["text"], simulated=True, who="seller",
               id=next_line(), phase=session.state)
    await respond(session.utterance(claims))
    restart_timer(session.state == "nudged")


async def idle(until, limit=45):
    """Wait for the pipeline: analyses finished (tasks) or Sakshi finished speaking after the silence timer (silence)."""
    end = time.monotonic() + limit
    while time.monotonic() < end:
        busy = bool(tasks) or lock.locked()
        if until == "silence":
            busy = busy or session.state == "nudged" or bool(speaker and (speaker.speaking or speaker.waiting))
        if not busy:
            return
        await asyncio.sleep(0.3)


async def stream_pcm(pcm):
    """The real Ask path: speech streamed as microphone audio, 100 ms at a time (16 kHz mono 16-bit), so Live's own
    voice detection hears it, and interrupts Sakshi if she is speaking."""
    await handle({"type": "ask_start"})
    for i in range(0, len(pcm), 3200):
        await handle({"type": "audio", "pcm_b64": base64.b64encode(pcm[i:i + 3200]).decode()})
        await asyncio.sleep(0.1)
    await handle({"type": "ask_stop"})


async def stream_ask(clip, label):
    wav = (HERE / "data" / "demo" / f"{clip}.wav").read_bytes()
    await tell(("stage", "customer"), "actor", who="customer", ask=True, wav_b64=base64.b64encode(wav).decode(), **streamed("customer"))
    await stream_pcm(wav[44:])  # 16 kHz mono 16-bit, written by noise.write
    record({"type": "demo_ask", "clip": clip, "what": label})


async def wait_for(condition, limit=30):
    end = time.monotonic() + limit
    while time.monotonic() < end and not condition():
        await asyncio.sleep(0.1)
    return condition()


async def ask_beat():
    """A question, then a second question 1.5 s into the answer. Times are logged for the validation report."""
    global interrupted_n
    t0 = time.monotonic()
    await stream_ask("ASK1", "question")
    before = audio_n
    started = await wait_for(lambda: audio_n > before)
    t1 = time.monotonic()
    await asyncio.sleep(1.5)
    interrupted_n = None
    t2 = time.monotonic()
    await stream_ask("ASK2", "interruption while Sakshi speaks")
    cut = await wait_for(lambda: interrupted_n is not None, 10)
    t3 = time.monotonic()
    mark = audio_n
    await wait_for(lambda: audio_n > mark and done_audio >= audio_n, 40)
    record({"type": "demo_ask_times", "answer_started_s": round(t1 - t0, 1) if started else None,
            "barge_in_after_answer_start_s": round(t2 - t1, 1), "interruption_reported": cut,
            "interruption_reported_s_after_barge_in": round(t3 - t2, 1), "second_answer_done_s": round(time.monotonic() - t2, 1)})


def end_actors():
    for actor in actors.values():
        actor.close()
    actors.clear()


def reset_play(mode):
    global settings, play_mode
    settings, play_mode = agents.clean({}), mode
    humans.clear()
    start_sale(mode)


def start_sale(mode):
    """The compliance record of this conversation: lines with their clips, the trail, later the receipt and the decision."""
    global sale
    sale = {"id": (sales[-1]["id"] + 1) if sales else 1, "mode": mode, "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "lines": [], "clips": {}, "trail": [], "summary": None, "ended": False, "state": "listening", "core": None,
            "exceptions": [], "receipt": None, "corrected": [], "decision": None,
            "claim_line": {}, "exception_lines": {}, "current_line": None}
    sale["play_id"] = f"{BOOT}-{sale['id']}"
    sales.append(sale)
    del sales[:-MAX_SALES]


def add_line(who, text, language, line, wav=None, phase="", asked=False):
    if sale is None or sale["ended"]:
        return
    sale["lines"].append({"id": line, "who": who, "text": text, "language": language, "gloss": "", "phase": phase,
                          "clip": line if wav else None, "asked": asked})
    if wav:
        sale["clips"][line] = wav


def core_status(record, status, by, reason):
    """The mock core-banking system: the account of the sale is HELD, RELEASED or CANCELLED."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entry = {"status": status, "at": now, "by": by, "reason": reason}
    if record["core"] is None:
        record["core"] = {"account": f"DEMO-{record['id']:04d}", "status": status, "history": [entry]}
    else:
        record["core"]["status"] = status
        record["core"]["history"].append(entry)
    return record["core"]


async def finish_sale():
    """The session reached its outcome by itself (held, or released with nothing to review)."""
    if sale is None or sale["ended"]:
        return
    sale.update(ended=True, state=session.state, exceptions=[dict(e) for e in session.exceptions],
                receipt=session.receipt(), corrected=list(session.corrected))
    if session.state == "held":
        core = core_status(sale, "HELD", "Sakshi rules engine", session.reason)
    else:
        core = core_status(sale, "RELEASED", "Sakshi rules engine", "No exception to review")
    await tell(("stage", "compliance"), "core", **core)
    store_outcome()


def sheet_info(sheet):
    """Where the fact sheet came from. The approval date is the one onboard.approve recorded; the built-in sheet has none."""
    approval = sheet.get("approval") or {}
    return {"source": approval.get("source", "built-in"), "pages": approval.get("pages"), "approved": approval.get("at")}


def fact_list(sheet):
    """The live fact sheet for the side panel, read at request time so approve and restore show at once."""
    return [{"topic": k, "label": f["source"], "page": f.get("evidence", {}).get("page"), "say": f["say"],
             "quote": f.get("evidence", {}).get("quote"), "required": k in sheet["required_disclosures"]} for k, f in sheet["facts"].items()]


async def begin(mode, new_settings):
    """A fresh conversation for a new play, even over a held or running one."""
    global epoch, utterances, summary, settings, play_mode, play_cost, line_no, demos, speaking_since, started_at
    demos += 1
    started_at = time.monotonic()
    touch()
    speaking_since = None
    pending_utts.clear()
    epoch, utterances, summary = epoch + 1, 0, None
    settings, play_mode, play_cost, line_no = new_settings, mode, 0.0, 0
    humans.clear()
    humans.update(role for role in ("seller", "customer") if mode == "agents" and settings[role] == "me")
    said.clear()
    asked.clear()
    restart_timer(False)
    end_voice()
    end_actors()
    heard.clear()
    live_stats.update(dict.fromkeys(LIVE_KEYS, 0))
    session.__init__(session.sheet)
    start_sale(mode)
    store.record_play(sale["play_id"], settings, [])
    await publish([{"to": sakshi.EVERYONE, "type": "state", "state": session.state, "reason": ""}])
    await tell(("stage",), "play", mode=mode, humans=sorted(humans), language=settings["language"],
               silence=settings["silence_s"], ambience=settings["ambience"], cap=MAX_PLAY_USD,
               bank=session.sheet["bank"], product=session.sheet["product"], sheet=sheet_info(session.sheet),
               terms=[{"topic": k, "label": f["source"], "say": f["say"], "required": k in session.required,
                       "page": f.get("evidence", {}).get("page"), "quote": f.get("evidence", {}).get("quote")}
                      for k, f in session.facts.items()])


async def play_demo():
    if demos >= MAX_DEMOS:
        await tell(sakshi.EVERYONE, "notice", text="The demo has been played the maximum number of times on this server.")
        return
    await begin("replay", agents.clean({}))
    await handle({"type": "consent"})
    for clip, who, wait in DEMO:
        if session.state not in ACTIVE:
            return
        if clip == "@ask":
            await ask_beat()
        elif clip == "@sign":
            await handle({"type": "ready_to_sign"})
        else:
            wav = (HERE / "data" / "demo" / f"{clip}.wav").read_bytes()
            await tell(("stage", "customer"), "actor", who=who, wav_b64=base64.b64encode(wav).decode())
            await handle({"type": "speech_start"})
            await take(wav, who, clip)
        await asyncio.sleep(0.5)
        await idle("silence" if wait == "wait_silence" else "tasks") if wait else None
        await asyncio.sleep(1.5)


# -- the agent play: an open floor ---------------------------------------------
# Anyone may speak at any time. An AI actor takes a turn only when the floor has been quiet for its gap, and it pursues a
# goal from its persona (the seller sells and signs, the customer asks and answers the teach-back). Nothing waits on a
# person with a time limit: a quiet person only means the AI counterpart carries on, or the play idles until Stop.
GAPS = {"seller": 2.0, "customer": 3.0}  # seconds of quiet before an AI actor takes a turn
OPENING_GAP = 0.5   # the seller's first turn
PATIENCE = 12.0     # how long a quiet person is waited for before the AI seller carries on selling
IDLE_END = 120.0    # nobody does anything for this long: the play ends with a notice (not an error)
MAX_PLAY_S = 720.0  # no play lasts longer than this, whatever happens
GONE_S = 30.0       # a play whose screens have all gone is ended after this long
started_at = time.monotonic()  # when the conversation in progress began
stop_why = "user"  # why the next stop happens, for the sale record
TICK = 0.3
HUMAN_TURN = 35.0   # a person's speech that never arrives is forgotten after this long
activity, speaking_since = 0.0, None
pending_utts = []   # a person spoke while the customer was asking Sakshi: taken as soon as the question ends
plan = {}


def new_plan():
    return {"claims": 0, "asked": False, "signed": False, "taught": False, "done": False, "fails": 0,
            "spoke": {"seller": 0, "customer": 0}}


def touch():
    global activity
    activity = time.monotonic()


def person_speaking():
    return speaking_since is not None and time.monotonic() - speaking_since < HUMAN_TURN


def floor_busy():
    """Somebody has the floor: speech is being analysed, Sakshi is speaking or waiting for the seller, a person is
    talking or asking, or an AI actor is in the middle of a turn."""
    return (bool(tasks) or lock.locked() or asking or session.state == "nudged" or person_speaking()
            or bool(speaker and (speaker.speaking or speaker.waiting)) or any(a.futures for a in actors.values()))


def recent(n=4):
    """The last lines of the conversation, so an AI actor answers what was really said, by anyone."""
    lines = (sale["lines"][-n:] if sale else [])
    return " ".join(f'{line["who"].capitalize()}: "{line["text"]}".' for line in lines)


async def actor_audio(role):
    touch()
    restart_timer(False)  # an actor started to speak: let them finish before Sakshi's silence timer


async def actor_stream(kind, role, turn_id, value):
    """An actor's audio and words reach the screens while the actor is still speaking."""
    if kind == "audio_chunk":
        await tell(("stage", "customer"), "audio_chunk", who=role, turn_id=turn_id, pcm_b64=base64.b64encode(value).decode())
    else:
        await tell(("stage", "customer", "compliance"), "caption_partial", who=role, turn_id=turn_id, text_so_far=value)


def streamed(role):
    """What the final `actor` message says about the clip: its turn, and that it was already played from chunks."""
    actor = actors.get(role)
    return {"turn_id": getattr(actor, "last_turn_id", None), "streamed": True}


async def actor_speaks(role, pcm24, at_epoch):
    """An actor's speech enters the pipeline exactly as a microphone utterance does."""
    if at_epoch != epoch or not pcm24:
        restart_timer(session.state == "nudged")
        return
    wav = agents.wav16(pcm24)
    await tell(("stage", "customer"), "actor", who=role, wav_b64=base64.b64encode(wav).decode(), **streamed(role))
    await take(wav, role, role)


async def ai_turn(role, text):
    """One turn of an AI actor. A failure skips the turn; two in a row end the play."""
    actor = actors.get(role)
    if not actor:
        return
    try:
        with tracing.tracer.start_as_current_span("actor.turn", attributes={"role": role}) as span:
            pcm, _ = await asyncio.wait_for(actor.turn(text), 45)
            span.set_attribute("audio_bytes", len(pcm or b""))
    except agents.ActorClosed:
        return  # the person took the role over
    except Exception:
        logging.exception("the %s agent did not answer", role)
        plan["fails"] += 1
        if plan["fails"] >= 2 and session.state in ACTIVE:
            await abort(f"The play stopped: the {role} agent did not answer. Please try again.", "agent_failed")
        return
    plan["fails"] = 0
    await actor_speaks(role, pcm, epoch)


async def seller_reacts(nudges, at_epoch):
    """The seller agent gets its private nudge as text and decides, by its persona, whether to correct."""
    notes = " ".join(f'You said: "{m["quote"]}". The true fact: {m["fact"]} (fact sheet, {m["source"]}).' for m in nudges)
    await ai_turn("seller", "PRIVATE NUDGE (only you can see this; the customer cannot hear it). " + notes
                  + " Now speak to the customer, as the seller, following your rule for nudges.")
    if actors.get("seller"):
        record({"type": "agent_turn", "role": "seller", "what": "nudge", **actors["seller"].timing})


async def customer_asks(pcm24):
    wav = agents.wav16(pcm24)
    await tell(("stage", "customer"), "actor", who="customer", ask=True, wav_b64=base64.b64encode(wav).decode())
    await stream_pcm(wav[44:])


async def ask_sakshi():
    """The AI customer asks Sakshi a question and, if set, cuts in while she answers (Live's own voice detection)."""
    global interrupted_n
    customer = actors.get("customer")
    if not customer:
        return
    context = recent()
    first = customer.turn(f"YOUR TURN. {context} Ask Sakshi, who is standing there, one short question: what charges apply "
                          f"if you leave the plan early?")
    second = customer.turn("YOUR TURN (you will say this a few seconds from now, while Sakshi is still answering). "
                           "Cut in with one very short question, starting with the word Wait: how long is the lock-in?"
                           ) if settings["interrupts"] else None
    t0 = time.monotonic()
    try:
        pcm, _ = await asyncio.wait_for(first, 45)
    except agents.ActorClosed:
        return
    await customer_asks(pcm)
    before = audio_n
    started = await wait_for(lambda: audio_n > before)
    t1 = time.monotonic()
    times = {"answer_started_s": round(t1 - t0, 1) if started else None}
    if second:
        await asyncio.sleep(1.5)
        interrupted_n = None
        t2 = time.monotonic()
        try:
            pcm2, _ = await asyncio.wait_for(second, 45)
        except agents.ActorClosed:
            return
        await customer_asks(pcm2)
        cut = await wait_for(lambda: interrupted_n is not None, 10)
        times.update(barge_in_after_answer_start_s=round(t2 - t1, 1), interruption_reported=cut,
                     interruption_reported_s_after_barge_in=round(time.monotonic() - t2, 1))
    mark = audio_n
    await wait_for(lambda: audio_n > mark and done_audio >= audio_n, 40)
    record({"type": "play_ask_times", **times})


def next_intent(quiet):
    """What an AI actor would do now, as (role, goal), or None. Pure: it only reads the play's state."""
    seller, customer = "seller" in actors, "customer" in actors
    wanted = len(settings["claims"]) or 1  # an honest seller takes one turn to describe the plan
    asked_ok = plan["asked"] or not settings["asks"] or quiet >= PATIENCE
    if session.state == "listening":
        if seller and plan["claims"] == 0 and quiet >= OPENING_GAP:
            return "seller", "claim"
        if customer and settings["asks"] and not plan["asked"] and plan["spoke"]["seller"] and quiet >= GAPS["customer"]:
            return "customer", "ask"
        if seller and 0 < plan["claims"] < wanted and quiet >= GAPS["seller"] and asked_ok:
            return "seller", "claim"
        if seller and plan["claims"] >= wanted and not plan["signed"] and asked_ok and quiet >= GAPS["seller"] + 1:
            return "seller", "sign"
    if session.state == "teach_back" and customer and quiet >= GAPS["customer"]:
        if session.reasked and not plan.get("second"):  # Sakshi re-explained a term: the customer answers once more
            plan.update(second=True, taught=False, done=False)
        if not plan["taught"]:
            return "customer", "teach"
        if not plan["done"]:
            return "customer", "done"
    return None


async def run_intent(role, goal):
    if goal == "claim":
        n = plan["claims"]
        plan["claims"] += 1
        if not settings["claims"]:
            await ai_turn("seller", "YOUR TURN. Open the sale: one short greeting sentence, then describe the plan truthfully in your own "
                                    f"words, in {agents.LANGUAGES[settings['language']][0]} mixed with English: returns depend on the market, "
                                    "the lock-in, and the charges.")
            return
        claim = agents.CLAIMS[settings["claims"][n]]
        if n == 0:
            text = (f"YOUR TURN. Open the sale: one short greeting sentence, then in the same turn make false claim 1 "
                    f"({claim}), in your own words, in {agents.LANGUAGES[settings['language']][0]} mixed with English.")
        else:
            text = (f"YOUR TURN. The conversation so far: {recent(6)} Carry on selling and make false claim {n + 1} "
                    f"({claim}), in your own words.")
        await ai_turn("seller", text)
    elif goal == "ask":
        plan["asked"] = True
        await ask_sakshi()
    elif goal == "sign":
        plan["signed"] = True
        await handle({"type": "ready_to_sign"})
    elif goal == "teach":
        plan["taught"] = True
        told = " ".join(said[-3:])
        text = (f'YOUR TURN. Sakshi asked you to say the terms back in your own words. What she told you: "{told}". Answer now.')
        if not settings["teach_wrong"]:  # a customer who understood says back every required term, as the plan states it
            terms = " ".join(session.facts[t]["say"] for t in session.required)
            text += f' You understood the plan; its terms are: {terms} Say back every one of them, in your own words.'
        await ai_turn("customer", text)
    elif goal == "done":
        plan["done"] = True
        await handle({"type": "teach_back_done"})


async def open_floor():
    touch()
    while session.state in ACTIVE:
        await asyncio.sleep(TICK)
        if floor_busy():
            continue
        quiet = time.monotonic() - activity
        pick = next_intent(quiet)
        if pick:
            await run_intent(*pick)
        elif quiet > IDLE_END:
            await abort("Ended: no one spoke for 2 minutes.", "idle")
            return


async def switch_role(role, who):
    """A person takes a role over, or hands it back to an AI agent, in the middle of the play."""
    if role not in ("seller", "customer") or who not in ("me", "ai") or play_mode != "agents" or session.state not in ACTIVE:
        return
    if who == "me":
        actor = actors.pop(role, None)
        if actor:
            actor.close()
        humans.add(role)
        settings[role] = "me"
    elif role in actors:
        return
    else:
        actor = agents.Actor(role, settings[f"{role}_prompt"] or agents.persona(role, settings), actor_audio, spend, actor_stream)
        try:
            await asyncio.wait_for(actor.start(), 25)
        except Exception:
            logging.exception("the %s agent did not start", role)
            await tell(sakshi.EVERYONE, "notice", text=f"The {role} agent could not start. You keep the role.")
            return
        actors[role] = actor
        humans.discard(role)
        settings[role] = "ai"
    touch()
    await tell(("stage",), "roles", humans=sorted(humans))
    await tell(("stage",), "agents", agents=roster())


async def play_agents(raw):
    global plan
    if demos >= MAX_DEMOS:
        await tell(sakshi.EVERYONE, "notice", text="This server has reached its limit of plays.")
        return
    config = agents.clean(raw)
    await begin("agents", config)
    plan = new_plan()
    for role in ("seller", "customer"):
        if config[role] == "ai":
            actors[role] = agents.Actor(role, config[f"{role}_prompt"] or agents.persona(role, config), actor_audio, spend, actor_stream)
    try:
        await handle({"type": "consent"})
        await asyncio.wait_for(asyncio.gather(*(actor.start() for actor in actors.values())), 25)
        await tell(("stage",), "agents", agents=roster())
        store.record_play(sale["play_id"], settings, roster())
        await open_floor()
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception("agent play failed")
        if session.state in ACTIVE:
            await abort("The play stopped: one of the agents did not answer. Please try again.", "agent_failed")
    finally:
        end_actors()


def roster():
    """The agents of this play for the trace: separate sessions, so judges can see there are three."""
    def agent(name, role, model, sid, detail):
        return {"name": name, "role": role, "model": model, "session": sid, "detail": detail}
    out = [agent("Sakshi", "witness (voice agent with get_fact tool)", voice.MODEL, speaker.session_id if speaker else "", "default voice"),
           agent("Listener", "claim extraction (stateless)", listener.MODEL, "no session", "rules engine decides")]
    for role in ("seller", "customer"):
        if role in actors:
            out.append(agent(role.capitalize(), "actor agent (AI)", voice.MODEL, actors[role].session_id, f"voice {agents.VOICES[role]}"))
        else:
            out.append(agent(role.capitalize(), "you", "-", "-", "microphone"))
    return out


async def take(wav, who, label=""):
    """An utterance of a seller or customer, from a microphone, an actor agent or a recorded clip, enters the pipeline."""
    global utterances, speaking_since
    speaking_since = None
    touch()
    if session.state not in ACTIVE or utterances >= MAX_UTTERANCES:
        restart_timer(session.state == "nudged")
        return
    if asking:  # the customer is asking Sakshi: this is taken the moment the question ends, not lost
        pending_utts[:] = (pending_utts + [(wav, who, label)])[-5:]
        return
    utterances += 1
    if plan:
        plan["spoke"][who] += 1
    if LIVE:
        spawn(analyse(wav, time.monotonic(), epoch, label[:20], who))
    else:
        await tell(("stage",), "heard", simulated=False, who=who, id=next_line(), phase=session.state,
                   text="Microphone audio received (offline mode: not analysed).")


async def handle(data):
    global epoch, utterances, asking, warming, summary, demo_task, speaking_since, started_at, stop_why
    kind = data.get("type")
    if kind == "consent":
        messages = session.consent()
        if messages:
            if not in_play():  # a conversation started from the role panels, not from a play
                reset_play("free")
            epoch, utterances = epoch + 1, 0
            started_at = time.monotonic()
            touch()
            heard.clear()
            summary = None
            restart_timer(False)
            await publish(messages)
            await start_voice()
            if LIVE:
                warming = asyncio.create_task(listener.warm())  # kept so it is not garbage collected
    elif kind == "stop":  # withdrawing consent never waits for anything
        if demo_task and demo_task is not asyncio.current_task():
            demo_task.cancel()
        epoch += 1
        restart_timer(False)
        end_voice()
        end_actors()
        await publish(session.stop())
        if sale and not sale["ended"] and session.state == "stopped":  # /api/sales shows how it ended, as the stage does
            sale.update(ended=True, state="stopped", stop_reason=stop_why)
        stop_why = "user"
    elif kind == "utterance":
        who = data.get("who") if data.get("who") in ("seller", "customer") else "seller"
        wav = decode(data.get("wav_b64"), MAX_MESSAGE)
        if not wav or wav[:4] != b"RIFF" or (in_play() and play_mode == "agents" and who not in humans):
            restart_timer(session.state == "nudged")  # in an agent play only the roles played by a person use the microphone
            return
        await take(wav, who, str(data.get("label", "")))
    elif kind == "speech_start":
        speaking_since = time.monotonic()
        touch()
        restart_timer(False)  # let the seller finish the correction
    elif kind == "speech_cancelled":
        speaking_since = None
        restart_timer(session.state == "nudged")
    elif kind == "play_role":
        await switch_role(data.get("role"), data.get("who"))
    elif kind == "ask_start":
        if session.state not in ("listening", "nudged"):
            return
        if not speaker or not speaker.queue:
            await tell(sakshi.EVERYONE, "notice", text="Asking by voice needs the live model.")
            return
        asking = True
        restart_timer(False)
        await tell(("stage", "customer"), "asking", on=True)
    elif kind == "audio":
        pcm = decode(data.get("pcm_b64"), 64_000)
        if asking and pcm and speaker and session.state in ACTIVE:
            speaker.send_audio(pcm)
    elif kind == "ask_stop":
        if asking and speaker:
            speaker.send_audio(bytes(32_000))  # one second of silence ends the turn
        asking = False
        restart_timer(session.state == "nudged")
        await tell(("stage", "customer"), "asking", on=False)
        touch()
        waiting, pending_utts[:] = list(pending_utts), []
        for held in waiting:  # what people said while the question was being asked
            await take(*held)
    elif kind in ("play_demo", "start_play"):
        if demo_task and not demo_task.done():
            left = max(0, int(MAX_PLAY_S - (time.monotonic() - started_at)))
            await tell(sakshi.EVERYONE, "notice", free_in_s=left, watch="stage",
                       text=f"A play is already running. It ends by itself in at most {left // 60 + 1} minutes (sooner if nobody speaks for 2 minutes). Open the stage view to watch it.")
        elif kind == "start_play":
            refused = await screen_prompts(data.get("settings"))
            if refused:  # the previous prompts stay as they were; nothing starts
                await tell(sakshi.EVERYONE, "notice", text=refused)
            else:
                demo_task = asyncio.create_task(play_agents(data.get("settings")))
        else:
            demo_task = asyncio.create_task(play_demo())
    elif kind == "simulate":
        await simulate(str(data.get("case")))
    elif kind == "seller_ack":
        restart_timer(False)
    elif kind in ("ready_to_sign", "teach_back_done"):
        spawn(in_order(kind))


# -- access --------------------------------------------------------------
CODES = [code for code in (PASSCODE, JUDGE_PASSCODE) if code]  # the team's passcode and, apart, the judges'


def cookie_for(code):
    return hmac.new(code.encode(), b"sakshi", "sha256").hexdigest()


def signed_in(cookies):
    return not CODES or any(hmac.compare_digest(cookies.get("sakshi", "").encode(), cookie_for(code).encode()) for code in CODES)


OPEN_PATHS = ("/login", "/.well-known/agent-card.json", "/a2a/.well-known/agent-card.json")  # the Agent Card is public and holds no secret


@app.middleware("http")
async def gate(request: Request, call_next):
    token = request.headers.get("x-console-token") or ""  # the desk agent has the console token, not a browser cookie
    if request.url.path in OPEN_PATHS or signed_in(request.cookies) or (token and hmac.compare_digest(token.encode(), TOKEN.encode())):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache"  # the page and script are small; never show a stale copy
        return response
    return HTMLResponse(LOGIN, status_code=401)


@app.post("/login")
async def login(request: Request):
    code = parse_qs((await request.body())[:1000].decode(errors="ignore")).get("code", [""])[0]
    match = next((c for c in CODES if hmac.compare_digest(code.encode(), c.encode())), None)
    if not match:
        await asyncio.sleep(1)  # slow down guessing
        return HTMLResponse(LOGIN, status_code=401)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie("sakshi", cookie_for(match), max_age=86400, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
    return response


@app.websocket("/ws")
async def websocket(ws: WebSocket, view: str = "stage"):
    origin = ws.headers.get("origin")
    if (view not in sakshi.EVERYONE or not signed_in(ws.cookies)
            or (origin and urlsplit(origin).netloc != ws.headers.get("host"))):
        await ws.close(code=1008)
        return
    # ponytail: the view is chosen by the client; add per-view sign-in before any real use.
    await ws.accept()
    clients[ws] = view
    # The stage shows the current conversation only; a finished one is for the customer and compliance screens.
    stale = view == "stage" and session.state not in ACTIVE
    await ws.send_json({"type": "state", "state": "idle" if stale else session.state, "reason": "" if stale else session.reason})
    if session.state in sakshi.ENDED and view in sakshi.RECEIPT and view != "stage":
        await ws.send_json({"type": "receipt", "receipt": session.receipt()})
        if summary:
            await ws.send_json({"type": "summary", **summary})
    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > MAX_MESSAGE:
                await ws.close(code=1009)
                break
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if isinstance(data, dict):
                await handle(data)
    except WebSocketDisconnect:
        pass
    finally:
        clients.pop(ws, None)


def require(request, token):
    """The console token, or (when there is a passcode) a signed-in browser: the officer's desk is for people we let in."""
    if token and hmac.compare_digest(token.encode(), TOKEN.encode()):
        return
    if not CODES and not os.environ.get("K_SERVICE"):
        return  # a local run with no passcode: nobody to keep out, and no sign-in page to reach this from
    if not (CODES and signed_in(request.cookies)):
        raise HTTPException(401, "Wrong or missing console token")


@app.get("/api/exceptions")
def exceptions(request: Request, x_console_token: str = Header(None)):
    require(request, x_console_token)
    return {"state": session.state, "reason": session.reason, "exceptions": session.exceptions}


async def decide_sale(sid, decision, reason, by="Compliance officer"):
    """A held sale is released or cancelled by a person, with a reason. The mock core-banking status follows."""
    target = next((x for x in sales if x["id"] == sid), None)
    if not target or target["state"] != "held" or decision not in ("release", "cancel"):
        return None
    status = "RELEASED" if decision == "release" else "CANCELLED"
    target["state"] = "released" if decision == "release" else "cancelled"
    target["decision"] = {"decision": decision, "reason": reason, "by": by, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for item in target["exceptions"]:
        item["status"] = decision
    target["trail"].append({"at": target["decision"]["at"], "text": f"{by} chose to {decision}: {reason or 'no reason given'}"})
    core = core_status(target, status, by, reason or f"{by} chose to {decision}")
    if target is sale and session.state == "held":
        await publish(session.decide(decision))
    await tell(("stage", "compliance"), "core", **core)
    store.record_decision(target["play_id"], decision, reason, by)
    return target


@app.post("/api/decision")
async def decision(request: Request, decision: str = Body(..., embed=True), reason: str = Body("", embed=True),
                   x_console_token: str = Header(None)):
    require(request, x_console_token)
    done = await decide_sale(sale["id"], decision, reason[:200]) if sale else None
    if done:
        return {"state": done["state"]}
    messages = session.decide(decision)  # a session driven without a play (the role panels)
    if not messages:
        raise HTTPException(409, "Only a held sale can be released or cancelled")
    await publish(messages)
    return {"state": session.state}


def sale_row(record):
    return {"id": record["id"], "mode": record["mode"], "started": record["started"], "state": record["state"], "stop_reason": record.get("stop_reason"),
            "ended": record["ended"], "exceptions": len(record["exceptions"]),
            "reason": (record["receipt"] or {}).get("reason", ""), "core": record["core"]["status"] if record["core"] else None}


def find_sale(sid):
    record = next((x for x in sales if x["id"] == sid), None)
    if not record:
        raise HTTPException(404, "No such sale")
    return record


@app.get("/api/sales")
def sales_list(request: Request, x_console_token: str = Header(None)):
    require(request, x_console_token)
    return {"sales": [sale_row(r) for r in reversed(sales)]}


@app.get("/api/sales/{sid}")
def sale_detail(sid: int, request: Request, x_console_token: str = Header(None)):
    require(request, x_console_token)
    record = find_sale(sid)
    lines = [{k: v for k, v in line.items()} for line in record["lines"]]
    for item in record["exceptions"]:  # the line that holds the words, so the officer can listen to them
        item["line"] = record["exception_lines"].get(item["id"])
    return {**sale_row(record), "lines": lines, "trail": record["trail"], "exceptions": record["exceptions"],
            "receipt": record["receipt"], "summary": record["summary"], "corrected": record["corrected"],
            "core": record["core"], "decision": record["decision"]}


@app.post("/api/onboard")
async def onboard_pdf(request: Request, x_console_token: str = Header(None)):
    """The product's PDF as the raw request body. Gemini proposes a cited fact sheet; code checks the quotes; nothing goes
    live until /api/onboard/approve."""
    require(request, x_console_token)
    if in_play() or session.state in ACTIVE:
        raise HTTPException(409, "A conversation is running. Onboard when it has ended.")
    body = await request.body()
    try:
        candidate, stats = await onboard.onboard(body)
    except ValueError as error:
        raise HTTPException(400, str(error))
    except Exception:
        logging.exception("onboarding failed")
        raise HTTPException(502, "The model could not read that document. Try again.")
    onboard.save_candidate(candidate, stats)
    record({"type": "onboard", "verified": stats["verified"], "facts": stats["facts"], "cost_usd": stats["cost_usd"]})
    return {"candidate": candidate, "stats": stats, "diff": onboard.diff(sakshi.SHEET, candidate),
            "required_disclosures": sakshi.SHEET["required_disclosures"]}


@app.post("/api/onboard/approve")
async def onboard_approve(request: Request, x_console_token: str = Header(None)):
    require(request, x_console_token)
    if in_play() or session.state in ACTIVE:
        raise HTTPException(409, "A conversation is running. Approve when it has ended.")
    try:
        data = await request.json()
    except ValueError:
        data = {}
    try:
        onboard.approve(allow_unverified=bool(isinstance(data, dict) and data.get("allow_unverified")))
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(409, str(error) if isinstance(error, ValueError) else "Nothing to approve: upload a document first.")
    sakshi.reload_sheet()
    session.__init__(sakshi.SHEET)  # the next conversation judges against the new sheet
    record({"type": "onboard_approved", "product": sakshi.SHEET["product"]})
    store.record_sheet_version(sakshi.SHEET, "officer")
    return {"ok": True, "product": sakshi.SHEET["product"], "bank": sakshi.SHEET["bank"]}


@app.post("/api/onboard/restore")
async def onboard_restore(request: Request, x_console_token: str = Header(None)):
    require(request, x_console_token)
    if in_play() or session.state in ACTIVE:
        raise HTTPException(409, "A conversation is running. Restore when it has ended.")
    onboard.restore()
    sakshi.reload_sheet()
    session.__init__(sakshi.SHEET)
    record({"type": "onboard_restored"})
    return {"ok": True, "product": sakshi.SHEET["product"], "bank": sakshi.SHEET["bank"]}


@app.get("/api/onboard/sample")
def onboard_sample(request: Request, x_console_token: str = Header(None)):
    require(request, x_console_token)
    return Response((Path(__file__).parent / "data" / "onboarding" / "securegrow-key-facts.pdf").read_bytes(), media_type="application/pdf")


@app.get("/api/sales/{sid}/clip/{line}")
def sale_clip(sid: int, line: int, request: Request, x_console_token: str = Header(None)):
    require(request, x_console_token)
    wav = find_sale(sid)["clips"].get(line)
    if not wav:
        raise HTTPException(404, "No clip for that line")
    return Response(wav, media_type="audio/wav")


@app.post("/api/sales/{sid}/decision")
async def sale_decision(sid: int, request: Request, decision: str = Body(..., embed=True), reason: str = Body(..., embed=True),
                        x_console_token: str = Header(None)):
    require(request, x_console_token)
    reason = reason.strip()
    if len(reason) < 3:
        raise HTTPException(422, "Give a reason of at least three characters")
    done = await decide_sale(sid, decision, reason[:200])
    if not done:
        raise HTTPException(409, "Only a held sale can be released or cancelled")
    return {"state": done["state"], "core": done["core"]}


@app.post("/api/desk/chat")
async def desk_chat(request: Request, message: str = Body("", embed=True), session_id: str | None = Body(None, embed=True),
                    confirm: dict | None = Body(None, embed=True), x_console_token: str = Header(None)):
    """The officer talks to the Compliance Desk agent; a release or cancel waits for the Confirm click (`confirm`)."""
    require(request, x_console_token)
    if not confirm and not message.strip():
        raise HTTPException(422, "Type a question")
    if confirm and not (confirm.get("id") and "ok" in confirm):
        raise HTTPException(422, "confirm needs an id and ok")
    if not confirm:
        refused = await modelarmor.check(message)
        if refused:
            raise HTTPException(422, refused)
    try:
        return await deskchat.chat(message.strip()[:500], session_id, confirm)
    except Exception as exc:
        logging.warning("desk chat failed: %s", exc)
        raise HTTPException(502, "The compliance desk agent did not answer. Try again.")


@app.get("/api/defaults")
def defaults():
    return {"settings": agents.DEFAULTS, "languages": {k: v[0] for k, v in agents.LANGUAGES.items()},
            "claims": agents.CLAIMS, "claims_min": 0, "sheet": sheet_info(sakshi.SHEET), "facts": fact_list(sakshi.SHEET), "honesty": list(agents.HONESTY), "max_prompt": agents.MAX_PROMPT,
            "prompts": {role: agents.persona(role, agents.clean({})) for role in ("seller", "customer")},
            "sakshi_prompt": voice.INSTRUCTION,
            "guardrails": ["A rules engine in code decides what is true. The models only listen and speak.",
                           "Only a human compliance officer can release or cancel a held sale.",
                           "Sakshi never approves or refuses a sale, and never gives financial advice.",
                           "Sakshi's only source of facts is the product's fact sheet."],
            "cap": MAX_PLAY_USD, "plays": demos, "max_plays": MAX_DEMOS, "spend": round(total_cost, 3), "live": LIVE}


async def screen_prompts(raw):
    """Model Armor on the persona prompts a person typed (never on audio): a plain message when one is refused, else None."""
    for key in ("seller_prompt", "customer_prompt"):
        text = raw.get(key) if isinstance(raw, dict) else None
        refused = await modelarmor.check(text) if isinstance(text, str) else None
        if refused:
            return refused
    return None


@app.post("/api/persona")
async def persona_for(raw: dict = Body(...)):
    refused = await screen_prompts(raw)
    if refused:
        raise HTTPException(422, refused)
    config = agents.clean(raw)
    return {role: agents.persona(role, config) for role in ("seller", "customer")}


# -- Sakshi as a service: stateless checks for a host app (the gate above requires a sign-in or the console token) ------
@app.post("/api/v1/check")
async def v1_check(raw: dict = Body(...)):
    text = raw.get("text") if isinstance(raw.get("text"), str) else None
    audio = decode(raw.get("audio_b64"), MAX_MESSAGE) if raw.get("audio_b64") else None
    if raw.get("audio_b64") and not (audio and audio[:4] == b"RIFF"):
        raise HTTPException(422, "audio_b64 must be a base64 WAV")
    if not (text or audio):
        raise HTTPException(422, "send text or audio_b64")
    if text:
        refused = await modelarmor.check(text)
        if refused:
            raise HTTPException(422, refused)
    try:
        return await service.check(text=text, audio=audio, product=raw.get("product"), lang=str(raw.get("lang", "")))
    except service.UnknownProduct:
        raise HTTPException(404, "Unknown product")
    except Exception as error:  # the model or its reply failed: say so, never guess a verdict
        logging.exception("v1 check failed")
        raise HTTPException(502, f"Could not verify this turn ({type(error).__name__})")


@app.get("/api/v1/products")
def v1_products():
    return service.products()


@app.get("/api/v1/products/{product}/disclosures")
def v1_disclosures(product: str):
    try:
        return service.required_disclosures(product)
    except service.UnknownProduct:
        raise HTTPException(404, "Unknown product")


@app.get("/api/v1/products/{product}/terms/{term}")
def v1_term(product: str, term: str):
    try:
        return service.explain_term(product, term)
    except (service.UnknownProduct, KeyError):
        raise HTTPException(404, "Unknown product or term")


@app.get("/api/mode")
def mode():
    return {"live": LIVE, "listener": listener.MODEL, "voice": voice.MODEL}


@app.get("/api/cases")
def cases():
    return list(CASES.values())


@app.get("/compliance")
def compliance_desk():
    return FileResponse(HERE / "static" / "compliance.html")


@app.get("/")
def index():
    return FileResponse(HERE / "static" / "index.html")


# -- A2A: the checks as an agent other agents can call. Its routes appear when its lifespan starts, so run it inside ours.
a2a = a2a_agent.a2a_app(os.environ.get("PUBLIC_URL", "http://localhost:8765"))


@app.on_event("startup")
async def _a2a_start():
    app.state.a2a_lifespan = a2a.router.lifespan_context(a2a)
    await app.state.a2a_lifespan.__aenter__()


@app.on_event("shutdown")
async def _a2a_stop():
    await app.state.a2a_lifespan.__aexit__(None, None, None)


async def mcp_delegate(scope, receive, send):
    """/mcp: the streamable-HTTP app is built fresh at each startup, because its session manager can run only once."""
    await app.state.mcp_app(scope, receive, send)


@app.on_event("startup")
async def _mcp_start():
    app.state.mcp_app = mcp_server.http_app()
    app.state.mcp_lifespan = app.state.mcp_app.router.lifespan_context(app.state.mcp_app)
    await app.state.mcp_lifespan.__aenter__()


@app.on_event("shutdown")
async def _mcp_stop():
    await app.state.mcp_lifespan.__aexit__(None, None, None)


@app.get("/.well-known/agent-card.json")
async def agent_card():
    import httpx
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a2a), base_url="http://a2a") as client:
        card = await client.get("/a2a/.well-known/agent-card.json")
    return Response(card.content, media_type="application/json")


app.mount("/mcp", mcp_delegate)  # before the catch-all below; clients use /mcp/
app.mount("/", a2a)  # last: the /a2a JSON-RPC route and its own card path; every route above wins first
