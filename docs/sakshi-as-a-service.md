# Sakshi as a service

Sakshi is a voice witness: she listens to a sale, checks every claim against the product's fact sheet, nudges the
seller privately, speaks to the customer only when the rules say so, and holds the sale for a compliance officer when a
required term was missing or wrong. **Code decides** (the rules engine); models only extract claims and speak.

This guide shows how another team, a contact centre or another agent can plug that witness into its own channel.

![Sakshi as a service: channels on the left, one Sakshi core in the middle, held sales and the Compliance Desk on the right.](sakshi-service.png)

> **Status.** "Today" means it runs in the hosted demo. "Built in code" means it is in this repo with tests but **not yet
> deployed** (the hosted demo gets it at the next deploy). "Next" means designed but **not built**.

## The three planes

| Plane | What it carries | Today | Next |
|---|---|---|---|
| **Voice** | The **Witness stream**: a WebSocket where the host sends audio per speaker and receives events (claims, verdicts, nudges, hold) and Sakshi's own audio | `/ws`, used by the app. Documented as [**Witness stream v0**](witness-stream.md) (one play at a time, app-shaped events) | **v1**: concurrent sessions, a tenant id, a stable event schema, per-tenant keys |
| **Agent and control** | Calls that need an answer, not a conversation | Built in code, not yet deployed: `POST /api/v1/check` (a line of text or a short clip in; claims with verdicts, the true fact and page, a private note for the seller and what Sakshi would tell the customer out), `GET /api/v1/products`, `GET /api/v1/products/{id}/disclosures`, `GET /api/v1/products/{id}/terms/{term}` (product id `securegrow-plan`). An **A2A agent** "Sakshi checks": JSON-RPC at `/a2a`, public Agent Card at `/.well-known/agent-card.json` (protocolVersion 1.0, JSONRPC binding, skills `check_claim`, `required_disclosures`, `explain_term`; auth is the `x-console-token` header). An **MCP server**: tools `check_claim`, `required_disclosures`, `explain_term`, `get_fact`, over stdio (`python mcp_server.py`) and streamable HTTP at `/mcp/`. All behind the same sign-in or console-token gate | A `witness_conversation` skill; an Agent Registry entry; per-tenant keys |
| **Back office** | What happens after a hold | Held sales in Firestore, then the **Compliance Desk** (ADK agent on Agent Runtime); a release needs the officer's confirmation | The same records for every channel, with a tenant id |

All three planes run on one core. The core takes a turn (`speaker`, text or audio, language, time) plus a product and
returns `claim`, `verdict` (match, missing or conflict, with the fact and its page), `nudge_seller`, `tell_customer`,
`disclosure_status` and `hold` or `release`. Who acts on `tell_customer` depends on the channel: Sakshi speaks only where
she has an audio leg; elsewhere the host shows it or reads it out.

## Wiring recipes

**Branch tablet (today).** The app in this repo is the reference client: a seller and a customer on one device, the
nudge card for the seller, Sakshi's voice for the customer, held sales on the Compliance page.

**Contact centre (next).** Send each speaker's audio, or the interim transcripts from CCAI or SIPREC, into the Witness
stream (v1). Show the nudge as a coach card in the agent desktop (Agent Assist custom UI module); Sakshi speaks only if
the call has a leg for her, otherwise the host plays or shows `tell_customer`. Held sales land in the same Desk. Not
tried against a real contact centre yet.

**AI voice or chat bot (next).** Two uses. Before the bot says a line, call `/api/v1/check` (built in code) with the draft: it returns
allow, or the fix with the fact and page. During the call, stream the bot's speech and the customer's reply to the
Witness stream so Sakshi witnesses the bot's own words. Live bots need the check to fit their latency budget; the
listener's speed on text is not measured yet.

**Orchestrator agent over A2A (built in code; Registry entry next).** An orchestrator agent delegates "check this claim", "required disclosures" or "explain this term" to Sakshi's agent, found through its Agent Card. Any MCP-capable agent can call the same four tools instead. It receives the same verdicts and
holds as every other channel.

## Rules in every channel

- **Consent and notice.** The customer is told a compliance witness is present; no channel joins silently.
- **Fail closed.** If Sakshi is unreachable or a turn could not be checked, the host marks the conversation
  **unwitnessed** and the sale goes to review. It must never look witnessed.
- **Hosts cannot change rules or skip a hold.** They receive verdicts. Only the Compliance Desk releases, with the
  officer's confirmation.
- **One audit trail.** Every channel writes the same sale record, so the Desk works unchanged.
- **Tenancy.** Fact sheets, records and keys belong to one bank; the tenant id is on every record and every call (*next*).

## Today versus next

| | State |
|---|---|
| Rules engine, fact sheet with pages, listener, Sakshi's voice, held sales, Compliance Desk on Agent Runtime, PDF onboarding with human approval | **Today** |
| Witness stream **v0** (`/ws`) as used by the app | **Today** (single play at a time) |
| Channel-free core (`service.py`), `POST /api/v1/check`, `GET /api/v1/products/{id}/disclosures`, A2A agent with Agent Card at `/a2a` | **Built in code, not yet deployed** (the hosted demo does not have it until the next deploy) |
| Witness stream **v1**, tenants and keys, contact-centre and bot adapters, Agent Registry entry | **Next** |
| MCP server (`check_claim`, `required_disclosures`, `explain_term`, `get_fact`; stdio and `/mcp`) | **Built in code, not yet deployed** (`mcp_server.py`; HTTP at `/mcp/`) |
| Meeting-bot participants, messaging (WhatsApp) adapters | **Not planned yet** |

Design background: [architecture.png](architecture.png) shows the app itself.
