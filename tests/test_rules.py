"""书版身份、送审与审核范围的测试。"""

import unittest

from tests.fixtures import ServiceTestCase
from app.schema import ValidationError


class BookIdentityTests(ServiceTestCase):
    def test_same_code_cannot_change_page_use(self):
        with self.assertRaises(ValidationError) as caught:
            self.service.add_book({"isbn": "9787300000129", "edition": "2026秋",
                                   "run": "p03", "code": "code-87", "page": "39",
                                   "purpose": "声部练习"})
        self.assertEqual(caught.exception.status, 409)

    def test_same_isbn_and_page_but_new_run_is_a_different_book(self):
        self.assertNotEqual(self.books["b01"]["id"], self.books["b02"]["id"])
        self.assertEqual(self.books["b01"]["code"], "code-87")
        self.assertEqual(self.books["b02"]["code"], "code-88")

    def test_resource_upgrade_keeps_code_and_use_identity(self):
        cite = self.cite("b01", "r01")
        self.publish(cite)
        # 新版本资源在同一 locator 上登记；旧码的引用不受影响。
        newer, created = self.service.add_resource(
            {"locator": self.resources["r01"]["locator"], "digest": "sha256:v3"})
        self.assertTrue(created)
        self.assertNotEqual(newer["id"], self.resources["r01"]["id"])
        record = self.service.resolve_code("code-87")[0]
        self.assertEqual(record["book"]["id"], self.books["b01"]["id"])
        self.assertEqual(record["book"]["page"], "38")
        self.assertEqual([c["resource"]["digest"] for c in record["citations"]],
                         ["sha256:premix"])

    def test_citation_requires_evidence(self):
        with self.assertRaises(ValidationError):
            self.service.submit_citation({
                "book": self.books["b01"]["id"], "school": "*",
                "resource": self.resources["r01"]["id"]})


class ScopeTests(ServiceTestCase):
    def test_retire_one_use_does_not_cut_other_valid_use(self):
        first = self.cite("b01", "r01")
        second = self.cite("b01", "r02", school="s01")
        self.publish(first)
        self.publish(second)
        self.retire(first)
        record = self.service.resolve_code("code-87")[0]
        status = {c["citation_id"]: c["published"] for c in record["citations"]}
        self.assertFalse(status[first["citation_id"]])
        self.assertTrue(status[second["citation_id"]])
        # 全部校点的用途停用后，s01 仍有自己的有效用途。
        view = self.school_view("s01")
        self.assertIsNotNone(view["current"])
        self.assertEqual(view["current"]["citation"], second["citation_id"])

    def test_retire_resource_version_stops_all_uses_referencing_it(self):
        first = self.cite("b01", "r01")
        second = self.cite("b03", "r01")
        self.publish(first)
        self.publish(second)
        self.retire(first, scope="resource_version")
        for code in ("code-87", "code-91"):
            record = self.service.resolve_code(code)[0]
            for citation in record["citations"]:
                self.assertFalse(citation["published"])
        # 版本停用压过之后到达的单条发布决定。
        with self.assertRaises(ValidationError):
            self.service.decide({"citation": second["citation_id"], "action": "publish",
                                 "evidence": ["复审"]}, actor="reviewer")

    def test_retire_one_use_keeps_other_use_on_same_resource(self):
        first = self.cite("b01", "r01")
        second = self.cite("b03", "r01")
        self.publish(first)
        self.publish(second)
        self.retire(first)
        record = self.service.resolve_code("code-91")[0]
        self.assertTrue(all(c["published"] for c in record["citations"]))

    def test_publish_is_idempotent_on_replay(self):
        cite = self.cite("b01", "r01")
        first = self.publish(cite)
        second, created = self.service.decide({
            "citation": cite["citation_id"], "action": "publish", "scope": "use",
            "evidence": ["审核复听"]}, actor="reviewer")
        self.assertFalse(created)
        self.assertEqual(first["decision_id"], second["decision_id"])

    def test_same_key_different_decision_conflicts(self):
        cite = self.cite("b01", "r01")
        self.service.decide({"citation": cite["citation_id"], "action": "publish",
                             "evidence": ["甲"]}, actor="reviewer", idempotency_key="k-1")
        with self.assertRaises(ValidationError) as caught:
            self.service.decide({"citation": cite["citation_id"], "action": "retire",
                                 "evidence": ["乙"]}, actor="reviewer",
                                idempotency_key="k-1")
        self.assertEqual(caught.exception.status, 409)

    def test_cannot_restore_retired_use(self):
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.retire(cite)
        with self.assertRaises(ValidationError) as caught:
            self.service.decide({"citation": cite["citation_id"], "action": "publish",
                                 "evidence": ["补签"]}, actor="reviewer")
        self.assertEqual(caught.exception.code, "use_retired")


class ReplacementTests(ServiceTestCase):
    def test_replacement_must_match_original_page_use(self):
        # 同一 ISBN/页次但不同印次仍是不同印刷码，替代只能针对原书版自己的记录。
        original = self.cite("b01", "r01")
        self.publish(original)
        self.retire(original)
        replacement = self.cite("b02", "r02")
        view = self.school_view("s01")
        # b02 的用途不会变成 b01 的替代。
        self.assertIsNone(view["current"])
        self.assertNotEqual(replacement["book"]["id"], self.books["b01"]["id"])

    def test_replacement_for_same_code_requires_own_review(self):
        original = self.cite("b01", "r01")
        self.publish(original)
        self.retire(original)
        replacement = self.cite("b01", "r02", school="s01")
        # 尚未审核：s02 在线仍不可见，s01 仍不可见。
        self.assertEqual(self.school_view("s02")["state"], "blocked")
        self.publish(replacement)
        self.assertEqual(self.school_view("s02")["state"], "blocked")
        # 网关校点：替代已审核，但旧包在重新联网确认前仍可能被使用。
        self.assertEqual(self.school_view("s01")["state"], "switching")
        self.assertEqual(self.school_view("s01")["current"]["citation"],
                         replacement["citation_id"])

    def test_approval_elsewhere_does_not_authorize_replacement(self):
        # r02 在 b02（另一印次）已获准，不能自动让 b01 用它做替代。
        other = self.cite("b02", "r02", school="s01")
        self.publish(other)
        original = self.cite("b01", "r01")
        self.publish(original)
        self.retire(original)
        self.assertIsNone(self.school_view("s01")["current"])

    def test_stopped_replacement_restores_unavailability(self):
        original = self.cite("b01", "r01")
        self.publish(original)
        self.retire(original)
        replacement = self.cite("b01", "r02", school="s01")
        self.publish(replacement)
        self.assertEqual(self.school_view("s01")["state"], "switching")
        self.retire(replacement)
        view = self.school_view("s01")
        self.assertIsNone(view["current"])
        self.assertTrue(view["stopped"])


if __name__ == "__main__":
    unittest.main()
