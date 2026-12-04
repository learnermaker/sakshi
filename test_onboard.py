"""Offline tests for onboarding (no network). Run: python -m unittest -v test_onboard"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import onboard

HERE = Path(__file__).parent
PDF = HERE / "data" / "onboarding" / "securegrow-key-facts.pdf"
CURRENT = json.loads((HERE / "data" / "fact-sheet.json").read_text(encoding="utf-8"))


def ev(page, quote, found=True):
    return {"found": found, "page": page, "quote": quote}


def reply(**changes):
    """A model reply equal to the live sheet, each fact cited from the real brochure."""
    quotes = {"returns": (2, "Returns depend on the market and are not guaranteed."), "lock_in": (2, "There is a 5-year lock-in."),
              "withdrawal": (2, "You cannot withdraw before 5 years."), "charges": (3, "3 percent of each premium"),
              "bundling": (3, "Insurance cover is optional. It is not required to buy this plan.")}
    data = json.loads(json.dumps(CURRENT))
    for topic, fact in data["facts"].items():
        fact["evidence"] = ev(*quotes[topic])
    for topic, evidence in changes.items():
        data["facts"][topic]["evidence"] = evidence
    return data


class FakeClient:
    def __init__(self, data, tokens=(3000, 1500)):
        text = data if isinstance(data, str) else json.dumps(data)
        usage = SimpleNamespace(prompt_token_count=tokens[0], candidates_token_count=tokens[1], thoughts_token_count=0)
        self.calls = []
        outer = self

        class Models:
            async def generate_content(self, **kwargs):
                outer.calls.append(kwargs)
                return SimpleNamespace(text=text, usage_metadata=usage)
        self.aio = SimpleNamespace(models=Models())


class OnboardTests(unittest.TestCase):
    def run_onboard(self, data, **kw):
        return asyncio.run(onboard.onboard(PDF.read_bytes(), FakeClient(data, **kw)))

    def test_matching_quotes_are_verified_and_sheet_has_same_structure(self):
        candidate, stats = self.run_onboard(reply())
        self.assertEqual(candidate["unverified"], [])
        self.assertEqual(set(candidate["facts"]), set(CURRENT["facts"]))
        self.assertEqual(onboard.diff(CURRENT, candidate), [])  # evidence is not a difference
        self.assertEqual((stats["verified"], stats["facts"]), (5, 5))

    def test_cost_from_usage(self):
        _, stats = self.run_onboard(reply(), tokens=(1_000_000, 1_000_000))
        self.assertAlmostEqual(stats["cost_usd"], 0.825 + 4.125)

    def test_invented_quote_wrong_page_and_not_found_are_unverified(self):
        data = reply(returns=ev(2, "Returns are guaranteed at 12 percent."), lock_in=ev(1, "There is a 5-year lock-in."),
                     withdrawal=ev(2, "You cannot withdraw before 5 years.", found=False), charges=ev(9, "3 percent of each premium"),
                     bundling=ev(3, "no"))
        candidate, stats = self.run_onboard(data)
        self.assertEqual(sorted(candidate["unverified"]), ["bundling", "charges", "lock_in", "returns", "withdrawal"])
        self.assertEqual(stats["verified"], 0)

    def test_quote_matching_ignores_case_whitespace_and_dashes(self):
        candidate, _ = self.run_onboard(reply(lock_in=ev(2, "THERE is a 5‑year   lock-in.".replace("‑", "-"))))
        self.assertNotIn("lock_in", candidate["unverified"])

    def test_a_figure_missing_from_the_spoken_sentence_is_unverified(self):
        data = reply()
        data["facts"]["charges"]["say"] = "There are charges on each premium and for fund management."
        candidate, _ = self.run_onboard(data)
        self.assertEqual(candidate["unverified"], ["charges"])
        self.assertIn("leaves out a figure", candidate["facts"]["charges"]["evidence"]["check"])

    def test_changed_value_shows_in_diff(self):
        data = reply()
        data["facts"]["lock_in"]["years"] = 3
        candidate, _ = self.run_onboard(data)
        self.assertIn("facts.lock_in.years: 5 -> 3", onboard.diff(CURRENT, candidate))

    def test_bad_reply_is_refused(self):
        for text in ("not json", "[]", json.dumps({"facts": {"returns": {}}})):
            with self.assertRaises(ValueError):
                self.run_onboard(text)

    def test_not_a_pdf_never_reaches_the_model(self):
        client = FakeClient(reply())
        with self.assertRaises(ValueError):
            asyncio.run(onboard.onboard(b"hello", client))
        self.assertEqual(client.calls, [])

    def test_pdf_goes_to_the_model_as_application_pdf(self):
        client = FakeClient(reply())
        asyncio.run(onboard.onboard(PDF.read_bytes(), client))
        part = client.calls[0]["contents"][0]
        self.assertEqual(part.inline_data.mime_type, "application/pdf")

    def test_weaker_check_when_no_pdf_text_tool(self):
        original = onboard.pdf_pages
        onboard.pdf_pages = lambda _b: None
        try:
            data = reply()
            data["pages"] = [{"page": 2, "text": "Returns depend on the market and are not guaranteed. There is a 5-year lock-in. You cannot withdraw before 5 years."},
                             {"page": 1, "text": "front"}, {"page": 3, "text": "3 percent of each premium"}]
            candidate, stats = self.run_onboard(data)
        finally:
            onboard.pdf_pages = original
        self.assertIn("weaker", stats["check"])
        self.assertEqual(candidate["unverified"], ["bundling"])  # its quote is not in the supplied page text
        self.assertNotIn("pages", candidate)


class ApproveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sheet = self.tmp / "fact-sheet.json"
        self.sheet.write_text(json.dumps(CURRENT), encoding="utf-8")
        self.cand = self.tmp / "candidate.json"

    def save(self, data):
        candidate, stats = asyncio.run(onboard.onboard(PDF.read_bytes(), FakeClient(data)))
        self.cand.write_text(json.dumps({"candidate": candidate, "stats": stats, "diff": []}), encoding="utf-8")

    def test_approve_writes_sheet_and_backup(self):
        data = reply()
        data["facts"]["lock_in"]["years"] = 3
        data["facts"]["lock_in"]["say"] = "There is a 3-year lock-in."
        self.save(data)
        backup = onboard.approve(self.sheet, self.cand, self.tmp)
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), CURRENT)
        written = json.loads(self.sheet.read_text(encoding="utf-8"))
        self.assertEqual(written["facts"]["lock_in"]["years"], 3)
        self.assertNotIn("unverified", written)
        self.assertEqual(written["facts"]["lock_in"]["evidence"]["page"], 2)

    def test_approve_keeps_the_banks_required_disclosures(self):
        data = reply()
        data["required_disclosures"] = ["returns", "lock_in", "withdrawal", "charges", "bundling"]
        self.save(data)
        self.assertNotIn("required_disclosures", "".join(onboard.diff(CURRENT, json.loads(self.cand.read_text(encoding="utf-8"))["candidate"])))
        onboard.approve(self.sheet, self.cand, self.tmp)
        self.assertEqual(json.loads(self.sheet.read_text(encoding="utf-8"))["required_disclosures"], CURRENT["required_disclosures"])

    def test_restore_puts_the_shipped_sheet_back(self):
        self.save(reply())
        onboard.approve(self.sheet, self.cand, self.tmp)
        self.sheet.write_text("{}", encoding="utf-8")
        default = self.tmp / "default.json"
        default.write_text(json.dumps(CURRENT), encoding="utf-8")
        onboard.restore(self.sheet, default)
        self.assertEqual(json.loads(self.sheet.read_text(encoding="utf-8")), CURRENT)

    def test_approve_refuses_unverified_unless_allowed(self):
        self.save(reply(returns=ev(2, "invented")))
        with self.assertRaises(ValueError):
            onboard.approve(self.sheet, self.cand, self.tmp)
        self.assertEqual(json.loads(self.sheet.read_text(encoding="utf-8")), CURRENT)  # untouched, no backup needed
        onboard.approve(self.sheet, self.cand, self.tmp, allow_unverified=True)

    def test_approved_sheet_still_drives_sakshi(self):
        import sakshi
        self.save(reply())
        onboard.approve(self.sheet, self.cand, self.tmp)
        session = sakshi.Session(json.loads(self.sheet.read_text(encoding="utf-8")))
        self.assertEqual(session.facts["lock_in"]["years"], 5)


if __name__ == "__main__":
    unittest.main()
