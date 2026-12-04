"""Offline tests for the Firestore store with an in-memory fake client. Run: python -m unittest -v test_store"""
import os
import unittest
from datetime import datetime, timedelta, timezone

import store


class Doc:
    def __init__(self, col, id):
        self.col, self.id = col, id
        self.reference = self

    def set(self, data, merge=False, timeout=None):
        if self.col.fail:
            raise RuntimeError("firestore down")
        old = self.col.data.get(self.id, {}) if merge else {}
        self.col.data[self.id] = {**old, **data}

    @property
    def exists(self):
        return self.id in self.col.data

    def to_dict(self):
        return dict(self.col.data[self.id])

    def collection(self, name):
        return self.col.sub(self.id, name)

    def get(self, timeout=None):
        return self


class Col:
    def __init__(self, fail=False):
        self.data, self.subs, self.fail, self.rules = {}, {}, fail, []

    def document(self, id):
        return Doc(self, id)

    def sub(self, id, name):
        return self.subs.setdefault((id, name), Col(self.fail))

    def where(self, field, op, value):
        c = self._copy()
        c.rules.append(("where", field, value))
        return c

    def order_by(self, field, direction=None):
        c = self._copy()
        c.rules.append(("order", field, direction))
        return c

    def limit(self, n):
        return self

    def _copy(self):
        c = Col(self.fail)
        c.data, c.subs, c.rules = self.data, self.subs, list(self.rules)
        return c

    def get(self, timeout=None):
        rows = list(self.data.items())
        for kind, field, extra in self.rules:
            if kind == "where":
                rows = [r for r in rows if r[1][field] >= extra]
            else:
                rows.sort(key=lambda r: r[1][field], reverse=extra == "DESCENDING")
        return [Doc(self, k) for k, _ in rows]


class FakeDb:
    def __init__(self, fail=False):
        self.cols, self.fail = {}, fail

    def collection(self, name):
        return self.cols.setdefault(name, Col(self.fail))


class StoreTests(unittest.TestCase):
    def setUp(self):
        os.environ["SAKSHI_STORE"] = "firestore"
        store._client = FakeDb()

    def tearDown(self):
        os.environ.pop("SAKSHI_STORE", None)
        store._client = None

    def wait(self, future):
        future.result(timeout=5)

    def receipt(self, *topics):
        return {"outcome": "held", "reason": "A statement was corrected during the sale.",
                "claims": [{"topic": t, "quote": "q", "verdict": "contradiction"} for t in topics] + [{"topic": "returns", "quote": "q", "verdict": "ok"}]}

    def test_off_unless_configured(self):
        os.environ.pop("SAKSHI_STORE")
        store._client = None
        self.assertIsNone(store.record_play("p1", {}, {}))
        self.assertIsNone(store._client)  # never even built a client
        with self.assertRaises(RuntimeError):
            store.list_held()

    def test_play_and_events_are_recorded(self):
        self.wait(store.record_play("p1", {"language": "ta"}, {"seller": "ai"}))
        self.wait(store.record_event("p1", {"kind": "nudge", "text": "Lock-in is 5 years", "cost": 0.01}))
        self.wait(store.record_event("p1", {"kind": "utterance", "text": "hello"}))
        db = store._client
        self.assertEqual(db.cols["plays"].data["p1"]["settings"], {"language": "ta"})
        self.assertEqual(len(db.cols["plays"].subs[("p1", "events")].data), 2)

    def test_failures_are_logged_not_raised(self):
        store._client = FakeDb(fail=True)
        with self.assertLogs("sakshi.store", level="WARNING"):
            self.wait(store.record_play("p1", {}, {}))  # the future finishes normally

    def test_held_list_and_sale_with_decisions(self):
        self.wait(store.record_outcome("p1", "held", self.receipt("lock_in"), "note", server_id=1, account="DEMO-0001"))
        self.wait(store.record_outcome("p2", "released", {"outcome": "released", "reason": "", "claims": []}, ""))
        held = store.list_held()
        self.assertEqual([s["sale_id"] for s in held], ["p1"])
        self.assertEqual(held[0]["account"], "DEMO-0001")
        self.wait(store.record_decision("p1", "release", "seller corrected in time", "Officer A"))
        self.assertEqual(store.list_held(), [])
        sale = store.get_sale("p1")
        self.assertEqual(sale["state"], "released")
        self.assertEqual(sale["decisions"][0]["officer"], "Officer A")
        self.assertIsNone(store.get_sale("nope"))

    def test_patterns_count_misstated_topics_per_day(self):
        self.wait(store.record_outcome("p1", "held", self.receipt("lock_in", "charges"), ""))
        self.wait(store.record_outcome("p2", "held", self.receipt("lock_in"), ""))
        today = datetime.now(timezone.utc).date().isoformat()
        self.assertEqual(store.patterns(), {today: {"lock_in": 2, "charges": 1}})
        self.assertEqual(store.patterns(datetime.now(timezone.utc) + timedelta(days=1)), {})

    def test_sheet_version(self):
        self.wait(store.record_sheet_version({"product": "X"}, "Officer A"))
        (row,) = store._client.cols["sheets"].data.values()
        self.assertEqual((row["approved_by"], row["sheet"]), ("Officer A", {"product": "X"}))


if __name__ == "__main__":
    unittest.main()
