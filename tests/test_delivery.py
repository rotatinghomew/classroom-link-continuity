"""交付、网关离线窗口、合作方回执与重启恢复的测试。"""

import unittest

from tests.fixtures import ServiceTestCase


class DeliveryTests(ServiceTestCase):
    def test_online_school_stops_immediately_no_package(self):
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.settle()
        view = self.school_view("s02")
        self.assertEqual(view["state"], "available")
        self.assertEqual(view["deliveries"], [])
        self.retire(cite)
        view = self.school_view("s02")
        self.assertEqual(view["state"], "blocked")
        self.assertTrue(view["stopped"])

    def test_gateway_gets_package_and_lease_within_lesson(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        view = self.school_view("s01")
        self.assertEqual(len(view["deliveries"]), 1)
        delivery = view["deliveries"][0]
        self.assertEqual(delivery["package"]["digest"], "sha256:premix")
        # 授权截止不得超过课时结束（离线只用预确认课时内的包）。
        self.assertEqual(delivery["lease_until"], "2026-12-07T00:45:00Z")
        self.settle()
        delivery = self.school_view("s01")["deliveries"][0]
        self.assertEqual(delivery["state"], "delivered")
        self.assertEqual(delivery["availability"], "usable_later")

    def test_school_specific_use_beats_all_schools_use(self):
        general = self.cite("b01", "r01")
        specific = self.cite("b01", "r02", school="s01")
        self.publish(general)
        self.publish(specific)
        view = self.school_view("s01")
        self.assertEqual(view["current"]["citation"], specific["citation_id"])
        view3 = self.school_view("s03")
        self.assertEqual(view3["current"]["citation"], general["citation_id"])

    def test_retire_use_requests_retire_for_gateway_and_stops_online(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.settle()
        self.retire(cite)
        view = self.school_view("s01")
        delivery = view["deliveries"][0]
        self.assertEqual(delivery["availability"], "retiring")
        self.assertTrue(delivery["retired_at"])
        actions = [h["action"] + ":" + h["state"] for h in delivery["handoffs"]]
        self.assertTrue(any(a.startswith("stage:completed") for a in actions))
        self.assertTrue(any(a.startswith("retire") for a in actions))
        self.assertEqual(self.school_view("s02")["state"], "blocked")

    def test_gateway_still_may_use_old_package_until_reconnect(self):
        self.clock.set("2026-12-07T08:10:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.settle()
        self.retire(cite)
        view = self.school_view("s01")
        delivery = view["deliveries"][0]
        self.assertEqual(delivery["availability"], "retiring")
        self.assertEqual(view["state"], "retiring")
        self.assertIsNotNone(view["confirm_by"])
        # 网关当前仍离线：不能宣称已收回。
        self.assertIsNone(delivery["confirmed_stopped_at"])
        self.service.set_presence("s01", True)
        view = self.school_view("s01")
        self.assertEqual(view["deliveries"][0]["availability"], "stopped")
        self.assertIsNotNone(view["deliveries"][0]["confirmed_stopped_at"])

    def test_offline_use_never_exceeds_lesson_end(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.settle()
        self.clock.set("2026-12-07T08:40:00+08:00")
        delivery = self.school_view("s01")["deliveries"][0]
        self.assertEqual(delivery["availability"], "usable_now")
        self.assertEqual(delivery["usable_until"], "2026-12-07T00:45:00Z")
        self.clock.set("2026-12-07T08:46:00+08:00")
        delivery = self.school_view("s01")["deliveries"][0]
        self.assertIn(delivery["availability"], ("expired", "stopped"))

    def test_max_minutes_caps_offline_window(self):
        # s03 最长离线 45 分钟；课时 45 分钟，正好等于课时。
        cite = self.cite("b01", "r01")
        self.publish(cite)
        deliveries = self.school_view("s03")["deliveries"]
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["lease_until"], "2026-12-07T00:55:00Z")

    def test_replacement_pending_on_gateway_reports_switching(self):
        self.clock.set("2026-12-07T07:50:00+08:00")
        original = self.cite("b01", "r01")
        self.publish(original)
        self.settle()
        self.retire(original)
        replacement = self.cite("b01", "r02", school="s01")
        self.publish(replacement)
        view = self.school_view("s01")
        self.assertEqual(view["state"], "switching")
        self.assertIsNotNone(view["confirm_by"])
        self.assertTrue(any("旧包" in step for step in view["next_steps"]))

    def test_replacement_after_reconnect_is_switched(self):
        self.clock.set("2026-12-07T07:50:00+08:00")
        original = self.cite("b01", "r01")
        self.publish(original)
        self.settle()
        self.retire(original)
        replacement = self.cite("b01", "r02", school="s01")
        self.publish(replacement)
        self.settle()
        # 网关在有替代包的情况下，仍有旧的预置包可用时只能报告切换中。
        self.service.set_presence("s01", True)
        self.settle()
        view = self.school_view("s01")
        self.assertEqual(view["state"], "switched")
        self.assertEqual(view["current"]["citation"], replacement["citation_id"])

    def test_replacement_not_reviewed_gives_actionable_reason(self):
        self.clock.set("2026-12-07T08:10:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.settle()
        self.retire(cite)
        view = self.school_view("s03")
        self.assertIn(view["state"], ("retiring", "blocked"))
        self.assertTrue(view["next_steps"])
        self.assertTrue(any("替代" in step for step in view["next_steps"]))


class PartnerTests(ServiceTestCase):
    def test_network_error_after_accept_still_records_known_package(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.partner.accept_then_break = True
        self.publish(cite)
        # 断线时本地只知“可能已受理”，不能当作没发出去。
        handoff = [h for h in self.service.operations()["handoffs"]
                   if h["action"] == "stage"][0]
        operation_id = handoff["operation_id"]
        self.assertIn(handoff["state"], ("pending", "accepted"))
        self.assertTrue(handoff["last_error"])
        # 合作方恢复后，重试沿用同一操作号并完成。
        self.partner.blackout = False
        self.settle()
        handoff = [h for h in self.service.operations()["handoffs"]
                   if h["operation_id"] == operation_id][0]
        self.assertEqual(handoff["state"], "completed")
        delivery = self.school_view("s01")["deliveries"][0]
        self.assertEqual(delivery["state"], "delivered")
        # 重试没有另起操作号，伙伴端仍只有这一张受理单。
        self.assertIn(operation_id, self.partner.records)
        self.assertEqual(
            [h["operation_id"] for h in self.service.operations()["handoffs"]
             if h["action"] == "stage" and h["delivery"] == delivery["delivery_id"]],
            [operation_id])

    def test_late_old_receipt_explains_package_without_restoring_it(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.partner.accept_then_break = True
        self.publish(cite)
        # 停用发生在回执之前：本地必须记下这是“可能领过”的包。
        self.retire(cite)
        delivery = self.school_view("s01")["deliveries"][0]
        self.assertEqual(delivery["availability"], "retiring")
        # 回执此时才到（合作方恢复）。
        self.partner.blackout = False
        self.settle()
        delivery = self.school_view("s01")["deliveries"][0]
        self.assertIsNotNone(delivery["received_at"])
        self.assertNotIn(delivery["availability"], ("usable_now", "usable_later"))
        events = [event["event"] for event in delivery["events"]]
        self.assertIn("late_stage_after_retire", events)
        # 旧包领过的事实仍可查，但不能恢复成当前可用。
        self.assertEqual(delivery["state"], "retiring")

    def test_duplicate_stage_and_retire_keep_one_operation_per_action(self):
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.publish(cite)
        self.settle()
        self.retire(cite)
        self.settle()
        handoffs = [h for h in self.service.operations()["handoffs"]
                    if h["delivery"] == self.school_view("s01")["deliveries"][0]["delivery_id"]]
        self.assertEqual(sorted(h["action"] for h in handoffs), ["retire", "stage"])
        self.assertEqual(len({h["operation_id"] for h in handoffs}), 2)

    def test_unknown_delivery_school_is_swept_on_stop(self):
        # 先断线让 s03 的下发结果未知，再停用；s03 必须被纳入处置。
        self.clock.set("2026-12-07T07:00:00+08:00")
        cite = self.cite("b01", "r01")
        self.partner.accept_then_break = True
        self.publish(cite)
        self.partner.blackout = False
        # 删掉 s03 的交付记录，模拟系统从未见过该包的校点。
        with self.db.write() as conn:
            conn.execute("DELETE FROM handoffs WHERE delivery_id IN "
                         "(SELECT id FROM deliveries WHERE school = 's03')")
            conn.execute("DELETE FROM deliveries WHERE school = 's03'")
        self.retire(cite)
        sweeps = self.service.operations()["open_sweeps"]
        self.assertTrue(any(item["school"] == "s03" for item in sweeps))

    def test_restart_keeps_unfinished_handoffs_and_finishes(self):
        import tempfile
        from pathlib import Path

        from app.store import Database
        from app.service import Service
        from tests.fixtures import BOOKS, RESOURCES, SCHOOLS, LESSONS

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            db1 = Database(path)
            service1 = Service(db1, partner=self.partner, clock=self.clock)
            for key, raw in BOOKS.items():
                service1.add_book({**raw, "id": key})
            for key, raw in RESOURCES.items():
                service1.add_resource({**raw, "id": key})
            for raw in SCHOOLS.values():
                service1.add_school(raw)
            service1.add_lesson(dict(LESSONS["l01"]))
            cite, _ = service1.submit_citation({
                "book": "b01", "school": "*", "resource": "r01",
                "evidence": ["断线演练"]}, actor="editor")
            self.partner.accept_then_break = True
            service1.decide({"citation": cite["citation_id"], "action": "publish",
                             "evidence": ["审核"]}, actor="reviewer")
            before = service1.operations()["handoffs"]
            self.assertTrue(before)
            self.assertIn(before[0]["state"], ("pending", "accepted"))
            db1.close()

            # 重启：新实例接手未完成交接。
            self.partner.blackout = False
            db2 = Database(path)
            service2 = Service(db2, partner=self.partner, clock=self.clock)
            service2.sync_once()
            service2.sync_once()
            after = service2.operations()["handoffs"]
            self.assertEqual(after[0]["state"], "completed")
            records = service2.resolve_code("code-87")
            view = [record for record in records if record["book"]["code"] == "code-87"][0]
            school_view = [s for s in view["schools"] if s["school"]["id"] == "s01"][0]
            self.assertEqual(school_view["deliveries"][0]["state"], "delivered")
            db2.close()


if __name__ == "__main__":
    unittest.main()
