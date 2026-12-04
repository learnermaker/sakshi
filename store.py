"""Write-through history in Firestore (Native, default database): plays, events, sales, officer decisions, fact-sheet versions.
The server keeps its in-memory state; this module only records and reads back. It must never break a play:
every write is fire-and-forget on a worker thread with a timeout, failures are logged, and the whole module is off
unless SAKSHI_STORE=firestore. Reads are blocking (call them from a thread, or from the desk agent).
Collections: plays/{play_id} (+ events/{n}), sales/{sale_id} (+ decisions/{n}), sheets/{n}. sale_id is a string, unique across
deployments (the server's integer sale id restarts at 1 on every deploy, so it is stored as server_id, not used as the key).
"""
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

log = logging.getLogger("sakshi.store")
TIMEOUT = float(os.environ.get("SAKSHI_STORE_TIMEOUT", "5"))
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="store")
_client = None
_lock = threading.Lock()
_counter = iter(range(1, 10**9))


def enabled():
    return os.environ.get("SAKSHI_STORE", "").lower() == "firestore"


def _db():
    global _client
    with _lock:
        if _client is None:
            from google.cloud import firestore  # imported late: not needed when the store is off
            _client = firestore.Client(project=os.environ.get("SAKSHI_PROJECT_ID") or os.environ.get("GOOGLE_CLOUD_PROJECT"))  # Agent Runtime sets the project NUMBER, which Firestore rejects
        return _client


def now():
    return datetime.now(timezone.utc)


def _write(fn):
    """Run fn(db) on a worker thread; log any failure. Returns immediately (None when the store is off)."""
    if not enabled():
        return None

    def run():
        try:
            fn(_db())
        except Exception:
            log.warning("store write failed", exc_info=True)
    return _pool.submit(run)


def _seq():
    return f"{time.time_ns()}-{next(_counter)}"  # sortable event/decision ids


def record_play(play_id, settings, agents):
    data = {"play_id": str(play_id), "at": now(), "settings": settings, "agents": agents}
    return _write(lambda db: db.collection("plays").document(str(play_id)).set(data, timeout=TIMEOUT))


def record_event(play_id, event):
    """event: any dict (kind, who, text, claims, nudge, cost, latency_s ...). Stored under plays/{play_id}/events."""
    data = {**event, "at": now()}
    return _write(lambda db: db.collection("plays").document(str(play_id)).collection("events").document(_seq()).set(data, timeout=TIMEOUT))


def record_outcome(play_id, outcome, receipt, note="", server_id=None, account=None, exceptions=None, trail=None):
    """The sale of a play ends: held, released or cancelled. Creates sales/{play_id} (the desk reads these).
    receipt is Session.receipt(); exceptions and trail are the server's lists; server_id and account are DEMO-000X."""
    claims = (receipt or {}).get("claims", [])
    data = {"sale_id": str(play_id), "play_id": str(play_id), "at": now(), "state": outcome, "receipt": receipt, "note": note,
            "reason": (receipt or {}).get("reason", ""), "server_id": server_id, "account": account,
            "exceptions": exceptions or [], "trail": trail or [],
            "misstated": sorted({c["topic"] for c in claims if c.get("verdict") == "contradiction"})}
    return _write(lambda db: db.collection("sales").document(str(play_id)).set(data, merge=True, timeout=TIMEOUT))


def record_decision(sale_id, action, reason, officer):
    """An officer released or cancelled a held sale: audit entry plus the sale's new state."""
    entry = {"sale_id": str(sale_id), "action": action, "reason": reason, "officer": officer, "at": now()}
    state = "released" if action == "release" else "cancelled"

    def go(db):
        sale = db.collection("sales").document(str(sale_id))
        sale.collection("decisions").document(_seq()).set(entry, timeout=TIMEOUT)
        sale.set({"state": state, "decision": entry}, merge=True, timeout=TIMEOUT)
    return _write(go)


def record_sheet_version(sheet, approved_by):
    data = {"sheet": sheet, "approved_by": approved_by, "at": now()}
    return _write(lambda db: db.collection("sheets").document(_seq()).set(data, timeout=TIMEOUT))


def _since(since):
    """since: None (last 24 h), a datetime, or an ISO date/time string."""
    if since is None:
        return now() - timedelta(hours=24)
    if isinstance(since, str):
        since = datetime.fromisoformat(since)
    return since if since.tzinfo else since.replace(tzinfo=timezone.utc)


def _plain(doc):
    data = doc.to_dict() or {}
    return {k: (v.isoformat(timespec="seconds") if isinstance(v, datetime) else v) for k, v in data.items()}


def list_held(since=None, limit=50):
    """Sales still held since `since`, newest first. Raises if the store is off or unreachable (the caller says so)."""
    if not enabled():
        raise RuntimeError("SAKSHI_STORE is not firestore")
    docs = _db().collection("sales").where("at", ">=", _since(since)).order_by("at", direction="DESCENDING").limit(limit * 4).get(timeout=TIMEOUT)
    return [s for s in map(_plain, docs) if s["state"] == "held"][:limit]  # filtered here so no composite index is needed


def get_sale(sale_id):
    if not enabled():
        raise RuntimeError("SAKSHI_STORE is not firestore")
    doc = _db().collection("sales").document(str(sale_id)).get(timeout=TIMEOUT)
    if not doc.exists:
        return None
    sale = _plain(doc)
    sale["decisions"] = [_plain(d) for d in doc.reference.collection("decisions").order_by("at").get(timeout=TIMEOUT)]
    return sale


def patterns(since=None):
    """Misstated topics counted per day: {"2026-12-03": {"lock_in": 2, ...}, ...} over all sales since `since`."""
    if not enabled():
        raise RuntimeError("SAKSHI_STORE is not firestore")
    out = {}
    for doc in _db().collection("sales").where("at", ">=", _since(since)).get(timeout=TIMEOUT):
        sale = doc.to_dict()
        day = sale["at"].astimezone(timezone.utc).date().isoformat()
        for topic in sale.get("misstated", []):
            out.setdefault(day, {}).setdefault(topic, 0)
            out[day][topic] += 1
    return out
