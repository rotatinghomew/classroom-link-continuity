"""共用测试夹具：内存库、可控时钟、可编程合作方。"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.service import Service  # noqa: E402
from app.store import Database  # noqa: E402


class Clock:
    def __init__(self, start="2026-12-01T00:00:00+08:00"):
        self.value = datetime.fromisoformat(start).astimezone(timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, **kwargs):
        self.value = self.value + timedelta(**kwargs)
        return self.value

    def set(self, value):
        self.value = datetime.fromisoformat(value).astimezone(timezone.utc)
        return self.value


class FakePartner:
    """模拟演练伙伴：先 accepted，查询第二次 completed；可注入断线。"""

    def __init__(self):
        self.calls = []
        self.records = {}
        self.disconnect_once = set()
        self.down = False
        self.fail_next_get = False
        self.accept_then_break = False
        self.blackout = False

    def post(self, body):
        self.calls.append(("POST", body))
        if self.down:
            raise OSError("network down")
        key = body["operation_id"]
        record = self.records.setdefault(key, {"request": dict(body), "reads": 0})
        if record["request"] != body:
            return 409, {"error": "conflict"}
        if key in self.disconnect_once:
            # 已经受理，再断线：调用方只看到网络错误。
            self.disconnect_once.discard(key)
            record["reads"] = 0
            raise OSError("connection reset after accept")
        if self.accept_then_break:
            # 受理成功后立即断线；在 blackout 解除前查询也不可达。
            self.accept_then_break = False
            self.blackout = True
            raise OSError("connection reset after accept")
        return 202, {"operation_id": key, "state": "accepted"}

    def get(self, operation_id):
        self.calls.append(("GET", operation_id))
        if self.down or self.blackout:
            raise OSError("network down")
        if self.fail_next_get:
            self.fail_next_get = False
            raise OSError("reset during query")
        record = self.records.get(operation_id)
        if record is None:
            return 404, {"error": "未找到该操作号"}
        record["reads"] += 1
        if record["reads"] >= 2:
            return 200, {"operation_id": operation_id, "state": "completed",
                         "receipt_id": "r-" + operation_id,
                         "request": record["request"]}
        return 200, {"operation_id": operation_id, "state": "accepted"}


BOOKS = {
    "b01": {"isbn": "9787300000129", "edition": "2026秋", "run": "p03",
            "code": "code-87", "page": "38", "purpose": "声部练习"},
    "b02": {"isbn": "9787300000129", "edition": "2026秋", "run": "p04",
            "code": "code-88", "page": "38", "purpose": "声部练习"},
    "b03": {"isbn": "9787300000136", "edition": "2026秋", "run": "p02",
            "code": "code-91", "page": "15", "purpose": "节拍示范"},
}
RESOURCES = {
    "r01": {"locator": "https://lessons.example.invalid/voice", "digest": "sha256:premix",
            "kind": "远程示范"},
    "r02": {"locator": "https://publisher.example.invalid/voice", "digest": "sha256:v2",
            "kind": "替代示范"},
    "r03": {"locator": "https://publisher.example.invalid/rhythm", "digest": "sha256:beat",
            "kind": "节拍示范"},
}
SCHOOLS = {
    "s01": {"id": "s01", "mode": "gateway", "tz": "Asia/Shanghai", "max_minutes": 90},
    "s02": {"id": "s02", "mode": "online", "tz": "Asia/Shanghai", "max_minutes": 0},
    "s03": {"id": "s03", "mode": "gateway", "tz": "Asia/Shanghai", "max_minutes": 45},
}
LESSONS = {
    "l01": {"id": "l01", "school": "s01", "book": "b01",
            "start": "2026-12-07T08:00:00+08:00", "end": "2026-12-07T08:45:00+08:00"},
    "l02": {"id": "l02", "school": "s02", "book": "b01",
            "start": "2026-12-07T08:20:00+08:00", "end": "2026-12-07T09:05:00+08:00"},
    "l03": {"id": "l03", "school": "s03", "book": "b01",
            "start": "2026-12-07T08:10:00+08:00", "end": "2026-12-07T08:55:00+08:00"},
    "l04": {"id": "l04", "school": "s01", "book": "b03",
            "start": "2026-12-07T08:00:00+08:00", "end": "2026-12-07T08:40:00+08:00"},
}


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")
        self.addCleanup(self.db.close)
        self.clock = Clock()
        self.partner = FakePartner()
        self.service = Service(self.db, partner=self.partner, clock=self.clock)
        self.books = {}
        self.resources = {}
        for key, raw in BOOKS.items():
            record, _ = self.service.add_book({**raw, "id": key})
            self.books[key] = record
        for key, raw in RESOURCES.items():
            record, _ = self.service.add_resource({**raw, "id": key})
            self.resources[key] = record
        for raw in SCHOOLS.values():
            self.service.add_school(raw)
        for raw in LESSONS.values():
            self.service.add_lesson(raw)

    # -- 快捷操作 ------------------------------------------------------
    def cite(self, book, resource, school="*", evidence=None):
        record, _ = self.service.submit_citation({
            "book": self.books[book]["id"], "school": school,
            "resource": self.resources[resource]["id"],
            "evidence": [evidence or f"{book}/{resource}/{school} 依据"],
        }, actor="editor")
        return record

    def publish(self, citation, **extra):
        record, _ = self.service.decide({
            "citation": citation["citation_id"], "action": "publish",
            "scope": "use", "evidence": ["审核复听"], **extra}, actor="reviewer")
        return record

    def retire(self, citation, scope="use", **extra):
        record, _ = self.service.decide({
            "citation": citation["citation_id"], "action": "retire",
            "scope": scope, "evidence": ["下架依据"], **extra}, actor="reviewer")
        return record

    def delivery_for(self, school, code="code-87", lesson=None):
        records = self.service.resolve_code(code)
        view = self._school_view(records, school, code)
        for delivery in view["deliveries"]:
            if lesson is None or delivery["lesson"]["id"] == lesson:
                return delivery
        return None

    def _school_view(self, records, school, code):
        for record in records:
            if record["book"]["code"] != code:
                continue
            for view in record["schools"]:
                if view["school"]["id"] == school:
                    return view
        raise AssertionError("school view missing")

    def school_view(self, school, code="code-87"):
        return self._school_view(self.service.resolve_code(code), school, code)

    def settle(self, rounds=2):
        """推进若干轮对账，模拟合作方回执陆续到达。"""
        for _ in range(rounds):
            self.service.sync_once()
