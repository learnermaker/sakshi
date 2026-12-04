"""Claim rules and conversation state for Sakshi. No network, no model: code judges, the app decides."""
import json
from pathlib import Path

DATA = Path(__file__).with_name("data")
SHEET = json.loads((DATA / "fact-sheet.json").read_text(encoding="utf-8"))
MIN_CONFIDENCE = 0.6


def reload_sheet():
    """Read the fact sheet again after an approved onboarding. SHEET is updated in place, so the rules, get_fact and every
    new Session (all of which hold this object) see the new facts."""
    new = json.loads((DATA / "fact-sheet.json").read_text(encoding="utf-8"))
    facts = SHEET["facts"]  # judge() holds this very dict as its default
    facts.clear()
    facts.update(new.pop("facts"))
    SHEET.update(new, facts=facts)

EVERYONE = ("stage", "customer", "seller", "compliance")
AUDIT = ("stage", "compliance")  # claim marks and exceptions
NUDGE = ("stage", "seller")      # never the customer
RECEIPT = ("stage", "customer", "compliance")
ENDED = ("held", "released", "cancelled")

TEACH_BACK_PROMPT = ("Before you sign, please tell me in your own words: can the returns change, "
                     "how long is the money locked in, and what charges apply?")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def judge(claim, facts=SHEET["facts"]):
    """'contradiction', 'ok' or 'unverifiable'. The claim is model output, so every type is checked."""
    topic, assertion, confidence = claim.get("topic"), claim.get("assertion"), claim.get("confidence", 0)
    if not (isinstance(topic, str) and topic in facts and isinstance(assertion, dict)
            and _is_number(confidence) and confidence >= MIN_CONFIDENCE):
        return "unverifiable"
    fact, checked = facts[topic], False
    for key, said in assertion.items():
        if said is None or key in ("source", "say") or key not in fact:
            continue
        true = fact[key]
        if not (isinstance(said, bool) if isinstance(true, bool) else _is_number(said)):
            return "unverifiable"
        if said != true:
            return "contradiction"
        checked = True
    return "ok" if checked else "unverifiable"


def _msg(to, kind, **fields):
    return {"to": to, "type": kind, **fields}


class Session:
    """One conversation. Every method returns the messages to publish."""
    reteach = False  # live teach-back: Sakshi re-explains a missed term once and asks again; the server switches it on

    def __init__(self, sheet=SHEET):
        self.sheet, self.facts = sheet, sheet["facts"]
        self.required = sheet["required_disclosures"]
        self.state, self.reason = "idle", ""
        self.pending = {}  # topic -> quote, nudged and not yet corrected
        self.claims, self.corrected, self.exceptions = [], [], []
        self.disclosed, self.restated = set(), set()
        self.unverified = False
        self.reasked = False  # the one re-explanation of the teach-back has been spoken

    # -- events ---------------------------------------------------------
    def consent(self):
        if self.state == "held":
            return []  # a held sale can only be decided by compliance
        if self.state not in ("idle", "stopped", "released", "cancelled"):
            return []
        self.__init__(self.sheet)
        return self._move("listening")

    def stop(self):
        """Consent withdrawn. A finished or held sale keeps its outcome."""
        if self.state in ENDED or self.state == "idle":
            return []
        self.pending = {}
        return self._move("stopped")

    def utterance(self, claims):
        if self.state == "teach_back":
            return self._teach_back(claims)
        if self.state not in ("listening", "nudged"):
            return []
        out, previous, self.pending, ok_topics = [], self.pending, {}, set()
        for claim in claims:
            verdict = self._record(claim, out)
            if verdict == "ok":
                ok_topics.add(claim["topic"])
                self.disclosed.add(claim["topic"])
            elif verdict == "contradiction":
                self.pending[claim["topic"]] = str(claim.get("quote", ""))
        for topic, quote in previous.items():
            if topic in ok_topics and topic not in self.pending:
                self.corrected.append(topic)
                out.append(_msg(NUDGE + ("compliance",), "corrected", topic=topic))
            else:
                self.pending.pop(topic, None)  # speak once, do not also nudge again
                out += self._correct(topic, quote)
        for topic, quote in self.pending.items():
            out.append(_msg(NUDGE, "nudge", topic=topic, quote=quote,
                            fact=self.facts[topic]["say"], source=self.facts[topic]["source"],
                            page=self.facts[topic].get("evidence", {}).get("page")))
        return out + self._move("nudged" if self.pending else "listening")

    def timeout(self, apology=True):
        """Silence after a nudge: speak. At signing nobody is being interrupted, so no apology."""
        if self.state != "nudged":
            return []
        out = []
        for topic, quote in self.pending.items():
            out += self._correct(topic, quote, apology)
        self.pending = {}
        return out + self._move("listening")

    def ready_to_sign(self):
        if self.state not in ("listening", "nudged"):
            return []
        out = self.timeout(apology=False)
        for topic in self.required:
            if topic not in self.disclosed:
                self.disclosed.add(topic)
                out.append(self._say("Before you sign: " + self.facts[topic]["say"], topic, "missing term"))
        out.append(self._say(TEACH_BACK_PROMPT, None, "teach-back"))
        return out + self._move("teach_back")

    def teach_back_done(self):
        if self.state != "teach_back":
            return []
        missing = [t for t in self.required if t not in self.restated]
        if self.reteach and missing and not self.reasked:
            return [self._reexplain(missing[0])]
        return self._finish()

    def _reexplain(self, topic):
        """Sakshi says the true term again and asks once more. Only the fact sheet's words; code still scores the answer."""
        self.reasked = True
        return self._say("Let me say that part again. " + self.facts[topic]["say"] + " Please tell me once more, in your own words.", topic, "re-explain")

    def listener_failed(self):
        if self.state not in ("listening", "nudged", "teach_back"):
            return []
        self.unverified = True
        return [_msg(EVERYONE, "notice", text="I could not check that. Please confirm in writing.")]

    def decide(self, decision):
        if self.state != "held" or decision not in ("release", "cancel"):
            return []
        for item in self.exceptions:
            item["status"] = decision
        self.reason = f"Compliance officer chose to {decision}."
        return self._move("released" if decision == "release" else "cancelled") + [self._receipt_msg()]

    def receipt(self):
        return {
            "bank": self.sheet["bank"], "product": self.sheet["product"], "outcome": self.state,
            "reason": self.reason, "claims": self.claims, "corrected_by_seller": self.corrected,
            "corrected_by_sakshi": [e["topic"] for e in self.exceptions if e["action"] == "spoken"],
            "key_terms": [self.facts[t]["say"] for t in self.required],
        }

    # -- helpers --------------------------------------------------------
    def _move(self, state):
        self.state = state
        return [_msg(EVERYONE, "state", state=state, reason=self.reason)]

    def _record(self, claim, out):
        verdict = judge(claim, self.facts)
        entry = {"topic": str(claim.get("topic")), "quote": str(claim.get("quote", "")), "verdict": verdict}
        self.claims.append(entry)
        out.append(_msg(AUDIT, "claim", **entry))
        return verdict

    def _say(self, text, topic, why):
        return _msg(EVERYONE, "speak", text=text, topic=topic, why=why)

    def _exception(self, topic, quote, action):
        item = {"id": len(self.exceptions) + 1, "topic": topic, "quote": quote, "action": action, "status": "open",
                "fact": self.facts.get(topic, {}).get("say", ""), "source": self.facts.get(topic, {}).get("source", "")}
        self.exceptions.append(item)
        return _msg(AUDIT, "exception", **item)

    def _correct(self, topic, quote, apology=True):
        self.disclosed.add(topic)
        text = ("Sorry to interrupt. " if apology else "") + self.facts[topic]["say"]
        return [self._say(text, topic, "correction"), self._exception(topic, quote, "spoken")]

    def _teach_back(self, claims):
        out = []
        for claim in claims:
            verdict = self._record(claim, out)
            if verdict == "contradiction":
                if not any(e["topic"] == claim["topic"] and e["action"] == "teach-back wrong" for e in self.exceptions):
                    out.append(self._exception(claim["topic"], str(claim.get("quote", "")), "teach-back wrong"))  # kept for the officer either way
                if self.reteach and not self.reasked:
                    return out + [self._reexplain(claim["topic"])]
                return out + self._finish()
            if verdict == "ok":
                self.restated.add(claim["topic"])
        if set(self.required) <= self.restated:
            return out + self._finish()
        return out

    def _finish(self):
        out = []
        missing = [t for t in self.required if t not in self.restated]
        if missing and not any(e["action"] == "teach-back wrong" for e in self.exceptions):
            out.append(self._exception(missing[0], "", "teach-back incomplete"))
        if self.unverified:
            self.reason = "Something said could not be verified."
        elif missing:
            self.reason = "The key terms were not confirmed back."
        elif self.exceptions:
            self.reason = "A statement was corrected during the sale."
        else:
            self.reason = "Key terms confirmed back."
        held = self.unverified or missing or self.exceptions
        return out + self._move("held" if held else "released") + [self._receipt_msg()]

    def _receipt_msg(self):
        return _msg(RECEIPT, "receipt", receipt=self.receipt())
