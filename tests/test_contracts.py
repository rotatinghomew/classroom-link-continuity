"""输入契约、并发写入与幂等性的测试。"""

import threading
import unittest

from tests.fixtures import BOOKS, RESOURCES, SCHOOLS, ServiceTestCase
from app.schema import ValidationError


class ContractTests(ServiceTestCase):
    def test_lesson_cannot_exceed_gateway_offline_permit(self):
        with self.assertRaises(ValidationError) as caught:
            self.service.add_lesson({
                "id": "l99", "school": "s03", "book": self.books["b01"]["id"],
                "start": "2026-12-08T08:00:00+08:00",
                "end": "2026-12-08T09:30:00+08:00"})
        self.assertEqual(caught.exception.field, "end")

    def test_lesson_times_must_be_zoned(self):
        with self.assertRaises(ValidationError):
            self.service.add_lesson({
                "id": "l98", "school": "s02", "book": self.books["b01"]["id"],
                "start": "2026-12-08T08:00:00", "end": "2026-12-08T09:00:00"})

    def test_online_school_rejects_offline_permit(self):
        with self.assertRaises(ValidationError):
            self.service.add_school({"id": "s88", "mode": "online", "tz": "Asia/Shanghai",
                                     "max_minutes": 30})

    def test_decision_requires_evidence(self):
        cite = self.cite("b01", "r01")
        with self.assertRaises(ValidationError):
            self.service.decide({"citation": cite["citation_id"], "action": "publish"})

    def test_version_retirement_cannot_publish(self):
        cite = self.cite("b01", "r01")
        with self.assertRaises(ValidationError):
            self.service.decide({"citation": cite["citation_id"], "action": "publish",
                                 "scope": "resource_version", "evidence": ["x"]})

    def test_duplicate_citation_with_different_evidence_conflicts(self):
        self.cite("b01", "r01", evidence="甲")
        with self.assertRaises(ValidationError) as caught:
            self.cite("b01", "r01", evidence="乙")
        self.assertEqual(caught.exception.status, 409)

    def test_unknown_references_are_rejected(self):
        with self.assertRaises(ValidationError) as caught:
            self.service.submit_citation({"book": "does-not-exist", "school": "*",
                                          "resource": "r01", "evidence": ["x"]})
        self.assertEqual(caught.exception.status, 404)


class ConcurrencyTests(ServiceTestCase):
    def test_parallel_publish_and_retire_leave_one_current_state(self):
        cite = self.cite("b01", "r01")
        barrier = threading.Barrier(2)
        results = []

        def worker(action):
            barrier.wait()
            try:
                self.service.decide({"citation": cite["citation_id"], "action": action,
                                     "evidence": [f"并发-{action}"]}, actor="reviewer")
                results.append(action)
            except ValidationError:
                results.append(action + ":rejected")

        threads = [threading.Thread(target=worker, args=(action,))
                   for action in ("publish", "retire")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        record = self.service.resolve_code("code-87")[0]
        current = [c for c in record["citations"] if c["citation_id"] == cite["citation_id"]][0]
        # 不论谁先，最终只有一种公开结论，且历史决定完整可查。
        self.assertIn(current["status"], ("published", "use_retired"))
        accepted = [r for r in results if not r.endswith(":rejected")]
        self.assertTrue(accepted)
        self.assertEqual(len(current["decisions"]), len(accepted))
        if "retire" in accepted:
            # 停用一旦记下，最终公开结论必须是停用；不能被并发的发布覆盖。
            self.assertEqual(current["status"], "use_retired")

    def test_repeated_sync_is_idempotent(self):
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.settle(rounds=5)
        handoffs = self.service.operations()["handoffs"]
        self.assertTrue(handoffs)
        before = [(h["operation_id"], h["state"]) for h in handoffs]
        self.settle(rounds=5)
        after = [(h["operation_id"], h["state"])
                 for h in self.service.operations()["handoffs"]]
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
