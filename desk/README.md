# Sakshi Compliance Desk (ADK agent on Agent Runtime)

Reads the Firestore history (`store.py`) for a human compliance officer: held sales, an explanation with the seller's words,
the true fact and its source, and misstatement patterns per day. It never decides alone: `decide_sale` is an ADK
`FunctionTool(require_confirmation=True)`, so the run stops with an `adk_request_confirmation` event until the officer confirms.
On confirm it calls the server's `POST /api/sales/{server_id}/decision` with the console token read from Secret Manager
(`sakshi-console-token`, never in code). Sales from before the last redeploy have no live record on the server and are refused.

- **Resource:** `projects/823775248620/locations/us-central1/reasoningEngines/627398102361309184` (project `sakshi007`),
  runtime identity `sakshi-desk@sakshi007.iam.gserviceaccount.com` (Firestore user, Vertex AI user, Secret Accessor; staging
  bucket `gs://sakshi007-desk-staging`). Sessions: Agent Platform managed sessions.
- **Deploy / update** (from `prototype/`, ~3 min, stages a clean folder so no project `.env` travels):
  `python desk/deploy.py` (new) or `python desk/deploy.py --update 627398102361309184`. The adk CLI ends with a
  harmless "charmap" print error on Windows after "Deployed to Agent Platform".
- **Smoke test (4 Dec):** one fictional held sale was seeded, the agent was asked "What was held today and why?"
  (got the sale with said / true fact / source `Lock-in`), then "Release DEMO-0007" (stopped at the confirmation request;
  nothing was released), and the seed was removed.
- **Gotchas found:** 3.8 Flash is not served in us-central1, so the agent's model is pinned to location `us` (as `listener.py`);
  Agent Runtime sets the project *number* which Firestore rejects, so `SAKSHI_PROJECT_ID=sakshi007` is passed.
- **Cost estimate (not verified on a bill):** config is 1 vCPU / 1 GiB, max 2 instances, `min_instances` 0 in
  `.agent_engine_config.json` (whether Agent Runtime honours 0 was not checked), so idle cost should be near zero; model
  tokens are the main cost (about 3 to 5k in, under 1k out per question, roughly US$0.005 on 3.8 Flash). Firestore is inside
  the free tier at demo volume.

## For Coder: desk chat in the server
`POST /api/desk/chat` (console token) with `{"message": str, "session_id": str|null, "confirm": null|{"id": str, "ok": bool}}`.
Server: `import vertexai; app = vertexai.Client(project="sakshi007", location="us-central1").agent_engines.get(name=RESOURCE)`
(`pip` needs `google-cloud-aiplatform[agent_engines]`; or call the REST `:streamQuery`). Create a session once
(`await app.async_create_session(user_id="officer")["id"]`), then `async for ev in app.async_stream_query(user_id="officer",
session_id=..., message=...)`. Return `{"session_id", "text": [...], "confirm": null | {"id", "tool": "decide_sale", "args"}}`:
text comes from `ev["content"]["parts"][i]["text"]`; a part with `function_call.name == "adk_request_confirmation"` carries
`id` and `args.originalFunctionCall` (show "Release DEMO-0007: reason?" with Confirm / Cancel). To confirm, send a message whose
part is a function_response `{id, name: "adk_request_confirmation", response: {"confirmed": true|false}}`.
UI panel on the desk page: chat log, input, suggestion chips ("What was held today and why?", "Which topics are misstated?"),
and an inline confirmation card with the sale, action and reason and two buttons; show tool calls as small chips (list_held_sales,
explain_sale) so the judge sees the agent working.
