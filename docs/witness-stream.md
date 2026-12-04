# Witness stream v0

The WebSocket the Sakshi app uses, written down so a host app can join as a channel. It is **v0**: it works, but it is
shaped by the app and it runs **one session at a time**. The server keeps the conversation in module globals
(`server.py`: one `session`, one play, one set of actors), so a second play cannot run beside the first and there is no
tenant. v1 (below) is designed, not built.

## Connect
`GET /ws?view=<audience>` as a WebSocket. `view` is one of `stage`, `seller`, `customer`, `compliance`; it decides which
events you receive (see Audiences). The browser origin must match the host. Auth is the same as the site: the sign-in
cookie. Messages are JSON text, at most 1.5 MB each (about 30 s of 16 kHz mono WAV as base64). On connect the server
sends `{"type":"state", ...}`, and for a finished sale the `receipt` and `summary`.

## You send
| `type` | Fields | Meaning |
|---|---|---|
| `start_play` | `settings` (roles `ai`/`me`, language, claims, prompts) | Start a conversation. Roles marked `me` are played by people through the host |
| `consent` | | Start a plain listening session (people on both sides; no AI actors) |
| `utterance` | `who` (`seller`/`customer`), `wav_b64` (16 kHz mono 16-bit WAV, at most 30 s), `label?` | One finished utterance of a person. Only roles marked `me` are accepted in a play |
| `speech_start`, `speech_cancelled` | | A person began or abandoned speaking, so Sakshi does not talk over them |
| `ask_start`, `audio`, `ask_stop` | `audio`: `pcm_b64` (16 kHz mono 16-bit PCM, 100 ms chunks) | The customer asks Sakshi by voice, streamed |
| `play_role` | `role`, `who` | Hand a role to a person or an AI during the play |
| `ready_to_sign`, `teach_back_done` | | The seller is ready to sign; the customer has finished the teach-back |
| `stop` | | End the conversation now |

## You receive
| `type` | Fields (main) | Who gets it |
|---|---|---|
| `state` | `state` (`idle`, `listening`, `nudged`, `teach_back`, `held`, `released`, `cancelled`, `stopped`), `reason` | all |
| `play` | `mode`, `humans`, `language`, `terms[]` (topic, label, say, required, page, quote), `sheet`, `cap` | stage |
| `heard` | `who`, `text`, `id`, `phase` | stage, seller, compliance |
| `claim` | `topic`, `verdict` (`ok`/`contradiction`/`unverifiable`), `quote` | stage, compliance |
| `nudge` | `topic`, `quote`, `fact`, `source`, `page` | **seller only** (private) |
| `corrected` | `topic` | seller, compliance: the seller fixed it, Sakshi stays silent |
| `speak` | `text`, `why`, `topic` | customer: what Sakshi says |
| `audio_chunk` | `who`, `turn_id`, `pcm_b64` (24 kHz mono 16-bit) | stage, customer: speech of an AI actor or of Sakshi, as it is made |
| `audio` | `pcm_b64` | stage, customer: Sakshi's spoken line |
| `caption_partial`, `spoken`, `asked` | text so far / final text | stage, customer |
| `core` | the disclosure status: which required terms were stated, which are missing | stage, compliance |
| `exception`, `receipt`, `summary` | the hold, its reason, the closing note | compliance (and customer for `receipt`) |
| `latency`, `cost`, `live_stats`, `trace`, `notice` | measurements, a trace id, plain messages | stage |

Mapping to the host's words: **claim** = `claim`; **verdict** = its `verdict`; **nudge_seller** = `nudge`;
**tell_customer** = `speak` plus the `audio`/`audio_chunk` that carry Sakshi's voice; **disclosure_status** = `core`;
**hold / release** = `state` `held`/`released` plus `receipt`. A release or cancel is never sent over this stream: an
officer decides through the Compliance Desk (`POST /api/decision`, console token).

## Joining as a channel
A contact-centre or meeting host opens the socket with `view=stage` and, for the customer's screen or speaker,
`view=customer`. It sends each speaker's finished utterance as `utterance` with the right `who`, and plays back `audio` /
`audio_chunk` PCM to the customer side only. The seller's private `nudge` goes to the seller's screen, never the customer's.
For a turn that needs an answer rather than a conversation, use `POST /api/v1/check` or the A2A agent instead.

## Limits of v0
One session at a time; a second `start_play` is answered with a `notice`. The audience is chosen by the client with no
per-view sign-in. Event names and fields can change. Audio from the host is one stream per role, not per participant.

## v1 design (not built)
- **Session object.** Move the module globals of `server.py` (session, play state, actors, timers, cost) into one
  `Conversation` object created per call; the socket handler looks it up by id. The rules engine (`sakshi.Session`) and
  the listener already hold no global state, so they are reused as they are.
- **Tenant id.** Each conversation belongs to a tenant, which carries its fact sheets, passcode or API key, cost cap and
  the Firestore collection prefix. Held sales are stored per tenant.
- **Per-speaker audio channels.** `/v1/stream?conversation=<id>&role=<seller|customer|agent_n>` opens one audio channel per
  speaker, so a contact-centre call with two legs, or a branch with two microphones, sends each stream separately and
  the server needs no `who` guess. Events carry the conversation id and a monotonically increasing sequence number so a
  client can resume.
- **Stable schema.** The event table above, with versioned names, published as JSON Schema.
- **Cost of the move.** Live agents stay on Cloud Run (Agent Runtime streaming is Preview with a 10-minute limit); the
  change is mainly isolating state, then autoscaling by conversation instead of pinning to one instance.
