"""Chat with the deployed Compliance Desk agent (ADK on Agent Runtime) over REST. The agent asks for confirmation before any
release or cancel; the officer's click is sent back as a function_response."""
import asyncio
import json
import os

import google.auth
import google.auth.transport.requests
import httpx

RESOURCE = os.environ.get("DESK_RESOURCE", "projects/823775248620/locations/us-central1/reasoningEngines/627398102361309184")
BASE = "https://us-central1-aiplatform.googleapis.com/v1/" + RESOURCE
USER = "officer"
_creds = None


def _token():
    global _creds
    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        _creds.refresh(google.auth.transport.requests.Request())
    return _creds.token


async def _post(client, path, body):
    headers = {"Authorization": "Bearer " + await asyncio.to_thread(_token)}
    r = await client.post(BASE + path, json=body, headers=headers, timeout=120)
    r.raise_for_status()
    return r


async def new_session(client):
    r = await _post(client, ":query", {"class_method": "async_create_session", "input": {"user_id": USER}})
    return r.json()["output"]["id"]


def events_of(text):
    """Events from a streamQuery body: one JSON object per line, optionally prefixed 'data:'."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def summarise(events):
    """text pieces, tool-call names, and the pending confirmation (if any) from agent events."""
    text, tools, confirm = [], [], None
    for ev in events:
        for part in (ev.get("content") or {}).get("parts", []):
            call = part.get("function_call") or part.get("functionCall")
            if part.get("text"):
                text.append(part["text"])
            elif call and call.get("name") == "adk_request_confirmation":
                orig = (call.get("args") or {}).get("originalFunctionCall") or {}
                confirm = {"id": call.get("id"), "tool": orig.get("name"), "args": orig.get("args") or {}}
            elif call:
                tools.append(call.get("name"))
    return {"text": text, "tools": tools, "confirm": confirm}


async def chat(message, session_id=None, confirm=None, engine=None):
    """One officer turn. `engine(client, session_id, content)` is the seam tests replace."""
    async with httpx.AsyncClient() as client:
        session_id = session_id or await new_session(client)
        if confirm:
            content = {"role": "user", "parts": [{"function_response": {"id": confirm["id"], "name": "adk_request_confirmation",
                                                                         "response": {"confirmed": bool(confirm["ok"])}}}]}
        else:
            content = message
        events = await (engine or stream)(client, session_id, content)
    return {"session_id": session_id, **summarise(events)}


async def stream(client, session_id, content):
    r = await _post(client, ":streamQuery?alt=sse", {"class_method": "async_stream_query",
                                                    "input": {"user_id": USER, "session_id": session_id, "message": content}})
    return events_of(r.text)
