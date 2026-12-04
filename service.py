"""Sakshi as a service: the checks without a channel. A host app sends a turn (text or audio) and gets claims, verdicts
with the fact and page, what to tell the seller privately and what to tell the customer. Code decides (sakshi.judge);
the listener model only extracts. No session, no state: one call, one answer."""
import re

import listener
import sakshi


class UnknownProduct(KeyError):
    pass


def _slug(name):
    return re.sub(r"[^a-z0-9]+", "-", re.sub(r"\(.*?\)", "", name).lower()).strip("-")


def sheet_for(product):
    """The live fact sheet of a product id (v0: one product, the approved or default sheet)."""
    if product and product != _slug(sakshi.SHEET["product"]):
        raise UnknownProduct(product)
    return sakshi.SHEET


def products():
    return [{"id": _slug(sakshi.SHEET["product"]), "name": sakshi.SHEET["product"], "bank": sakshi.SHEET["bank"]}]


def _term(sheet, topic):
    fact = sheet["facts"][topic]
    evidence = fact.get("evidence", {})
    return {"topic": topic, "label": fact["source"], "say": fact["say"], "page": evidence.get("page"),
            "quote": evidence.get("quote"), "required": topic in sheet["required_disclosures"]}


def required_disclosures(product=None):
    sheet = sheet_for(product)
    return [_term(sheet, t) for t in sheet["required_disclosures"] if t in sheet["facts"]]


def explain_term(product, term):
    """The fact for one term, as Sakshi would give it. Raises KeyError for a term the sheet does not have."""
    sheet = sheet_for(product)
    if term not in sheet["facts"]:
        raise KeyError(term)
    return _term(sheet, term)


def verdicts(claims, product=None):
    """Claims from the listener -> one verdict each, plus the private note and the customer line they lead to."""
    sheet = sheet_for(product)
    out = {"claims": [], "nudge_seller": [], "tell_customer": [], "disclosed": []}
    for claim in claims:
        verdict = sakshi.judge(claim, sheet["facts"])
        topic = claim.get("topic")
        entry = {"topic": topic, "quote": claim.get("quote", ""), "verdict": verdict}
        if topic in sheet["facts"]:
            entry["fact"] = _term(sheet, topic)
        out["claims"].append(entry)
        if verdict == "ok" and topic not in out["disclosed"]:
            out["disclosed"].append(topic)
        if verdict == "contradiction":
            out["nudge_seller"].append({"topic": topic, "quote": entry["quote"], "say": entry["fact"]["say"], "page": entry["fact"]["page"]})
            # what Sakshi says to the customer only if the seller has not corrected it: the host owns the timing
            out["tell_customer"].append({"topic": topic, "say": entry["fact"]["say"], "page": entry["fact"]["page"]})
    out["missing"] = [t["topic"] for t in required_disclosures(product) if t["topic"] not in out["disclosed"]]
    return out


async def check(text=None, audio=None, product=None, lang="", client=None):
    """One turn in (text, or WAV bytes), verdicts out. The text and audio paths share the prompt, schema and rules."""
    sheet_for(product)  # fail early on an unknown product
    if audio:
        heard = await listener.extract(audio, client)
    elif text:
        heard = await listener.extract_text(text, client, lang)
    else:
        raise ValueError("send text or audio")
    return {"transcript": heard["transcript"], "language": heard["language"], **verdicts(heard["claims"], product),
            "tokens": heard["tokens"]}
