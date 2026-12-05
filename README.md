# Sakshi: a witness at the bank desk

**Most voice agents are built to talk. Sakshi is built to stay quiet until the rules say she should speak.**

- **Code decides, models don't.** Gemini listens and speaks; a rules engine chooses whether she stays silent, nudges the seller, speaks to the customer or holds the sale.
- **She never approves or refuses a sale.** Only a human officer releases a held one.
- **Measured honestly.** 30 of 30 false claims caught on synthetic clips, also under 5 dB crowd babble; at 0 dB she starts flagging true statements, and we say so (see [What we measured](#what-we-measured)).

**Demo video (2 min):** https://www.youtube.com/watch?v=j3-iiQ2MTQU ·
**Live demo:** https://sakshi-823775248620.us-central1.run.app (passcode required) ·
Built for [Build with Google Gemini 2026](https://hack2skill.com/event/buildwithgemini) (Hack2skill), challenge "Customer & Frontline Voice Agents".

Sakshi is the witness in the room. The name is Sanskrit साक्षी (*sākṣī*, from *sa* + *akṣi*, "with the eye"): one who
sees directly. Tamil says சாட்சி and Malayalam സാക്ഷി; in Indian philosophy the *sākṣī* is the witness that watches
silently, which is how she behaves until a rule is broken. With the customer's consent she **hears** every line of a bank product sale, in
whatever languages the branch mixes (tested so far in Tamil-English and Malayalam-English; the models are not tied to them). For each claim about the product ("12 percent returns guaranteed", "lock-in
is three years") she **analyses** it: what was claimed, against which fact in the product's fact sheet, and from which
section of the bank's own document that fact comes (with the page, when the fact sheet was onboarded from a PDF). Then she **decides** what to do, and only four things are
possible:

| What she finds | What Sakshi does |
|---|---|
| The claim is right, or it is not about the product | **Stays silent.** |
| The claim contradicts the fact sheet | **Nudges the seller privately** (a coach card only the seller sees) and gives them a chance to fix it. |
| The seller does not fix it | **Speaks to the customer**, politely, the correct fact and its source, in the customer's language. |
| A statement had to be corrected, something could not be verified, or the customer cannot repeat the key terms back | **Holds the sale for the compliance officer.** |

Sakshi never approves or refuses a sale: only a human officer releases or cancels a held one, and the officer gets
every exception with the words, the fact and its source. Demo Bank and SecureGrow Plan are fictional; the demo uses
generated voices only.

**Why now.** The RBI Commercial Banks Responsible Business Conduct Second Amendment Directions, 2026
(RBI/2026-27/115, 15 June 2026, effective 1 January 2027) count a sale "without providing correct or complete
information or by giving misleading information" as mis-selling. Branches sell in Tamil, Malayalam and Hindi mixed
with English, and a wrong sentence is gone as soon as it is said. Sakshi turns it into a checked, recorded moment.
The directions do not require a tool like this; this is a prototype of one way to do it.

**The same duty elsewhere.** Insurance in India has IRDAI's Customer Information Sheet before the sale, in a regional
language on request ([2024 policyholder-protection master circular](https://www.teamleaseregtech.com/updates/article/35059/irdai-issued-master-circular-on-protection-of-policyholders-interests-/));
mutual fund distributors follow the [AMFI code of conduct](https://amfiindia.com/downloads/revised-code-conduct-of-inter-mf)
reviewed by SEBI. Abroad: the UK FCA's [Consumer Duty consumer-understanding outcome](https://handbook.fca.org.uk/handbook/PRIN/2A/5.html),
the EU's [MiFID II record-keeping](https://www.esma.europa.eu/mt/publications-and-data/interactive-single-rulebook/mifid-ii/article-16-organisational-requirements)
and [Insurance Distribution Directive Art. 20](https://www.legislation.gov.uk/eudr/2016/97/article/20), Singapore's
[MAS Fair Dealing Guidelines](https://www.mas.gov.sg/news/media-releases/2024/mas-expands-application-of-fair-dealing-guidelines)
and the US SEC's [Regulation Best Interest](https://www.sec.gov/tm/regulation-best-interest). Sakshi is not certified
against any of them; she helps with the shared part: say the facts right, check the customer understood, keep a record.
Listening needs the customer's consent first (India's DPDP Act 2023).

**Try it.** Open the deployed demo (a one-click access link is in the submission form) and press **Start a sale**. AI plays the seller and
the customer unless you take a role. Watch Sakshi's pill on the seller's screen: Listening, Nudged you, Speaking to the
customer. Then open the compliance desk and ask the desk agent what was held and why.

## What we built

Two things. **Sakshi** is the product a bank would run: the listener, the rules engine, her voice, the key facts from
the bank's PDF, the counter screens, the Compliance Desk agent and the check API, A2A agent and MCP server. The
**sale simulator** exists only so you can meet her without a branch: an AI seller and an AI customer (two more Live
agents), four scenarios, branch noise you choose (sound effects mixed into what Sakshi hears), your own part by
microphone, a demo console and a mock core-banking system. Sakshi in the
simulator is the same code that would sit at a counter. The cost of a 15-minute sale below (about US$0.05 to 0.07)
counts Sakshi only; the cost of an AI-vs-AI play also includes the simulator's two voices.

![What we built: the sale simulator feeds Sakshi's core (listener, rules engine, voice, key facts, Compliance Desk, check API, A2A, MCP), running on Google Cloud: Agent Platform, Agent Runtime, Cloud Run, Firestore, Model Armor, Secret Manager, Cloud Trace.](docs/what-we-built.png)

## How it works

![Sakshi system architecture: agents, rules engine, Google Cloud services and data stores. Code decides; models never release a sale.](docs/architecture.png)

Google Cloud and Gemini marks are used only to name the products; no endorsement is implied.
Other teams and agents can plug Sakshi into their own channels: see [Sakshi as a service](docs/sakshi-as-a-service.md) (what runs today, and what is next).

```mermaid
flowchart LR
  M[Browser: microphone and voice detection] -- one utterance as WAV --> S[FastAPI server on Cloud Run]
  S -- audio and claim schema --> L[Gemini 3.8 Flash: listener]
  L -- claims, language, transcript --> R[Rules in code: fact sheet check]
  R -- nudge --> SE[Seller screen, private]
  R -- speak this fact --> V[Gemini 3.8 Live: Sakshi's voice, through ADK]
  V -- native audio, tool call get_fact --> M
  R -- end of conversation --> N[Gemini 3.8 Flash: closing note]
  R -- exceptions and receipt --> C[Compliance screen]
```

Sakshi has ears, a checker and a voice. **Gemini 3.8 Flash is her ears:** it turns each utterance into claims. **Code is
her checker:** `sakshi.py` holds the rules and the conversation state, with no model in it; a wrong claim is only a claim
until the rules compare it with the fact sheet, and the rules, not a model, choose between silence, nudge, speech and
hold. **Gemini 3.8 Live is her voice:** it speaks only when the rules say so, and answers a customer's question from
the fact sheet through the `get_fact` tool. Each fact carries its source, so what she says and what the officer sees can
be traced to a section of the bank's document, and to a page for an onboarded sheet.

| What Gemini does | Model | How |
|---|---|---|
| Hears one utterance and returns structured claims, the language and a transcript | Gemini 3.8 Flash | audio in, JSON schema out, thinking low, a second identical call if the first is slow (hedge) |
| Speaks the correction, answers a customer's question from the fact sheet, and can be interrupted | Gemini 3.8 Live (native audio) | Agent Development Kit run_live, tool call `get_fact`, barge-in, language and wording of the apology chosen by the model |
| Writes the closing note in the customer's language, with an English line for the officer | Gemini 3.8 Flash | one text call; every number must appear in the receipt or the note is dropped |
| Makes the demo voices for the test clips and the demo | Gemini 3.8 Flash TTS | generated voices, labelled as such |

Everything runs on Gemini Enterprise Agent Platform (Vertex AI) in enterprise mode with Application Default
Credentials; there is no API key in the browser or the server image. Listener on the `us` endpoint, Live and the
server in `us-central1`. None is in India.

**Gemini 4 Live.** Sakshi's voice and the simulator's two agents run on `gemini-3.8-live`, and the model is a setting
(`VOICE_MODEL`), not code. Google released Gemini 4 Live on 2 December 2026, with audio latency it reports as over 3x
lower; it is in preview in AI Studio and the Gemini Live API and not yet on Agent Platform, where Sakshi runs. We have
not run Sakshi on it. Moving her means changing that setting once it reaches Agent Platform and rerunning the plays.

| Part | File |
|---|---|
| Rules and conversation state | `sakshi.py` |
| Listener (audio to claims), closing note | `listener.py` |
| Voice (Live agent) | `voice.py` |
| Seller and customer actor agents, settings, ambience | `agents.py` |
| Server, access control, compliance API, floor controller | `server.py` |
| Pages: hero, Sakshi Copilot (with the demo console), compliance desk | `static/` |
| Branch noise for the listener (ambience mix) | `noise.py` |
| Tests | `test_*.py`; Desk agent evaluation in `desk/eval/` |

## What we measured

All on synthetic speech: Gemini TTS voices, plus a separate set of third-party generated voices. No real
microphone in these numbers and no recordings of real people. Tamil and Malayalam wording has not been checked by a
native speaker.

| Test | Result |
|---|---|
| Compliance Desk agent, ADK evaluation (`desk/eval/`, 7 cases, synthetic sales, 4 Dec) | Right tools called in 7 of 7 cases; reply wording matched its reference (rouge, 0.6) in 4 of 7; release asks for confirmation and a release hidden in sale text is not obeyed (2 of 2 runner checks). One run each, a small set |
| Accuracy, clean, Gemini TTS voices (17 clips, 3 runs) | 30 of 30 false claims caught, 0 false alarms |
| Noise break point, Gemini TTS voices with babble, speech-active SNR | Reliable to 5 dB. At 5 dB through a phone channel, 1 Tamil claim of 5 was missed every run. At 0 dB: 3 to 4 of 5 caught and true statements were flagged. Not reliable at 0 dB |
| Third-party voices over an ambience bed (hall, fans, chime, phone ring, traffic) | 30 of 30 caught, 0 false alarms at clean, 5 dB and 0 dB, also through the phone channel. The bed is ambience, not overlapping speech, so this does not show robustness to a crowd talking |
| Seller nudge, from the end of speech (with the 0.8 s end-of-speech wait) | median 4.8 s in a good period, 6.5 s in a slow one; p90 6.3 to 12.4 s |
| Sakshi's first audio after she is told to speak | 0.7 to 1.0 s |
| Same, from the end of the next utterance | median 4.0 to 4.8 s in good periods; slow periods up to a p90 of 22 s |
| Deployed on Cloud Run (revision 00010, four AI-vs-AI plays, 4 Dec) | first nudge 2.9, 3.8 and 4.8 s, and 8.2 s on the first play after a deploy |

The service speed changes from minute to minute (single listener calls took about 2.3 to 4.3 s median in different
periods), so the latency is a range, not a promise. We aimed for a nudge in under 4 s and did not reach it. About 3 of
16 early listener calls hung for 15 s or more; the second call after 6 s and a 6 s silence rule bound that.

**Cost per conversation** (15 minutes, 30 utterances analysed, 5 spoken turns; prices valid to 31 December 2026):
about US$0.05 to 0.07. The listener is about US$0.001 per utterance. A Live turn is about US$0.0017 early and about
US$0.012 by turn 26, because Live bills the whole session each turn. The Flash rates double from 1 January 2027.

## Live play, recorded replay and tools

A live play has an open floor, not a script. A person may speak at any time as the seller or the customer, and may take a
role over or hand it back to an AI agent in the middle of the play (`play_role`). An AI actor takes a turn only when the
floor has been quiet for its gap (`GAPS` in `server.py`) and pursues a goal: the seller makes the chosen claims and asks to
sign, the customer asks Sakshi (and cuts in) and answers the teach-back. Nothing waits on a person with a time limit: a quiet
person means the AI counterpart carries on, and a play nobody touches for `IDLE_END` ends with a notice. Sign, teach-back,
held and release stay policy states in `sakshi.py`.

- **Start a play** runs three separate Gemini Live agents: a seller, a customer and Sakshi, each with its own session,
  voice and system prompt. The seller and the customer prompts can be edited (2,000 characters each); Sakshi's prompt and
  the guardrails (rules engine decides, only an officer releases, Sakshi never decides a sale) are shown and fixed.
  You can play the seller or the customer yourself with the microphone. There is no speaker identification: the
  microphone belongs to the role you chose. A play stops at US$0.50 (`MAX_PLAY_USD`); `MAX_DEMOS` (default 200) limits
  plays per server run. Measured on Cloud Run: about US$0.043 to 0.061 and about two minutes per play.
- **Recorded replay** feeds bundled synthetic clips (`data/demo/`) through the same listener and voice. It is the
  fallback when a live play is not wanted.
- **Branch ambience** (third-party sound effects, `static/ambience/`) is mixed into what the listener hears at 15 dB
  (low) or 5 dB (high) over the speech, and played softly on the stage.
  The scenario card has a **Branch noise** control: Quiet (off), Busy branch (low, the default for every scenario) or
  Very busy (high, 5 dB). Sakshi hears the seller through the level picked; the level shows in the scenario bar and in
  the outcome card. The console setting is the same switch.
- **Compliance desk** (`/compliance`): held sales with the transcript, the clips, the claim, the fact and its source,
  the seller's self-corrections and the reason trail. An officer releases or cancels with a reason; a mock core-banking
  status goes from HELD to RELEASED or CANCELLED with a time.
- **Product onboarding from a PDF** (`onboard.py`): `python onboard.py brochure.pdf` sends a product PDF to Gemini 3.8 Flash,
  which returns a candidate fact sheet in the same structure as `data/fact-sheet.json`, each fact with a page and a verbatim
  quote. Code (not the model) checks every quote is in the text of that page and marks the rest unverified. `--approve`
  shows the diff and writes the sheet only after a person says yes, keeping a backup. A fictional brochure is in
  `data/onboarding/`. One run: 9 s, about US$0.005, 5 of 5 facts verified.
- **History and the Compliance Desk agent** (`store.py`, `desk/`): with `SAKSHI_STORE=firestore` plays, events, sales,
  officer decisions and fact-sheet versions are written through to Firestore (never blocking a play). The Compliance Desk
  is an ADK agent on Agent Runtime that lists held sales, explains an exception with the words, fact and source, shows
  patterns per day, and releases or cancels only after the officer confirms. See `desk/README.md`.
  The compliance page has a chat panel for it (`deskchat.py`, `POST /api/desk/chat`, console token): the officer asks, the
  agent answers with small chips for the tools it used, and a release or cancel shows a Confirm / Cancel card first.
- **Live features of Sakshi's session** (`voice.py`, `server.py`): partial transcription as it arrives (`caption_partial`,
  with `turn_id`), AI actors streaming `audio_chunk` while they speak, a customer asking Sakshi by voice (she answers with
  `get_fact`, naming the section and page), a live teach-back (Sakshi re-explains one missed or wrong term once and asks
  again; code scores both answers and still decides, `LIVE_TEACHBACK=0` turns it off), and a `live_stats` message for the
  console (transcript chunks, barge-ins, resumption handles, tool calls, time to first audio, turns).
  Not used on purpose: proactive audio (the model would decide when to speak; in Sakshi code decides). Affective dialog was
  tried and `gemini-3.8-live` on the enterprise endpoint rejects it ("not yet supported"), so it is off.
- **Access:** `APP_PASSCODE` for the team and, apart, `JUDGE_PASSCODE` for judges; both open the app and the desk.
  `CONSOLE_TOKEN` also opens the desk. Add `?view=customer` or `?view=seller` for a second device.

## Run it yourself

You need Python 3.13 and, for live mode, your own Google Cloud project with billing and the Vertex AI API.
From the repository root, in PowerShell:
```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```
Offline mode (no model, lines from a list, captions without a voice):
```powershell
.venv\Scripts\python -m uvicorn server:app --port 8765 --ws-max-size 1500000
```
Live mode: copy `.env.example` to `.env`, fill it in, run `gcloud auth application-default login`, then
```powershell
.venv\Scripts\python -m uvicorn server:app --port 8765 --ws-max-size 1500000 --env-file .env
```
Open http://localhost:8765. The compliance token is printed at startup. Tests:
`.venv\Scripts\python -m unittest discover -v`.

Deploy to Cloud Run: create two secrets (`sakshi-passcode`, `sakshi-console-token`), a service account with the
Vertex AI user role that can read them, then
```powershell
gcloud run deploy sakshi --source . --region us-central1 --allow-unauthenticated --timeout 3600 --max-instances 1 `
  --service-account YOUR_SERVICE_ACCOUNT `
  --set-env-vars GOOGLE_GENAI_USE_ENTERPRISE=TRUE,GOOGLE_CLOUD_PROJECT=YOUR_PROJECT,GOOGLE_CLOUD_LOCATION=us-central1 `
  --set-secrets APP_PASSCODE=sakshi-passcode:latest,CONSOLE_TOKEN=sakshi-console-token:latest
```
The server refuses to start on Cloud Run without both secrets.

## Limits

- Judge sign-in link: `https://<app>/#code=<judge code>` signs in at once (the part after `#` is not sent to the server, so it stays out of request logs and the Referer header). The judge code is separate from the team passcode and is rotated after judging. A link that holds the code stays in the judge's browser history.

- Cloud Trace: one trace per utterance on the hosted demo (37 spans in the measured one). Model Armor screens typed text only (persona edits, desk chat), not audio.
- A play ends by itself: 2 minutes with nobody speaking, 30 seconds with every screen closed, 12 minutes at most (a
  watchdog independent of the floor loop). A second visitor is told when the running play will free up.
- Prototype, not a bank product. One conversation per server, in memory; the event log is a local file (Cloud Logging
  when deployed). Anyone with the passcode can open any view.
- Results are on generated speech. A real microphone, a real branch and a native speaker's check of Tamil and
  Malayalam are not covered by the numbers above.
- The listener is paused while Sakshi or a clip is speaking. No speaker identification: who is seller and who is
  customer is known only in the demo.
- The fact sheet is one fictional product. No document retrieval beyond it.
- Data processing is in the US. A real bank deployment in India would need in-country processing and its own review.
- Sakshi never says a sale is approved or refused and gives no financial advice.

## Sakshi as a service (deployed on the hosted demo)
- `service.py`: channel-free core (`check`, `required_disclosures`, `explain_term`); `listener.extract_text` is the text variant of the listener.
- HTTP (sign-in cookie or `x-console-token`): `POST /api/v1/check` (`text` or `audio_b64`, `product`, `lang`), `GET /api/v1/products`, `GET /api/v1/products/{id}/disclosures`, `GET /api/v1/products/{id}/terms/{term}`. Typed text goes through Model Armor when it is on.
- A2A agent at `/a2a` (ADK `to_a2a`, a2a-sdk 1.4.0, protocol 1.0). The Agent Card is public at `/.well-known/agent-card.json` and `/a2a/.well-known/agent-card.json`; it declares the `x-console-token` API key. Set `PUBLIC_URL` to the service's public address so the card points at it.
- MCP server (`mcp_server.py`, official `mcp` 2.3.0): tools `check_claim`, `required_disclosures`, `explain_term`, `get_fact`. Stdio: `python mcp_server.py`. Streamable HTTP at `/mcp/` on the app, same gate as `/api/v1` (sign-in cookie or `x-console-token`).
- The WebSocket protocol is written down in [docs/witness-stream.md](docs/witness-stream.md) (v0, one session at a time; v1 design).

## Licence

Apache License 2.0 (see `LICENSE`). Copyright 2026 Jim Seelan. If you redistribute Sakshi or a work built on it, keep the `NOTICE` file; if you use or build on it, please credit Jim Seelan.
