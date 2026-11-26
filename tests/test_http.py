"""HTTP 接口与真实演练伙伴的端到端测试。"""

import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.fixtures import BOOKS, LESSONS, RESOURCES, SCHOOLS, Clock
from app.http import Server
from app.service import Service
from app.store import Database


class Client:
    def __init__(self, port):
        self.port = port
        self.base = f"http://127.0.0.1:{port}"

    def call(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(self.base + path, data=data, method=method,
                          headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.load(response)
        except HTTPError as failure:
            return failure.code, json.load(failure)

    def post(self, path, body, headers=None):
        return self.call("POST", path, body, headers)

    def get(self, path):
        return self.call("GET", path)


class HttpTests(unittest.TestCase):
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
        self.client = Client(self.server.server_address[1])

    def seed(self, client=None):
        client = client or self.client
        ids = {}
        status, record = client.post("/v1/books", {**BOOKS["b01"], "id": "b01"})
        self.assertEqual(status, 201)
        ids["b01"] = record["id"]
        status, record = client.post("/v1/resources", {**RESOURCES["r01"], "id": "r01"})
        self.assertEqual(status, 201)
        ids["r01"] = record["id"]
        for school in SCHOOLS.values():
            status, _ = client.post("/v1/schools", school)
            self.assertEqual(status, 201)
        status, _ = client.post("/v1/lessons", LESSONS["l01"])
        self.assertEqual(status, 201)
        return ids

    def test_full_editor_reviewer_and_teacher_flow(self):
        ids = self.seed()
        status, cite = self.client.post("/v1/citations", {
            "book": ids["b01"], "school": "*", "resource": ids["r01"],
            "evidence": ["编辑复听记录A"]})
        self.assertEqual(status, 201)
        self.assertFalse(cite["published"])
        status, decision = self.client.post("/v1/decisions", {
            "citation": cite["citation_id"], "action": "publish", "scope": "use",
            "evidence": ["审核复听"]}, headers={"Idempotency-Key": "d-1"})
        self.assertEqual(status, 201)
        self.assertTrue(decision["current"]["published"])
        # 同幂等号重放返回同一决定。
        status, replay = self.client.post("/v1/decisions", {
            "citation": cite["citation_id"], "action": "publish", "scope": "use",
            "evidence": ["审核复听"]}, headers={"Idempotency-Key": "d-1"})
        self.assertEqual(status, 200)
        self.assertEqual(replay["decision_id"], decision["decision_id"])
        status, body = self.client.get("/v1/codes/code-87")
        self.assertEqual(status, 200)
        record = body["records"][0]
        self.assertEqual(record["book"]["isbn"], "9787300000129")
        views = {view["school"]["id"]: view for view in record["schools"]}
        self.assertEqual(views["s02"]["state"], "available")
        self.assertEqual(len(views["s01"]["deliveries"]), 1)
        status, body = self.client.get("/v1/codes/code-87?school=s01")
        self.assertEqual(len(body["records"][0]["schools"]), 1)

    def test_errors_are_actionable(self):
        status, body = self.client.get("/v1/codes/unknown-code")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not_found")
        status, body = self.client.post("/v1/books", {"isbn": "x"})
        self.assertEqual(status, 400)
        self.assertIn("field", body)
        status, body = self.client.post("/v1/citations", {})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_input")
        status, body = self.client.post("/v1/sync", {})
        self.assertEqual(status, 200)
        self.assertIn("handoffs", body)

    def test_presence_endpoint(self):
        ids = self.seed()
        status, body = self.client.post("/v1/schools/s01/presence", {"online": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["presence"]["online"])
        status, body = self.client.post("/v1/schools/s01/presence", {"online": "yes"})
        self.assertEqual(status, 400)

    def test_new_school_book_and_resource_can_be_added_after_start(self):
        self.seed()
        status, _ = self.client.post("/v1/schools", {
            "id": "s09", "mode": "online", "tz": "Asia/Shanghai", "max_minutes": 0})
        self.assertEqual(status, 201)
        status, _ = self.client.post("/v1/resources", {
            "locator": "https://x.invalid/y", "digest": "sha256:new"})
        self.assertEqual(status, 201)
        status, _ = self.client.post("/v1/books", {
            "isbn": "9787000000001", "edition": "2027春", "run": "p01",
            "code": "code-99", "page": "1", "purpose": "导入"})
        self.assertEqual(status, 201)
        status, body = self.client.get("/v1/schools")
        self.assertEqual(len(body["schools"]), 4)


class RealPartnerTests(unittest.TestCase):
    """对接 partner/server.py 的真实 HTTP 语义。"""

    def setUp(self):
        from partner.server import Partner
        from pathlib import Path
        from app.service import PartnerClient

        contract = json.loads((Path(__file__).resolve().parents[1] / "partner" / "exchange.json")
                              .read_text(encoding="utf-8"))
        self.partner_server = Partner(0, contract, disconnect=False)
        self.thread = threading.Thread(target=self.partner_server.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.partner_server.server_close)
        self.addCleanup(self.partner_server.shutdown)
        self.partner_url = ("http://127.0.0.1:" + str(self.partner_server.server_address[1])
                            + contract["route"])
        self.db = Database(":memory:")
        self.clock = Clock()
        self.service = Service(self.db, partner=PartnerClient(self.partner_url, timeout=3),
                               clock=self.clock)

    def seed_and_publish(self):
        for key in ("b01",):
            self.service.add_book({**BOOKS[key], "id": key})
        self.service.add_resource({**RESOURCES["r01"], "id": "r01"})
        for school in SCHOOLS.values():
            self.service.add_school(school)
        self.service.add_lesson(LESSONS["l01"])
        cite, _ = self.service.submit_citation({
            "book": "b01", "school": "*", "resource": "r01",
            "evidence": ["真实伙伴演练"]}, actor="editor")
        self.service.decide({"citation": cite["citation_id"], "action": "publish",
                             "evidence": ["审核"]}, actor="reviewer")
        return cite

    def test_real_partner_accepts_and_completes_stage(self):
        cite = self.seed_and_publish()
        # 伙伴要求先 accepted、第二次查询 completed；多推几轮。
        for _ in range(3):
            self.service.sync_once()
        handoffs = self.service.operations()["handoffs"]
        stages = [item for item in handoffs if item["action"] == "stage"]
        self.assertEqual(stages[0]["state"], "completed")
        self.assertTrue(stages[0]["receipt_id"].startswith("demo-"))
        delivery = self.service.school_view_view if False else None
        records = self.service.resolve_code("code-87")
        view = [s for s in records[0]["schools"] if s["school"]["id"] == "s01"][0]
        self.assertEqual(view["deliveries"][0]["state"], "delivered")

    def test_real_partner_retire_after_stage(self):
        cite = self.seed_and_publish()
        for _ in range(3):
            self.service.sync_once()
        self.service.decide({"citation": cite["citation_id"], "action": "retire",
                             "evidence": ["停用"]}, actor="reviewer")
        for _ in range(4):
            self.service.sync_once()
        handoffs = self.service.operations()["handoffs"]
        retires = [item for item in handoffs if item["action"] == "retire"]
        self.assertTrue(retires)
        self.assertEqual(retires[0]["state"], "completed")
        records = self.service.resolve_code("code-87")
        view = [s for s in records[0]["schools"] if s["school"]["id"] == "s01"][0]
        self.assertIn(view["deliveries"][0]["availability"], ("retiring", "stopped"))

    def test_missing_required_field_is_rejected_by_partner_semantics(self):
        # 该测试确认对接字段与合作方契约一致。
        contract = json.loads((__import__("pathlib").Path(__file__).resolve().parents[1]
                               / "partner" / "exchange.json").read_text(encoding="utf-8"))
        self.assertIn("stage_operation_id", contract["actions"]["retire"])
        cite = self.seed_and_publish()
        for _ in range(3):
            self.service.sync_once()
        self.service.decide({"citation": cite["citation_id"], "action": "retire",
                             "evidence": ["停用"]}, actor="reviewer")
        for _ in range(3):
            self.service.sync_once()
        # retire 请求必须带非空 stage_operation_id，否则伙伴返回 400。
        for handoff in self.partner_server.receipts.values():
            if handoff["request"]["action"] == "retire":
                self.assertTrue(handoff["request"]["stage_operation_id"])


if __name__ == "__main__":
    unittest.main()
