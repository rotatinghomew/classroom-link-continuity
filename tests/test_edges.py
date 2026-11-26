"""换包、版本停用与迟到回执的边界测试。"""

import unittest

from tests.fixtures import ServiceTestCase


class UpgradeTests(ServiceTestCase):
    def test_new_resource_version_replaces_package_for_same_code(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        old = self.cite("b01", "r01")
        self.publish(old)
        self.settle()
        old_delivery = self.school_view("s01")["deliveries"][0]
        self.assertEqual(old_delivery["package"]["digest"], "sha256:premix")
        # 同一 locator 上发布新版本，并另行送审/审核。
        newer, _ = self.service.add_resource(
            {"locator": self.resources["r01"]["locator"], "digest": "sha256:v3"})
        upgrade, _ = self.service.submit_citation({
            "book": "b01", "school": "*", "resource": newer["id"],
            "evidence": ["新版本复听"]}, actor="editor")
        self.clock.advance(minutes=1)
        self.publish(upgrade)
        self.settle()
        view = self.school_view("s01")
        digests = {item["package"]["digest"] for item in view["deliveries"]}
        self.assertIn("sha256:v3", digests)
        # 旧包必须被撤回，不得继续作为当前可用。
        old_view = [item for item in view["deliveries"]
                    if item["package"]["digest"] == "sha256:premix"][0]
        self.assertIn(old_view["availability"], ("retiring", "stopped"))
        self.assertTrue(old_view["retired_at"])
        self.assertEqual(view["current"]["resource"]["digest"], "sha256:v3")

    def test_version_retirement_stops_undelivered_school_too(self):
        # 下发从未成功：版本停用后仍要纳入处置，并由本地确认从未交付。
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b03", "r03")
        self.publish(cite)
        self.partner.down = True
        self.settle()
        view = self.school_view("s01", code="code-91")
        self.assertEqual(view["deliveries"][0]["availability"], "not_delivered")
        self.retire(cite, scope="resource_version")
        # 在线校点立即不可见。
        self.assertEqual(self.school_view("s02", code="code-91")["state"], "blocked")
        # 网关校点：请求已发出但结果未知，不能宣称已收回；已记录撤回意图。
        after = self.school_view("s01", code="code-91")
        self.assertEqual(after["deliveries"][0]["availability"], "retiring")
        self.assertTrue(after["deliveries"][0]["retired_at"])
        # 没有 b03 课时的网关校点本来就不应有包，也不产生虚假处置项。
        self.assertEqual(self.school_view("s03", code="code-91")["deliveries"], [])

    def test_retirement_unknown_school_is_swept_until_confirmed(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.partner.down = True
        self.settle()
        # 两个网关校点的下发都没收到回执，但请求已发出。
        self.retire(cite)
        for school in ("s01", "s03"):
            view = self.school_view(school)
            delivery = view["deliveries"][0]
            self.assertEqual(delivery["availability"], "retiring")
        # 网关重新联网也不能把“不知道有没有领过”说成“已收回”，
        # 但已记录停用；此时可以确认该离线窗口内不再有新内容。
        self.service.set_presence("s01", True)
        delivery = self.school_view("s01")["deliveries"][0]
        self.assertEqual(delivery["availability"], "stopped")
        self.assertIsNotNone(delivery["confirmed_stopped_at"])


class LateReceiptTests(ServiceTestCase):
    def test_old_package_receipt_after_replacement_does_not_restore(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        original = self.cite("b01", "r01")
        self.partner.accept_then_break = True
        self.publish(original)
        self.partner.blackout = False
        # 停用原内容并发布替代；随后旧的 stage 回执才到。
        self.retire(original)
        replacement = self.cite("b01", "r02", school="s01")
        self.publish(replacement)
        self.settle(rounds=4)
        view = self.school_view("s01")
        self.assertEqual(view["current"]["citation"], replacement["citation_id"])
        old = [item for item in view["deliveries"]
               if item["citation"] == original["citation_id"]][0]
        self.assertNotIn(old["availability"], ("usable_now", "usable_later"))
        self.assertIsNotNone(old["received_at"])
        events = [event["event"] for event in old["events"]]
        self.assertIn("late_stage_after_retire", events)

    def test_stage_and_retire_converge_to_stopped_after_lesson(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.retire(cite)
        # 课时结束后，离线窗口关闭：无需网关回话即可确认停止。
        self.clock.set("2026-12-07T09:00:00+08:00")
        self.settle()
        view = self.school_view("s01")
        delivery = view["deliveries"][0]
        self.assertEqual(delivery["availability"], "stopped")
        # 确认时间落在离线窗口结束之后，且不早于该窗口。
        self.assertGreaterEqual(delivery["confirmed_stopped_at"], delivery["usable_until"])


if __name__ == "__main__":
    unittest.main()
