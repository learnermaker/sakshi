"""Model Armor screening of typed text (a persona prompt edit, a desk chat message). Off unless MODEL_ARMOR_TEMPLATE is set.
Fails closed: if the service cannot be asked, the text is refused. Audio and transcripts are never screened here."""
import logging
import os

import httpx

import deskchat

REFUSAL = "That text looks like an attempt to override the rules, so it was not used. Please rephrase it."
UNAVAILABLE = "The text safety check is not available right now, so the text was not used. Please try again."


def enabled():
    return bool(os.environ.get("MODEL_ARMOR_TEMPLATE"))


def url():
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
    loc = os.environ.get("MODEL_ARMOR_LOCATION", "us-central1")
    return (f"https://modelarmor.{loc}.rep.googleapis.com/v1/projects/{project}/locations/{loc}"
            f"/templates/{os.environ['MODEL_ARMOR_TEMPLATE']}:sanitizeUserPrompt")


async def check(text, post=None):
    """None when the text may be used, else the plain message to show. `post(url, body)` is the seam tests replace."""
    if not enabled() or not text or not text.strip():
        return None
    try:
        if post is None:
            import asyncio
            headers = {"Authorization": "Bearer " + await asyncio.to_thread(deskchat._token)}
            async with httpx.AsyncClient() as client:
                r = await client.post(url(), json={"userPromptData": {"text": text[:4000]}}, headers=headers, timeout=10)
            r.raise_for_status()
            data = r.json()
        else:
            data = await post(url(), {"userPromptData": {"text": text[:4000]}})
        state = data["sanitizationResult"]["filterMatchState"]
    except Exception:
        logging.warning("model armor check failed; refusing the text", exc_info=True)
        return UNAVAILABLE
    return None if state == "NO_MATCH_FOUND" else REFUSAL if state == "MATCH_FOUND" else UNAVAILABLE
