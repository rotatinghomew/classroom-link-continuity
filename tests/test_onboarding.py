"""新书版、新资源、新校点在运行期接入的端到端测试。"""

import threading
import unittest
from urllib.request import Request, urlopen
import json

from tests.fixtures import BOOKS, RESOURCES, SCHOOLS, Clock
from app.http import Server
from app.service import Service
from app.store import Database


class RuntimeOnboardingTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.clock = Clock()
        self.service = Service(self.db, partner=None, clock=self.clock)
        self.server = Server(("127.0.0.1", 0), self.service)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(self.base + path, data=data, method=method,
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=3) as response:
            return response.status, json.load(response)

    def test_new_school_then_book_then_citation_then_decision(self):
        status, school = self.call("POST", "/v1/schools", {
            "id": "s10", "mode": "gateway", "tz": "Asia/Shanghai", "max_minutes": 50})
        self.assertEqual(status, 201)
        status, book = self.call("POST", "/v1/books", {
            **BOOKS["b03"], "id": "final-b03"})
        self.assertEqual(status, 201)
        status, resource = self.call("POST", "/v1/resources", {
            **RESOURCES["r03"], "id": "final-r03"})
        self.assertEqual(status, 201)
        status, lesson = self.call("POST", "/v1/lessons", {
            "id": "l10", "school": "s10", "book": book["id"],
            "start": "2026-12-10T09:00:00+08:00", "end": "2026-12-10T09:40:00+08:00"})
        self.assertEqual(status, 201)
        status, cite = self.call("POST", "/v1/citations", {
            "book": book["id"], "school": "s10", "resource": resource["id"],
            "evidence": ["新校点首轮"]})
        self.assertEqual(status, 201)
        status, decision = self.call("POST", "/v1/decisions", {
            "citation": cite["citation_id"], "action": "publish",
            "evidence": ["新书版审核"]})
        self.assertEqual(status, 201)
        status, body = self.call("GET", "/v1/codes/" + book["code"])
        record = [item for item in body["records"] if item["book"]["id"] == book["id"]][0]
        view = [item for item in record["schools"] if item["school"]["id"] == "s10"][0]
        self.assertEqual(len(view["deliveries"]), 1)
        # 50 分钟课时 < 学校最长离线 50 分钟；授权截止=课时结束。
        self.assertEqual(view["deliveries"][0]["lease_until"], "2026-12-10T01:40:00Z")

    def test_lesson_added_after_publication_creates_delivery(self):
        status, book = self.call("POST", "/v1/books", {**BOOKS["b01"], "id": "b-late"})
        status, resource = self.call("POST", "/v1/resources",
                                     {**RESOURCES["r01"], "id": "r-late"})
        self.call("POST", "/v1/schools", SCHOOLS["s01"])
        status, cite = self.call("POST", "/v1/citations", {
            "book": book["id"], "school": "*", "resource": resource["id"],
            "evidence": ["先审后备课"]})
        self.call("POST", "/v1/decisions", {
            "citation": cite["citation_id"], "action": "publish", "evidence": ["审核"]})
        status, body = self.call("GET", "/v1/codes/" + book["code"])
        self.assertEqual(body["records"][0]["schools"][0]["deliveries"], [])
        status, _ = self.call("POST", "/v1/lessons", {
            "id": "late-lesson", "school": "s01", "book": book["id"],
            "start": "2026-12-09T08:00:00+08:00", "end": "2026-12-09T08:45:00+08:00"})
        self.assertEqual(status, 201)
        status, body = self.call("GET", "/v1/codes/" + book["code"])
        deliveries = body["records"][0]["schools"][0]["deliveries"]
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["lesson"]["id"], "late-lesson")


if __name__ == "__main__":
    unittest.main()
