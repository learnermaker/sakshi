"""Compliance Desk tools: read the Firestore history, decide only through the server's own decision endpoint."""
import logging
import os
from pathlib import Path

import httpx

import store

log = logging.getLogger("sakshi.desk")

SERVER_URL = os.environ.get("SAKSHI_SERVER_URL", "http://127.0.0.1:8080")
NOTE = {"error": "The history store is not available right now, so I cannot answer from records."}


def _token():
    """Console token: env first, else Secret Manager (secret named in DESK_TOKEN_SECRET). Never logged or returned."""
    if os.environ.get("CONSOLE_TOKEN"):
        return os.environ["CONSOLE_TOKEN"]
    secret = os.environ.get("DESK_TOKEN_SECRET")
    if not secret:
        raise RuntimeError("no console token configured")
    from google.cloud import secretmanager
    name = secret if "/" in secret else f"projects/{os.environ['GOOGLE_CLOUD_PROJECT']}/secrets/{secret}/versions/latest"
    return secretmanager.SecretManagerServiceClient().access_secret_version(name=name).payload.data.decode().strip()


def _brief(sale):
    return {"sale_id": sale["sale_id"], "account": sale.get("account"), "at": sale.get("at"), "reason": sale.get("reason"),
            "misstated": sale.get("misstated", []), "open_exceptions": [e.get("topic") for e in sale.get("exceptions", []) if e.get("status") == "open"]}


def list_held_sales(since: str = "") -> dict:
    """List the sales that are held and waiting for an officer, newest first.

    Args:
        since: ISO date or time to start from, for example 2026-12-03. Empty means the last 24 hours.
    """
    try:
        return {"held": [_brief(s) for s in store.list_held(since or None)]}
    except Exception:
        log.exception("store read failed")
        return NOTE


def explain_sale(sale_id: str) -> dict:
    """Explain one sale: what was said, the true fact and its source for each exception, what the seller corrected,
    the reason trail, the closing note and any earlier officer decisions.

    Args:
        sale_id: The sale id from list_held_sales, or the account such as DEMO-0003.
    """
    try:
        sale = store.get_sale(sale_id)
        if sale is None:
            held = {s["account"]: s for s in store.list_held(None, 200) if s.get("account")}
            sale = held.get(str(sale_id).upper())
    except Exception:
        log.exception("store read failed")
        return NOTE
    if sale is None:
        return {"error": f"No sale found for {sale_id}."}
    receipt = sale.get("receipt") or {}
    return {**_brief(sale), "state": sale["state"],
            "exceptions": [{"topic": e.get("topic"), "said": e.get("quote"), "true_fact": e.get("fact"), "source": e.get("source"), "action": e.get("action"), "status": e.get("status")}
                           for e in sale.get("exceptions", [])],
            "corrected_by_seller": receipt.get("corrected_by_seller", []), "corrected_by_sakshi": receipt.get("corrected_by_sakshi", []),
            "trail": sale.get("trail", []), "closing_note": sale.get("note", ""), "decisions": sale.get("decisions", [])}


def misstatement_patterns(since: str = "") -> dict:
    """Which product topics were misstated, counted per day.

    Args:
        since: ISO date or time to start from. Empty means the last 24 hours.
    """
    try:
        return {"per_day": store.patterns(since or None)}
    except Exception:
        log.exception("store read failed")
        return NOTE


def decide_sale(sale_id: str, action: str, reason: str) -> dict:
    """Release or cancel a held sale. A person must confirm first; this runs only after the officer says yes.

    Args:
        sale_id: The sale id or account (for example DEMO-0003).
        action: "release" or "cancel".
        reason: The officer's reason, at least three characters.
    """
    if action not in ("release", "cancel") or len(reason.strip()) < 3:
        return {"error": "Give action release or cancel and a reason of at least three characters."}
    sale = explain_sale(sale_id)
    if "error" in sale:
        return sale
    if sale["state"] != "held":
        return {"error": f"That sale is {sale['state']}, not held."}
    try:
        sale = store.get_sale(sale["sale_id"])
    except Exception:
        log.exception("store read failed")
        return NOTE
    if not sale.get("server_id"):
        return {"error": "That sale has no live record on the server (it ended before the last deployment), so it cannot be decided from here."}
    try:
        done = httpx.post(f"{SERVER_URL}/api/sales/{sale['server_id']}/decision", json={"decision": action, "reason": reason.strip()},
                          headers={"X-Console-Token": _token()}, timeout=15)
    except Exception:
        return {"error": "Could not reach the sales server."}
    if done.status_code != 200:
        return {"error": f"The server refused ({done.status_code}). Only a held sale on the running server can be decided."}
    return {"ok": True, "sale_id": sale["sale_id"], "now": done.json().get("state")}
