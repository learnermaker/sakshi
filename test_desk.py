"""Offline tests for the Compliance Desk tools and its confirmation rule (no network). Run: python -m unittest -v test_desk"""
import os
import unittest
from unittest import mock

import httpx

import store
from desk import agent, tools
from test_store import FakeDb

EXC = {"id": 1, "topic": "lock_in", "quote": "no lock-in at all", "action": "spoken", "status": "open",
       "fact": "There is a 5-year lock-in.", "source": "Lock-in"}
RECEIPT = {"outcome": "held", "reason": "A statement was corrected during the sale.", "corrected_by_seller": ["returns"],
           "corrected_by_sakshi": ["lock_in"], "claims": [{"topic": "lock_in", "quote": "no lock-in at all", "verdict": "contradiction"}]}


def seed(state="held", server_id=3):
    store.record_outcome("p1", state, RECEIPT, "Closing note.", server_id=server_id, account="DEMO-0003", exceptions=[EXC],
                         trail=[{"at": "t", "text": "Sakshi spoke the lock-in fact"}]).result(5)


class DeskTests(unittest.TestCase):
    def setUp(self):
        os.environ.update(SAKSHI_STORE="firestore", CONSOLE_TOKEN="tok")
        store._client = FakeDb()

    def tearDown(self):
        os.environ.pop("SAKSHI_STORE", None)
        os.environ.pop("CONSOLE_TOKEN", None)
        store._client = None

    def test_decide_requires_confirmation_and_others_do_not(self):
        by_name = {getattr(t, "name", getattr(t, "__name__", "")): t for t in agent.root_agent.tools}
        self.assertTrue(by_name["decide_sale"]._require_confirmation is True)
        self.assertEqual(sorted(n for n in by_name if n != "decide_sale"), ["explain_sale", "list_held_sales", "misstatement_patterns"])

    def test_list_and_explain_carry_source_and_said(self):
        seed()
        held = tools.list_held_sales()["held"]
        self.assertEqual((held[0]["account"], held[0]["misstated"]), ("DEMO-0003", ["lock_in"]))
        for key in ("p1", "demo-0003"):  # by sale id or by account
            sale = tools.explain_sale(key)
            self.assertEqual(sale["exceptions"][0]["source"], "Lock-in")
            self.assertEqual(sale["exceptions"][0]["said"], "no lock-in at all")
            self.assertEqual(sale["corrected_by_sakshi"], ["lock_in"])

    def test_unknown_sale_and_store_down(self):
        self.assertIn("No sale found", tools.explain_sale("DEMO-9999")["error"])
        store._client = None
        os.environ.pop("SAKSHI_STORE")
        self.assertIn("not available", tools.list_held_sales()["error"])

    def test_decide_posts_to_server_with_token_header(self):
        seed()
        seen = []

        def handler(request):
            seen.append((str(request.url), request.headers["x-console-token"], request.content))
            return httpx.Response(200, json={"state": "released"})
        client = httpx.Client(transport=httpx.MockTransport(handler))
        with mock.patch.object(tools.httpx, "post", lambda url, **kw: client.post(url, **kw)):
            done = tools.decide_sale("DEMO-0003", "release", "Seller corrected in time")
        self.assertEqual(done, {"ok": True, "sale_id": "p1", "now": "released"})
        self.assertTrue(seen[0][0].endswith("/api/sales/3/decision"))
        self.assertEqual(seen[0][1], "tok")
        self.assertIn(b"Seller corrected in time", seen[0][2])

    def test_decide_refuses_bad_input_and_non_held(self):
        seed(state="released")
        self.assertIn("error", tools.decide_sale("p1", "approve", "because"))
        self.assertIn("error", tools.decide_sale("p1", "release", "x"))
        self.assertIn("not held", tools.decide_sale("p1", "release", "fine reason")["error"])

    def test_sale_without_server_record_cannot_be_decided(self):
        seed(server_id=None)
        self.assertIn("no live record", tools.decide_sale("p1", "release", "fine reason")["error"])


if __name__ == "__main__":
    unittest.main()
