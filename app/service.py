"""审核、交付、对账与查询。

流程边界
========
- 编辑提交：书版/印刷码、资源版本、校点、课时、用途（附依据材料）。
- 审核员对具体用途发布或停用；也可按资源版本停用全部引用该版本的用途。
- 停用后：在线学校立即不再公开旧内容；网关校点生成撤回交接，
  尚未确认交付的校点也纳入处置（sweep_tasks）。
- 合作方负责真正下发/撤回；网络错误可能发生在对方已受理之后，
  因此交接先落库、重试沿用同一 operation_id。
- 替代必须是同一印刷码下另一条用途，且有自己的发布审核。

本模块可被 HTTP 服务、命令行和测试直接调用。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import timedelta

from . import schema
from .domain import (
    GATEWAY,
    ONLINE,
    all_citations_for_school,
    book_dict,
    latest_decision,
    lesson_cap,
    lesson_dict,
    publication,
    resource_dict,
    school_dict,
    version_retirement,
)
from .schema import ValidationError
from .store import dumps, loads

STAGE = "stage"
RETIRE = "retire"
def _citation_retired_by_use(conn, citation_id):
    """该用途的最新决定是否为停用（不含版本整体停用）。"""
    row = conn.execute(
        "SELECT action FROM decisions WHERE citation_id = ? "
        "ORDER BY recorded_at DESC, rowid DESC LIMIT 1", (citation_id,)
    ).fetchone()
    return row is not None and row["action"] == "retire"


def _id(prefix, seed):
    return schema.deterministic_id(prefix, seed)


def _network_error(exc):
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError))


class PartnerClient:
    """合作方 HTTP 客户端；网络异常由调用方当作“结果未知”处理。"""

    def __init__(self, base_url, timeout=3.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def post(self, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.base_url, data=data, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            payload = response.read()
            return response.status, json.loads(payload.decode("utf-8")) if payload else {}

    def get(self, operation_id):
        with urllib.request.urlopen(self.base_url + "/" + operation_id,
                                    timeout=self.timeout) as response:
            payload = response.read()
            return response.status, json.loads(payload.decode("utf-8")) if payload else {}


class Service:
    def __init__(self, db, partner: PartnerClient | None = None, clock=None):
        self.db = db
        self.partner = partner
        self.clock = clock or schema.now
        self._sync_lock = threading.RLock()

    # ================================================================ 资料

    def add_book(self, raw, *, actor="editor", evidence=None):
        book = schema.normalise_book(raw)
        evidence = schema.require_evidence(evidence, required=False)
        at = schema.format_instant(self.clock())
        with self.db.write() as conn:
            existing = self._find_book(conn, book)
            if existing is not None:
                if (existing["page"], existing["purpose"]) != (book["page"], book["purpose"]):
                    raise ValidationError(
                        "该印刷码已登记为其他页码或页内用途；已印的码不能改用途",
                        field="code", status=409, code="book_conflict")
                return book_dict(existing), False
            book_id = book.get("id") or _id("bk_", schema.book_key(book))
            if conn.execute("SELECT 1 FROM books WHERE id = ?", (book_id,)).fetchone():
                raise ValidationError("book.id 已被其他印刷码使用", field="id",
                                      status=409, code="id_conflict")
            conn.execute(
                "INSERT INTO books (id, isbn, edition, run, code, page, purpose, created_at, "
                "created_by, evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (book_id, *schema.book_key(book), book["page"], book["purpose"], at,
                 actor, dumps(evidence)),
            )
            row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        return book_dict(row), True

    def add_resource(self, raw, *, actor="editor", evidence=None):
        resource = schema.normalise_resource(raw)
        evidence = schema.require_evidence(evidence, required=False)
        at = schema.format_instant(self.clock())
        with self.db.write() as conn:
            existing = conn.execute(
                "SELECT * FROM resources WHERE locator = ? AND digest = ?",
                (resource["locator"], resource["digest"]),
            ).fetchone()
            if existing is not None:
                return resource_dict(existing), False
            resource_id = resource.get("id") or _id(
                "rs_", {"locator": resource["locator"], "digest": resource["digest"]})
            if conn.execute("SELECT 1 FROM resources WHERE id = ?", (resource_id,)).fetchone():
                raise ValidationError("resource.id 已被其他资源版本使用", field="id",
                                      status=409, code="id_conflict")
            conn.execute(
                "INSERT INTO resources (id, locator, digest, kind, notes, created_at, "
                "created_by, evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (resource_id, resource["locator"], resource["digest"], resource["kind"],
                 resource["notes"], at, actor, dumps(evidence)),
            )
            row = conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
        return resource_dict(row), True

    def add_school(self, raw, *, actor="editor", evidence=None):
        school = schema.normalise_school(raw)
        evidence = schema.require_evidence(evidence, required=False)
        at = schema.format_instant(self.clock())
        with self.db.write() as conn:
            existing = conn.execute("SELECT * FROM schools WHERE id = ?", (school["id"],)).fetchone()
            if existing is not None:
                if any(existing[key] != school[key] for key in
                       ("mode", "tz", "max_minutes", "name", "lan_gateway")):
                    raise ValidationError(
                        "校点已登记且接入参数不同；参数变更请登记新校点",
                        field="id", status=409, code="school_conflict")
                return school_dict(existing), False
            conn.execute(
                "INSERT INTO schools (id, mode, tz, max_minutes, name, lan_gateway, created_at, "
                "created_by, evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (school["id"], school["mode"], school["tz"], school["max_minutes"],
                 school["name"], school["lan_gateway"], at, actor, dumps(evidence)),
            )
            row = conn.execute("SELECT * FROM schools WHERE id = ?", (school["id"],)).fetchone()
            conn.execute(
                "INSERT OR IGNORE INTO presence (school, online, updated_at) VALUES (?, 0, ?)",
                (school["id"], at),
            )
        return school_dict(row), True

    def add_lesson(self, raw, *, actor="editor", evidence=None):
        evidence = schema.require_evidence(evidence, required=False)
        now = self.clock()
        at = schema.format_instant(now)
        with self.db.write() as conn:
            schools = {row["id"]: school_dict(row) for row in conn.execute("SELECT * FROM schools")}
            books = {row["id"]: row for row in conn.execute("SELECT * FROM books")}
            lesson = schema.normalise_lesson(raw, schools, books)
            existing = conn.execute("SELECT * FROM lessons WHERE id = ?", (lesson["id"],)).fetchone()
            if existing is not None:
                same = (existing["school"] == lesson["school"]
                        and existing["book"] == lesson["book"]
                        and existing["start_utc"] == schema.format_instant(lesson["start"])
                        and existing["end_utc"] == schema.format_instant(lesson["end"]))
                if not same:
                    raise ValidationError("课时号已存在且内容不同；请用新课时号", field="id",
                                          status=409, code="lesson_conflict")
                return schema.lesson_brief(lesson), False
            conn.execute(
                "INSERT INTO lessons (id, school, book, start_utc, end_utc, created_at, "
                "created_by, evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (lesson["id"], lesson["school"], lesson["book"],
                 schema.format_instant(lesson["start"]), schema.format_instant(lesson["end"]),
                 at, actor, dumps(evidence)),
            )
            row = conn.execute("SELECT * FROM lessons WHERE id = ?", (lesson["id"],)).fetchone()
            brief = schema.lesson_brief(lesson_dict(row))
            # 已发布的用途遇到新课时：立即补一条下发计划。
            self._plan_book(conn, lesson["book"], now)
        self.sync_once(now=now)
        return brief, True

    # ================================================================ 送审

    def submit_citation(self, raw, *, actor="editor"):
        """提交一条用途；同一印刷码 + 学校范围 + 资源版本只登记一条。

        资源版本升级时，为同一印刷码另行提交使用新版本（或替代资源）的用途；
        旧用途与其依据保持不变。
        """
        book_ref = raw.get("book")
        if not isinstance(book_ref, (dict, str)):
            raise ValidationError("citation.book 必须是书版对象或已登记的书版记录号", field="book")
        school = schema.require_text(raw.get("school"), "citation.school", max_length=64)
        resource_ref = raw.get("resource")
        if not isinstance(resource_ref, (dict, str)):
            raise ValidationError("citation.resource 必须是资源对象或已登记的资源记录号",
                                  field="resource")
        evidence = schema.require_evidence(raw.get("evidence"), required=True)
        now = self.clock()
        at = schema.format_instant(now)
        with self.db.write() as conn:
            if school != schema.ALL_SCHOOLS and conn.execute(
                    "SELECT 1 FROM schools WHERE id = ?", (school,)).fetchone() is None:
                raise ValidationError(f"school 引用了不存在的校点 {school}", field="school",
                                      status=404, code="not_found")
            book = self._resolve_book(conn, book_ref)
            resource = self._resolve_resource(conn, resource_ref)
            existing = conn.execute(
                "SELECT * FROM citations WHERE book_id = ? AND school = ? AND resource_id = ?",
                (book["id"], school, resource["id"]),
            ).fetchone()
            if existing is not None:
                if loads(existing["evidence"]) != evidence:
                    # 同一用途重复送审但依据不同：保留最初依据，要求编辑确认。
                    raise ValidationError(
                        "该印刷码、学校范围与资源版本已送审；如依据已更新请用新的资源版本",
                        field="evidence", status=409, code="citation_conflict")
                return self._citation_view(conn, existing), False
            citation_id = _id("ct_", {"book": book["id"], "school": school,
                                      "resource": resource["id"]})
            conn.execute(
                "INSERT INTO citations (id, book_id, school, resource_id, evidence, "
                "submitted_at, submitted_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (citation_id, book["id"], school, resource["id"], dumps(evidence), at, actor),
            )
            row = conn.execute("SELECT * FROM citations WHERE id = ?", (citation_id,)).fetchone()
            view = self._citation_view(conn, row)
        return view, True

    def _resolve_book(self, conn, ref):
        if isinstance(ref, str):
            row = conn.execute("SELECT * FROM books WHERE id = ?", (ref,)).fetchone()
            if row is None:
                raise ValidationError("书版不存在", field="book", status=404, code="not_found")
            return row
        if not isinstance(ref, dict):
            raise ValidationError("book 必须是书版对象或印刷码记录号", field="book")
        if ref.get("id") is not None:
            row = conn.execute("SELECT * FROM books WHERE id = ?",
                               (schema.require_id(ref["id"], "book.id"),)).fetchone()
            if row is None:
                raise ValidationError("书版不存在", field="book", status=404, code="not_found")
            return row
        book = schema.normalise_book(ref)
        row = self._find_book(conn, book)
        if row is None:
            raise ValidationError(
                "该印刷码尚未登记；请先登记书版与印次", field="book",
                status=404, code="not_found")
        return row

    def _resolve_resource(self, conn, ref):
        if isinstance(ref, str):
            row = conn.execute("SELECT * FROM resources WHERE id = ?", (ref,)).fetchone()
            if row is None:
                raise ValidationError("资源版本不存在", field="resource", status=404,
                                      code="not_found")
            return row
        if not isinstance(ref, dict):
            raise ValidationError("resource 必须是资源对象", field="resource")
        if ref.get("id") is not None:
            row = conn.execute("SELECT * FROM resources WHERE id = ?",
                               (schema.require_id(ref["id"], "resource.id"),)).fetchone()
            if row is None:
                raise ValidationError("资源版本不存在", field="resource", status=404,
                                      code="not_found")
            return row
        resource = schema.normalise_resource(ref)
        row = conn.execute(
            "SELECT * FROM resources WHERE locator = ? AND digest = ?",
            (resource["locator"], resource["digest"]),
        ).fetchone()
        if row is None:
            raise ValidationError(
                "该资源版本尚未登记；请先登记资源（locator + digest）", field="resource",
                status=404, code="not_found")
        return row

    def _find_book(self, conn, book):
        return conn.execute(
            "SELECT * FROM books WHERE isbn = ? AND edition = ? AND run = ? AND code = ?",
            schema.book_key(book),
        ).fetchone()

    def _citation_view(self, conn, row):
        book = conn.execute("SELECT * FROM books WHERE id = ?", (row["book_id"],)).fetchone()
        resource = conn.execute("SELECT * FROM resources WHERE id = ?",
                                (row["resource_id"],)).fetchone()
        published, reason, decision, _ = publication(conn, row)
        return {
            "citation_id": row["id"],
            "book": book_dict(book),
            "school": row["school"],
            "resource": resource_dict(resource),
            "evidence": loads(row["evidence"]),
            "submitted_at": row["submitted_at"],
            "published": published,
            "status": reason,
            "decision": decision.brief() if decision else None,
        }

    # ================================================================ 审核

    def decide(self, raw, *, actor=None, idempotency_key=None):
        """记录审核决定。

        scope=use：只影响这条用途，可发布或停用。
        scope=resource_version：按资源版本停用所有引用该版本的用途，不可发布。
        """
        actor = actor or raw.get("actor") or "reviewer"
        action = schema.require_choice(raw.get("action"), "action", ("publish", "retire"))
        scope = schema.require_choice(raw.get("scope", "use"), "scope",
                                      ("use", "resource_version"))
        if scope == "resource_version" and action != "retire":
            raise ValidationError("按资源版本只能停用，不能发布", field="action")
        evidence = schema.require_evidence(raw.get("evidence"), required=True)
        note = schema.require_optional_text(raw.get("note"), "note", max_length=2048)
        key = idempotency_key
        if key is not None:
            key = schema.require_text(key, "Idempotency-Key", max_length=128)
        now = self.clock()
        at = schema.format_instant(now)
        request_digest = schema.digest_of({
            "citation": raw.get("citation"), "action": action, "scope": scope,
            "actor": actor, "evidence": evidence, "note": note,
        })
        with self.db.write() as conn:
            citation = self._resolve_citation(conn, raw.get("citation"))
            if key is not None:
                prior = conn.execute("SELECT * FROM decisions WHERE idempotency_key = ?",
                                     (key,)).fetchone()
                if prior is not None:
                    if prior["request_digest"] != request_digest:
                        raise ValidationError("相同幂等号对应不同审核决定", status=409,
                                              code="idempotency_conflict")
                    return self._decision_view(conn, prior), False
            prior_same = conn.execute(
                "SELECT * FROM decisions WHERE request_digest = ?", (request_digest,)
            ).fetchone()
            if prior_same is not None:
                return self._decision_view(conn, prior_same), False

            if action == "publish":
                if _citation_retired_by_use(conn, citation["id"]):
                    raise ValidationError(
                        "该用途已被停用；恢复公开需另行送审替代资源，不能补签旧用途",
                        status=409, code="use_retired")
                retirement = version_retirement(conn, citation["resource_id"])
                if retirement is not None:
                    raise ValidationError(
                        "该资源版本已被整体停用，不能重新发布；请另送审替代资源",
                        status=409, code="resource_version_retired")

            decision_id = _id("dc_", {"digest": request_digest, "actor": actor, "at": at})
            conn.execute(
                "INSERT INTO decisions (id, citation_id, action, scope, target_resource_id, "
                "evidence, note, actor, request_digest, recorded_at, effective_at, "
                "idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (decision_id, citation["id"], action, scope,
                 citation["resource_id"] if scope == "resource_version" else None,
                 dumps(evidence), note, actor, request_digest, at, at, key),
            )
            if scope == "resource_version":
                conn.execute(
                    "INSERT OR IGNORE INTO version_retirements (id, resource_id, decision_id, "
                    "evidence, recorded_at) VALUES (?, ?, ?, ?, ?)",
                    (_id("vr_", {"resource": citation["resource_id"]}),
                     citation["resource_id"], decision_id, dumps(evidence), at),
                )
            # 审核决定与交付/撤回任务在同一事务里落地，重启后仍可继续。
            self._apply_decision(conn, citation, action, scope, now)
            row = conn.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            view = self._decision_view(conn, row)
        self.sync_once(now=now)
        return view, True

    def _resolve_citation(self, conn, ref):
        if isinstance(ref, dict):
            citation_id = ref.get("id")
        elif isinstance(ref, str):
            citation_id = ref
        else:
            raise ValidationError("decision.citation 必须是引用对象或引用号", field="citation")
        if not isinstance(citation_id, str):
            raise ValidationError("decision.citation.id 缺失", field="citation")
        row = conn.execute("SELECT * FROM citations WHERE id = ?",
                           (schema.require_id(citation_id, "citation.id"),)).fetchone()
        if row is None:
            raise ValidationError("引用不存在", field="citation", status=404, code="not_found")
        return row

    def _decision_view(self, conn, row):
        decision = latest_decision(conn, row["citation_id"])
        citation = conn.execute("SELECT * FROM citations WHERE id = ?",
                                (row["citation_id"],)).fetchone()
        published, reason, _, _ = publication(conn, citation)
        return {
            "decision_id": row["id"],
            "citation": row["citation_id"],
            "action": row["action"],
            "scope": row["scope"],
            "target_resource": row["target_resource_id"],
            "actor": row["actor"],
            "recorded_at": row["recorded_at"],
            "evidence": loads(row["evidence"]),
            "note": row["note"],
            "current": {"published": published, "status": reason},
            "sync": self._handoff_counts(conn),
        }

    def _apply_decision(self, conn, citation, action, scope, now):
        """决定落库后的连带处置。同事务完成，重启后可继续。"""
        if action == "publish":
            self._plan_book(conn, citation["book_id"], now)
            return
        if scope == "resource_version":
            affected = conn.execute(
                "SELECT * FROM citations WHERE resource_id = ?", (citation["resource_id"],)
            ).fetchall()
        else:
            affected = [citation]
        for use in affected:
            self._retire_use_effects(conn, use, now)

    def _retire_use_effects(self, conn, citation, now):
        at = schema.format_instant(now)
        # 1. 该用途的交付：请求撤回或标记未交付。
        deliveries = conn.execute(
            "SELECT * FROM deliveries WHERE citation_id = ?", (citation["id"],)
        ).fetchall()
        for delivery in deliveries:
            self._request_retire(conn, delivery, now, "use_retired")
        # 2. 该用途覆盖的网关校点：没有交付记录但仍可能有已下发的包 → 纳入处置。
        #    只针对曾经发布过的用途，避免对从未有过内容可发的送审制造虚假待办。
        ever_published = conn.execute(
            "SELECT 1 FROM decisions WHERE citation_id = ? AND action = 'publish' LIMIT 1",
            (citation["id"],),
        ).fetchone() is not None
        if not ever_published:
            return
        for school_row in self._schools_in_scope(conn, citation):
            if school_row["mode"] != GATEWAY:
                continue
            has_delivery = conn.execute(
                "SELECT 1 FROM deliveries WHERE school = ? AND citation_id = ? LIMIT 1",
                (school_row["id"], citation["id"]),
            ).fetchone()
            lessons = conn.execute(
                "SELECT 1 FROM lessons WHERE school = ? AND book = ? AND end_utc > ? LIMIT 1",
                (school_row["id"], citation["book_id"], at),
            ).fetchone()
            if has_delivery is None and lessons is not None:
                sweep_id = _id("sw_", {"cause": "unknown_delivery",
                                       "school": school_row["id"], "citation": citation["id"]})
                conn.execute(
                    "INSERT OR IGNORE INTO sweep_tasks (id, cause, school, book_id, resource_id, "
                    "citation_id, detail, created_at) VALUES (?, 'unknown_delivery', ?, ?, ?, ?, ?, ?)",
                    (sweep_id, school_row["id"], citation["book_id"], citation["resource_id"],
                     citation["id"],
                     dumps({"reason": "no_delivery_record", "must_confirm": True}), at),
                )

    def _schools_in_scope(self, conn, citation):
        if citation["school"] == schema.ALL_SCHOOLS:
            return conn.execute("SELECT * FROM schools ORDER BY id").fetchall()
        row = conn.execute("SELECT * FROM schools WHERE id = ?", (citation["school"],)).fetchone()
        return [row] if row else []

    # ================================================================ 交付

    def _plan_book(self, conn, book_id, now):
        """为该书版重新评估每所网关学校当前的可用包。"""
        schools = conn.execute("SELECT * FROM schools ORDER BY id").fetchall()
        for school_row in schools:
            if school_row["mode"] != GATEWAY:
                continue
            self._plan_school_book(conn, school_row, book_id, now)

    def _plan_school_book(self, conn, school_row, book_id, now):
        winner = self._current_use(conn, book_id, school_row["id"], now)
        lessons = conn.execute(
            "SELECT * FROM lessons WHERE school = ? AND book = ? AND end_utc > ? "
            "ORDER BY start_utc, id",
            (school_row["id"], book_id, schema.format_instant(now)),
        ).fetchall()
        # 现有交付中，不再对应当前公开用途的要撤回；课时自然结束不算撤回。
        # 撤回排在准备新包之前，使“换包”在同一次规划里形成明确先后。
        if winner is None:
            for delivery in conn.execute(
                    "SELECT * FROM deliveries WHERE school = ? AND book_id = ?",
                    (school_row["id"], book_id)).fetchall():
                if delivery["state"] in ("retired", "cancelled", "failed"):
                    continue
                self._request_retire(conn, delivery, now, "no_current_publication")
            return
        for delivery in conn.execute(
                "SELECT * FROM deliveries WHERE school = ? AND book_id = ?",
                (school_row["id"], book_id)).fetchall():
            if delivery["state"] in ("retired", "cancelled", "failed"):
                continue
            # 只有“内容不再是当前发布”的包才需要撤回；课时自然结束不作为撤回，
            # 由时间判定为离线窗口结束，避免把正常到期说成停用。
            if delivery["citation_id"] != winner["citation_id"]:
                self._request_retire(conn, delivery, now, "superseded")
        citation = conn.execute("SELECT * FROM citations WHERE id = ?",
                                (winner["citation_id"],)).fetchone()
        resource = conn.execute("SELECT * FROM resources WHERE id = ?",
                                (citation["resource_id"],)).fetchone()
        if resource is None:
            return
        for lesson_row in lessons:
            lesson = lesson_dict(lesson_row)
            lease_until = lesson_cap(
                school_dict(school_row), lesson,
                lesson["end"] + timedelta(minutes=school_row["max_minutes"]))
            self._ensure_delivery(conn, school_row, citation, resource, lesson_row,
                                  lease_until, now)

    def _ensure_delivery(self, conn, school_row, citation, resource, lesson_row, lease_until, now):
        at = schema.format_instant(now)
        existing = conn.execute(
            "SELECT * FROM deliveries WHERE school = ? AND citation_id = ? AND resource_id = ? "
            "AND lesson_id = ?",
            (school_row["id"], citation["id"], resource["id"], lesson_row["id"]),
        ).fetchone()
        if existing is not None:
            return existing
        delivery_id = _id("dl_", {"school": school_row["id"], "citation": citation["id"],
                                  "resource": resource["id"], "lesson": lesson_row["id"]})
        conn.execute(
            "INSERT INTO deliveries (id, school, citation_id, book_id, resource_id, lesson_id, "
            "package_digest, package_locator, package_kind, lease_until, state, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (delivery_id, school_row["id"], citation["id"], citation["book_id"], resource["id"],
             lesson_row["id"], resource["digest"], resource["locator"], resource["kind"],
             schema.format_instant(lease_until), at, at),
        )
        delivery = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
        self._ensure_stage(conn, delivery, now)
        return delivery

    def _ensure_stage(self, conn, delivery, now):
        at = schema.format_instant(now)
        existing = conn.execute(
            "SELECT * FROM handoffs WHERE delivery_id = ? AND action = ?",
            (delivery["id"], STAGE),
        ).fetchone()
        if existing is not None:
            return existing
        request = {
            "action": STAGE,
            "school": delivery["school"],
            "use_id": delivery["citation_id"],
            "package_digest": delivery["package_digest"],
            "lease_until": delivery["lease_until"],
        }
        operation_id = _id("hx_", {"delivery": delivery["id"], "action": STAGE})
        conn.execute(
            "INSERT INTO handoffs (id, operation_id, delivery_id, action, request, state, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
            (_id("hf_", operation_id), operation_id, delivery["id"], STAGE,
             dumps(request), at, at),
        )
        return conn.execute("SELECT * FROM handoffs WHERE operation_id = ?",
                            (operation_id,)).fetchone()

    def _request_retire(self, conn, delivery, now, reason):
        """记录撤回意图。

        - 从未发出下发单：本地直接确认不存在待领的包，无需外部撤回。
        - 下发单已发出（含结果未知）：保留原操作号，发给合作方撤回。
        - 已在撤回中：不重复建单。
        """
        if delivery["state"] in ("retired", "cancelled", "failed"):
            return
        at = schema.format_instant(now)
        stage = conn.execute(
            "SELECT * FROM handoffs WHERE delivery_id = ? AND action = ?",
            (delivery["id"], STAGE),
        ).fetchone()
        existing = conn.execute(
            "SELECT * FROM handoffs WHERE delivery_id = ? AND action = ?",
            (delivery["id"], RETIRE),
        ).fetchone()
        if existing is not None:
            if delivery["retired_at"] is None:
                conn.execute(
                    "UPDATE deliveries SET retired_at = ?, retired_reason = ?, state = 'retiring', "
                    "updated_at = ? WHERE id = ?", (at, reason, at, delivery["id"]))
            return
        if stage is None:
            conn.execute(
                "UPDATE deliveries SET retired_at = ?, retired_reason = ?, state = 'retired', "
                "updated_at = ? WHERE id = ?", (at, reason, at, delivery["id"]))
            self._event(conn, "-", delivery["id"], "cancelled_before_stage",
                        {"reason": reason}, at)
            self._resolve_sweeps(delivery["school"], delivery["citation_id"], at)
            return
        if stage["state"] == "pending" and stage["attempts"] == 0:
            # 请求从未发出：撤销本地待发单即可。
            conn.execute(
                "UPDATE handoffs SET state = 'cancelled', updated_at = ? WHERE id = ?",
                (at, stage["id"]))
            conn.execute(
                "UPDATE deliveries SET retired_at = ?, retired_reason = ?, state = 'retired', "
                "updated_at = ? WHERE id = ?", (at, reason, at, delivery["id"]))
            self._event(conn, stage["operation_id"], delivery["id"], "cancelled_before_stage",
                        {"reason": reason}, at)
            self._resolve_sweeps(delivery["school"], delivery["citation_id"], at)
            return
        # 下发单结果未知（曾经发送但没拿到回执）：停止补发，只保留查询，
        # 既不能在停用后补签新包，也不能把“可能已领过”当成“已经领到”。
        if stage["state"] == "pending":
            conn.execute(
                "UPDATE handoffs SET state = 'unknown', last_error = 'superseded_by_retire', "
                "updated_at = ? WHERE id = ?", (at, stage["id"]))
        if delivery["retired_at"] is None:
            conn.execute(
                "UPDATE deliveries SET retired_at = ?, retired_reason = ?, state = 'retiring', "
                "updated_at = ? WHERE id = ?", (at, reason, at, delivery["id"]))
        request = {
            "action": RETIRE,
            "school": delivery["school"],
            "use_id": delivery["citation_id"],
            "package_digest": delivery["package_digest"],
            "stage_operation_id": stage["operation_id"],
        }
        operation_id = _id("hx_", {"delivery": delivery["id"], "action": RETIRE})
        conn.execute(
            "INSERT INTO handoffs (id, operation_id, delivery_id, action, request, state, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
            (_id("hf_", operation_id), operation_id, delivery["id"], RETIRE,
             dumps(request), at, at),
        )

    # ================================================================ 合作方同步

    def sync_once(self, now=None, limit=200):
        """推进一轮下发/撤回与回执对账。可重复调用，重启后继续。"""
        now = now or self.clock()
        with self._sync_lock:
            self._dispatch_pending(now, limit)
            self._poll_open(now, limit)
            self._settle(now)

    def _dispatch_pending(self, now, limit):
        if self.partner is None:
            return
        rows = self._fetch(
            "SELECT operation_id FROM handoffs WHERE state = 'pending' ORDER BY created_at, id "
            "LIMIT ?", (limit,))
        for row in rows:
            self._send_one(row["operation_id"], now)

    def _send_one(self, operation_id, now):
        handoff = self._one("SELECT * FROM handoffs WHERE operation_id = ?", (operation_id,))
        if handoff is None or handoff["state"] != "pending":
            return
        body = json.loads(handoff["request"])
        body["operation_id"] = operation_id
        at = schema.format_instant(now)
        try:
            status, payload = self.partner.post(body)
        except Exception as exc:  # 对方可能已经受理，然后再断线。
            if not _network_error(exc):
                raise
            self._write(
                "UPDATE handoffs SET last_error = ?, attempts = attempts + 1, updated_at = ? "
                "WHERE operation_id = ?",
                (f"transport:{exc.__class__.__name__}", at, operation_id))
            self._event_external(operation_id, handoff["delivery_id"], "dispatch_uncertain",
                                 {"error": exc.__class__.__name__}, at)
            # 立刻查一次，尽量把“已受理但回执丢失”补回来。
            self._poll_one(operation_id, now)
            return
        if status in (200, 201, 202):
            state = (payload or {}).get("state") or "accepted"
            self._write(
                "UPDATE handoffs SET state = ?, partner_state = ?, receipt_id = COALESCE(?, "
                "receipt_id), last_error = NULL, attempts = attempts + 1, updated_at = ? "
                "WHERE operation_id = ?",
                ("completed" if state == "completed" else "accepted", state,
                 (payload or {}).get("receipt_id"), at, operation_id))
            self._event_external(operation_id, handoff["delivery_id"], "accepted",
                                 payload, at)
            if state == "completed":
                self._complete(operation_id, payload, now)
        elif status == 409:
            self._write(
                "UPDATE handoffs SET state = 'failed', last_error = 'partner_conflict', "
                "attempts = attempts + 1, updated_at = ? WHERE operation_id = ?",
                (at, operation_id))
        elif status in (500, 502, 503, 504):
            self._write(
                "UPDATE handoffs SET attempts = attempts + 1, last_error = ?, updated_at = ? "
                "WHERE operation_id = ?", (f"http_{status}", at, operation_id))
        else:
            self._write(
                "UPDATE handoffs SET state = 'failed', last_error = ?, attempts = attempts + 1, "
                "updated_at = ? WHERE operation_id = ?",
                (f"http_{status}", at, operation_id))

    def _poll_open(self, now, limit):
        if self.partner is None:
            return
        rows = self._fetch(
            "SELECT operation_id FROM handoffs WHERE state IN ('accepted', 'unknown') "
            "ORDER BY updated_at, id LIMIT ?", (limit,))
        for row in rows:
            self._poll_one(row["operation_id"], now)

    def _poll_one(self, operation_id, now):
        handoff = self._one("SELECT * FROM handoffs WHERE operation_id = ?", (operation_id,))
        if handoff is None:
            return
        at = schema.format_instant(now)
        try:
            status, payload = self.partner.get(operation_id)
        except Exception as exc:
            if not _network_error(exc):
                raise
            self._write(
                "UPDATE handoffs SET last_error = ?, updated_at = ? WHERE operation_id = ?",
                (f"transport:{exc.__class__.__name__}", at, operation_id))
            return
        if status == 404:
            # 对方没有这张单：可能从未受理，也可能对方重启清空了演练回执。
            # 保留待重试并明确记录，不能当作成功，也不能当作没发过。
            self._write(
                "UPDATE handoffs SET last_error = 'partner_unknown', updated_at = ? "
                "WHERE operation_id = ?", (at, operation_id))
            return
        if status != 200:
            self._write(
                "UPDATE handoffs SET last_error = ?, updated_at = ? WHERE operation_id = ?",
                (f"http_{status}", at, operation_id))
            return
        payload = payload or {}
        request = payload.get("request")
        if request is not None:
            expected = json.loads(handoff["request"])
            expected["operation_id"] = operation_id
            if request != expected:
                self._write(
                    "UPDATE handoffs SET state = 'failed', last_error = 'partner_mismatch', "
                    "updated_at = ? WHERE operation_id = ?", (at, operation_id))
                return
        partner_state = payload.get("state")
        if partner_state == "completed":
            self._complete(operation_id, payload, now)
        elif partner_state == "accepted":
            self._write(
                "UPDATE handoffs SET state = 'accepted', partner_state = 'accepted', "
                "receipt_id = COALESCE(?, receipt_id), last_error = NULL, updated_at = ? "
                "WHERE operation_id = ?",
                (payload.get("receipt_id"), at, operation_id))

    def _complete(self, operation_id, payload, now):
        handoff = self._one("SELECT * FROM handoffs WHERE operation_id = ?", (operation_id,))
        if handoff is None or handoff["state"] == "completed":
            return
        delivery = self._one("SELECT * FROM deliveries WHERE id = ?", (handoff["delivery_id"],))
        at = schema.format_instant(now)
        self._write(
            "UPDATE handoffs SET state = 'completed', partner_state = 'completed', "
            "receipt_id = COALESCE(?, receipt_id), attempts = attempts + 1, last_error = NULL, "
            "completed_at = ?, updated_at = ? WHERE operation_id = ?",
            ((payload or {}).get("receipt_id"), at, at, operation_id))
        self._event_external(operation_id, handoff["delivery_id"], "completed", payload, at)
        if delivery is None:
            return
        if handoff["action"] == STAGE:
            if delivery["retired_at"] is not None or delivery["state"] in (
                    "retiring", "retired", "cancelled", "failed"):
                # 后到的旧回执：记录“该领过哪一包”，但不恢复当前可用。
                self._write(
                    "UPDATE deliveries SET received_at = COALESCE(received_at, ?), "
                    "state = CASE WHEN state IN ('retired', 'cancelled') THEN state ELSE 'retiring' END, "
                    "updated_at = ? WHERE id = ?",
                    (at, at, delivery["id"]))
                self._event_external(operation_id, delivery["id"],
                                     "late_stage_after_retire",
                                     {"received_at": at, "kept": "retired"}, at)
            else:
                self._write(
                    "UPDATE deliveries SET state = 'delivered', received_at = COALESCE(received_at, ?), "
                    "updated_at = ? WHERE id = ? AND state IN ('pending', 'staging')",
                    (at, at, delivery["id"]))
                self._resolve_sweeps(delivery["school"], delivery["citation_id"], at,
                                     delivery_id=delivery["id"])
        else:
            self._write(
                "UPDATE deliveries SET state = CASE WHEN state = 'retired' THEN 'retired' "
                "ELSE 'retiring' END, updated_at = ? WHERE id = ?", (at, delivery["id"]))
            self._resolve_sweeps(delivery["school"], delivery["citation_id"], at,
                                 delivery_id=delivery["id"])

    def _settle(self, now):
        """把撤回中/已下发的包推进到与事实相符的状态。

        停止的“确认”必须同时有：合作方撤回已完成（或包从未发出），
        以及网关重新联网（或离线窗口已结束）。离线中的网关不能算已收回。
        """
        at = schema.format_instant(now)
        rows = self._fetch(
            "SELECT * FROM deliveries WHERE state IN ('retiring', 'delivered', 'stale')")
        for row in rows:
            school = self._one("SELECT * FROM schools WHERE id = ?", (row["school"],))
            lesson_row = self._one("SELECT * FROM lessons WHERE id = ?", (row["lesson_id"],))
            if school is None or lesson_row is None:
                continue
            lesson = lesson_dict(lesson_row)
            until = lesson_cap(school_dict(school), lesson,
                               schema.parse_stored_instant(row["lease_until"]))
            if row["state"] == "retiring":
                confirmed = self._stop_confirmed(row, school, until, now)
                if not confirmed:
                    continue
                self._write(
                    "UPDATE deliveries SET state = 'retired', updated_at = ? WHERE id = ?",
                    (at, row["id"]))
                self._event_external("-", row["id"], "retire_confirmed",
                                     {"at": at,
                                      "usable_until": schema.format_instant(until),
                                      "basis": confirmed}, at)
                self._resolve_sweeps(row["school"], row["citation_id"], at,
                                     delivery_id=row["id"])
            elif row["state"] == "delivered" and until <= now:
                self._write(
                    "UPDATE deliveries SET state = 'expired', updated_at = ? WHERE id = ?",
                    (at, row["id"]))

    def _stop_confirmed(self, delivery, school, until, now):
        """返回确认依据，未确认返回 None。"""
        if delivery["state"] == "retired":
            return "already_retired"
        if until <= now:
            # 离线许可到期：教室不可能再用这包，无论网关是否回话。
            return "offline_window_ended"
        if delivery["retired_reason"] == "cancelled_before_stage":
            return "never_staged"
        retire = self._one(
            "SELECT * FROM handoffs WHERE delivery_id = ? AND action = ?",
            (delivery["id"], RETIRE))
        if retire is not None and retire["state"] == "completed":
            if school["mode"] == ONLINE:
                return "online_withdrawn"
            presence_row = self._one("SELECT * FROM presence WHERE school = ?",
                                     (delivery["school"],))
            if presence_row is not None and presence_row["online"]:
                completed = retire["completed_at"] or retire["updated_at"]
                if presence_row["updated_at"] >= completed:
                    return "gateway_reconnected_after_withdrawal"
        if delivery["state"] == "retiring" and delivery["retired_at"] is not None:
            presence_row = self._one("SELECT * FROM presence WHERE school = ?",
                                     (delivery["school"],))
            if (presence_row is not None and presence_row["online"]
                    and presence_row["updated_at"] >= delivery["retired_at"]):
                # 网关已重新联网并收到停用：即使合作方撤回回执尚未到，也可确认停止。
                return "gateway_reconnected_after_stop"
        return None

    # ================================================================ 网关在线状态

    def set_presence(self, school_id, online, *, actor="school"):
        now = self.clock()
        at = schema.format_instant(now)
        with self.db.write() as conn:
            if conn.execute("SELECT 1 FROM schools WHERE id = ?", (school_id,)).fetchone() is None:
                raise ValidationError("校点不存在", field="school", status=404, code="not_found")
            conn.execute(
                "INSERT INTO presence (school, online, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(school) DO UPDATE SET online = excluded.online, "
                "updated_at = excluded.updated_at",
                (school_id, 1 if online else 0, at))
            if online:
                # 网关重新联网：已完成撤回或已有停用记录的包可以确认停止；
                # 尚未查清是否领过旧包的处置项由复核人员继续跟进（不自动关闭）。
                for row in conn.execute(
                        "SELECT * FROM deliveries WHERE school = ? AND state = 'retiring'",
                        (school_id,)).fetchall():
                    handoff = conn.execute(
                        "SELECT * FROM handoffs WHERE delivery_id = ? AND action = ?",
                        (row["id"], RETIRE)).fetchone()
                    if handoff is None or handoff["state"] == "completed":
                        conn.execute(
                            "UPDATE deliveries SET state = 'retired', updated_at = ? WHERE id = ?",
                            (at, row["id"]))
                        self._event(conn, "-", row["id"], "retire_confirmed_online",
                                    {"presence": at}, at)
                        self._resolve_sweeps(school_id, row["citation_id"], at)
        self.sync_once(now=now)
        return self.school_state_view(school_id)

    # ================================================================ 当前可用

    def _current_use(self, conn, book_id, school, now):
        """某书版在某学校当前的公开用途。

        优先级：仅覆盖该校的用途 > 覆盖全部校点的用途；同层取最近审核决定者。
        只有存在有效发布决定、且资源版本未整体停用的用途才参与。
        """
        candidates = []
        for citation in all_citations_for_school(conn, book_id, school):
            published, reason, decision, _ = publication(conn, citation)
            if not published:
                continue
            candidates.append((citation, decision))
        if not candidates:
            return None
        # 仅覆盖本校的用途优先于覆盖全部校点的用途；同层以最近的审核决定为准。
        candidates.sort(
            key=lambda item: (1 if item[0]["school"] == school else 0,
                              item[1].recorded_at, item[1].sequence),
            reverse=True,
        )
        citation, decision = candidates[0]
        return {
            "citation_id": citation["id"],
            "citation": citation,
            "decision": decision,
            "resource_id": citation["resource_id"],
            "specific": citation["school"] == school,
        }

    def current_publication(self, book_id, school, at=None):
        at = at or self.clock()
        with self.db.write() as conn:
            self._plan_book(conn, book_id, at)
            winner = self._current_use(conn, book_id, school, at)
            book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            return {
                "book": book_dict(book),
                "school": school,
                "available": winner is not None,
                "citation": winner["citation_id"] if winner else None,
                "resource": resource_dict(conn.execute(
                    "SELECT * FROM resources WHERE id = ?",
                    (winner["resource_id"],)).fetchone()) if winner else None,
                "decision": winner["decision"].brief() if winner else None,
            }

    # ================================================================ 查询

    def resolve_code(self, code, *, school=None, at=None):
        """按印刷码查：当前公开、审核与替代依据、各校点交付与撤回进展。"""
        now = at or self.clock()
        code = schema.require_text(code, "code", max_length=64)
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT * FROM books WHERE code = ? ORDER BY isbn, edition, run", (code,)
            ).fetchall()
            if not rows:
                raise ValidationError("未找到该印刷码", status=404, code="not_found")
            if school is not None:
                if conn.execute("SELECT 1 FROM schools WHERE id = ?", (school,)).fetchone() is None:
                    raise ValidationError("校点不存在", field="school", status=404, code="not_found")
            result = []
            for row in rows:
                self._plan_book(conn, row["id"], now)
                result.append(self._book_view(conn, row, now, school))
            return result

    def _book_view(self, conn, book_row, now, only_school=None):
        citations = conn.execute(
            "SELECT * FROM citations WHERE book_id = ? ORDER BY submitted_at, id",
            (book_row["id"],)).fetchall()
        citation_views = []
        for citation in citations:
            published, reason, decision, retirement = publication(conn, citation)
            decisions = conn.execute(
                "SELECT * FROM decisions WHERE citation_id = ? ORDER BY recorded_at, rowid",
                (citation["id"],)).fetchall()
            citation_views.append({
                "citation_id": citation["id"],
                "school_scope": citation["school"],
                "resource": resource_dict(conn.execute(
                    "SELECT * FROM resources WHERE id = ?", (citation["resource_id"],)).fetchone()),
                "evidence": loads(citation["evidence"]),
                "submitted_at": citation["submitted_at"],
                "published": published,
                "status": reason,
                "version_retirement": dict(retirement) if retirement is not None else None,
                "decisions": [{
                    "decision_id": row["id"],
                    "action": row["action"],
                    "scope": row["scope"],
                    "actor": row["actor"],
                    "recorded_at": row["recorded_at"],
                    "evidence": loads(row["evidence"]),
                    "note": row["note"],
                } for row in decisions],
            })
        schools = conn.execute("SELECT * FROM schools ORDER BY id").fetchall()
        if only_school is not None:
            schools = [row for row in schools if row["id"] == only_school]
        school_views = [self._school_book_view(conn, book_row, row, now) for row in schools]
        return {
            "book": book_dict(book_row),
            "citations": citation_views,
            "schools": school_views,
        }

    def _school_book_view(self, conn, book_row, school_row, now):
        school = school_dict(school_row)
        winner = self._current_use(conn, book_row["id"], school_row["id"], now)
        uses = all_citations_for_school(conn, book_row["id"], school_row["id"])
        stopped = []
        for citation in uses:
            published, reason, decision, retirement = publication(conn, citation)
            if not published and reason in ("use_retired", "resource_version_retired"):
                stopped.append({
                    "citation_id": citation["id"],
                    "resource": resource_dict(conn.execute(
                        "SELECT * FROM resources WHERE id = ?", (citation["resource_id"],)).fetchone()),
                    "reason": reason,
                    "decision": decision.brief() if decision else None,
                })
        deliveries = conn.execute(
            "SELECT * FROM deliveries WHERE school = ? AND book_id = ? ORDER BY created_at, id",
            (school_row["id"], book_row["id"])).fetchall()
        delivery_views = [self._delivery_view(conn, row, school, now) for row in deliveries]
        sweeps = conn.execute(
            "SELECT * FROM sweep_tasks WHERE school = ? AND book_id = ? AND resolved_at IS NULL",
            (school_row["id"], book_row["id"])).fetchall()
        has_any_lesson = conn.execute(
            "SELECT 1 FROM lessons WHERE school = ? AND book = ? LIMIT 1",
            (school_row["id"], book_row["id"])).fetchone() is not None
        has_upcoming_lesson = conn.execute(
            "SELECT 1 FROM lessons WHERE school = ? AND book = ? AND end_utc > ? LIMIT 1",
            (school_row["id"], book_row["id"], schema.format_instant(now))).fetchone() is not None
        state, reason, next_steps, confirm_by = self._teacher_state(
            school, winner, stopped, delivery_views, sweeps,
            has_any_lesson, has_upcoming_lesson, now)
        return {
            "school": school,
            "state": state,
            "reason": reason,
            "next_steps": next_steps,
            "confirm_by": confirm_by,
            "current": None if winner is None else {
                "citation": winner["citation_id"],
                "resource": resource_dict(conn.execute(
                    "SELECT * FROM resources WHERE id = ?", (winner["resource_id"],)).fetchone()),
                "decision": winner["decision"].brief(),
                "scope": winner["citation"]["school"],
                # 当前公开的内容取代了已被停用的用途时，标记为替代结果；
                # 依据即本字段引用的那条发布决定。
                "replaces_stopped": bool(stopped)
                and winner["resource_id"] not in {item["resource"]["id"] for item in stopped},
            },
            "stopped": stopped,
            "deliveries": delivery_views,
            "open_sweeps": [{
                "id": row["id"], "cause": row["cause"], "detail": loads(row["detail"]),
                "created_at": row["created_at"],
            } for row in sweeps],
        }

    def _teacher_state(self, school, winner, stopped, deliveries, sweeps,
                       has_any_lesson, has_upcoming_lesson, now):
        """老师要的结论：已切替代 / 仍可能用旧包 / 最迟何时可确认停止 / 不可用原因。"""
        stopped_resources = {item["resource"]["id"] for item in stopped}
        switched = (winner is not None and stopped
                    and winner["resource_id"] not in stopped_resources)
        if school["mode"] == ONLINE:
            if winner is not None:
                return ("switched" if switched else "available"), \
                    ("replacement_published" if switched else "published"), [], None
            reason = "stopped_no_replacement" if stopped else "not_reviewed"
            return "blocked", reason, [
                "在线入口自停用受理起已停止公开旧内容",
                "请编辑针对本印刷码与页内用途送审替代资源，审核发布后即可访问",
            ], None
        # 网关
        live = [item for item in deliveries
                if item["availability"] in ("usable_now", "usable_later")]
        retiring = [item for item in deliveries if item["availability"] == "retiring"]
        unknowns = [item for item in sweeps if item["cause"] == "unknown_delivery"]
        winner_id = winner["citation_id"] if winner is not None else None
        # 不属于当前用途的旧包：只要仍可能被教室使用，就必须报告“仍在切换”。
        old_in_use = [item for item in live + retiring
                      if item["citation"] != winner_id]
        if winner is not None:
            if old_in_use:
                deadlines = [item["usable_until"] for item in old_in_use
                             if item["usable_until"]]
                return "switching", "old_package_may_still_be_in_use", [
                    "替代内容已审核，但旧包在网关重新联网确认前仍可能被使用",
                    "网关重新联网后会收到替代包并停止旧包",
                ], max(deadlines) if deadlines else None
            if not has_upcoming_lesson:
                if has_any_lesson:
                    return "blocked", "lesson_window_passed", [
                        "本校点该印刷码的课时已结束，网关不再保留可用离线窗口",
                        "如需继续使用请登记新课时",
                    ], None
                return "blocked", "no_confirmed_lesson", [
                    "该校点还没有预先确认的离线课时，网关不会领取内容",
                    "请学校登记课时后再下发；在线入口不受影响",
                ], None
            if switched:
                return "switched", "replacement_published", [], None
            if live:
                return "available", "published", [], None
            return "available", "published_gateway_pending", [
                "内容已审核；网关将在联网时领取已下发的包",
            ], None
        if retiring or unknowns or stopped:
            deadlines = [item["usable_until"] for item in retiring
                         if item["usable_until"]]
            steps = ["重新联网后确认旧包停止；离线最晚可用到各包 usable_until"]
            if unknowns:
                steps.append("部分校点尚未查清是否领过旧包，需在联网时核对")
            steps.append("替代内容需针对本印刷码与页内用途另行审核后才能下发")
            reason = "stop_recorded_package_may_be_in_use" if (retiring or unknowns) else "stopped_no_replacement"
            return "retiring" if (retiring or unknowns) else "blocked", reason, steps, \
                max(deadlines) if deadlines else None
        return "blocked", "not_reviewed", [
            "该印刷码在本校点还没有已发布的内容",
            "请编辑送审并由审核员发布",
        ], None

    def _delivery_view(self, conn, row, school, now):
        lesson_row = conn.execute("SELECT * FROM lessons WHERE id = ?", (row["lesson_id"],)).fetchone()
        lesson = lesson_dict(lesson_row) if lesson_row else None
        until = None
        if lesson is not None:
            until = lesson_cap(school, lesson, schema.parse_stored_instant(row["lease_until"]))
        confirmed_at = None
        if row["state"] == "retired":
            # 真正确认停止的时刻取最后一条 retire_confirmed 事件；没有则退到
            # 授权窗口结束的时刻（此时教室已不可能再用）。
            event = conn.execute(
                "SELECT recorded_at FROM handoff_events WHERE delivery_id = ? "
                "AND event = 'retire_confirmed' ORDER BY id DESC LIMIT 1", (row["id"],)
            ).fetchone()
            if event is not None:
                confirmed_at = schema.parse_stored_instant(event["recorded_at"])
            else:
                confirmed_at = until
        elif row["state"] == "expired":
            confirmed_at = until
        availability, reason = self._availability(conn, row, lesson, until, now)
        handoffs = conn.execute(
            "SELECT * FROM handoffs WHERE delivery_id = ? ORDER BY created_at, id",
            (row["id"],)).fetchall()
        events = conn.execute(
            "SELECT * FROM handoff_events WHERE delivery_id = ? ORDER BY id", (row["id"],)
        ).fetchall()
        return {
            "delivery_id": row["id"],
            "citation": row["citation_id"],
            "lesson": schema.lesson_brief(lesson) if lesson else None,
            "package": {"digest": row["package_digest"], "locator": row["package_locator"],
                        "kind": row["package_kind"]},
            "lease_until": row["lease_until"],
            "state": row["state"],
            "availability": availability,
            "reason": reason,
            "usable_until": schema.format_instant(until),
            "retired_at": row["retired_at"],
            "retired_reason": row["retired_reason"],
            "received_at": row["received_at"],
            "confirmed_stopped_at": schema.format_instant(confirmed_at),
            "handoffs": [{
                "operation_id": item["operation_id"],
                "action": item["action"],
                "state": item["state"],
                "partner_state": item["partner_state"],
                "receipt_id": item["receipt_id"],
                "last_error": item["last_error"],
                "attempts": item["attempts"],
                "updated_at": item["updated_at"],
            } for item in handoffs],
            "events": [{"event": item["event"], "detail": loads(item["detail"]),
                        "at": item["recorded_at"]} for item in events],
        }

    def _availability(self, conn, row, lesson, until, now):
        """网关包在现在这一刻是否仍可能被教室使用。"""
        if row["state"] in ("retired", "cancelled", "failed"):
            return "stopped", ("retired_confirmed" if row["state"] == "retired"
                               else "cancelled")
        if row["state"] == "expired":
            return "stopped", "offline_window_ended"
        if until is not None and until <= now:
            if row["retired_at"] is not None:
                return "stopped", "offline_window_ended_after_stop"
            return "expired", "offline_window_ended"
        if row["retired_at"] is not None:
            # 停用已记录但网关尚未确认：离线包仍可能被使用，不能宣称已收回。
            presence_row = conn.execute(
                "SELECT * FROM presence WHERE school = ?", (row["school"],)).fetchone()
            if (presence_row is not None and presence_row["online"]
                    and presence_row["updated_at"] >= row["retired_at"]):
                return "stopped", "retired_confirmed"
            return "retiring", "stop_recorded_gateway_not_reconnected"
        if row["state"] in ("pending", "staging"):
            return "not_delivered", "package_not_delivered"
        if lesson is not None and lesson["start"] <= now < lesson["end"]:
            return "usable_now", "within_confirmed_lesson"
        if lesson is not None and now < lesson["start"]:
            return "usable_later", "before_confirmed_lesson"
        return "not_delivered", "package_not_delivered"

    def school_state_view(self, school_id, book_id=None, at=None):
        now = at or self.clock()
        with self.db.write() as conn:
            school_row = conn.execute("SELECT * FROM schools WHERE id = ?",
                                      (school_id,)).fetchone()
            if school_row is None:
                raise ValidationError("校点不存在", field="school", status=404, code="not_found")
            if book_id is not None:
                book_rows = [conn.execute("SELECT * FROM books WHERE id = ?",
                                          (book_id,)).fetchone()]
                book_rows = [row for row in book_rows if row is not None]
            else:
                book_ids = [row[0] for row in conn.execute(
                    "SELECT DISTINCT book_id FROM citations "
                    "WHERE school = '*' OR school = ? ORDER BY book_id", (school_id,))]
                book_rows = [conn.execute("SELECT * FROM books WHERE id = ?", (bid,)).fetchone()
                             for bid in book_ids]
            for row in book_rows:
                self._plan_book(conn, row["id"], now)
            return {
                "school": school_dict(school_row),
                "presence": self._presence_view(conn, school_id),
                "books": [self._school_book_view(conn, row, school_row, now)
                          for row in book_rows],
            }

    def _presence_view(self, conn, school_id):
        row = conn.execute("SELECT * FROM presence WHERE school = ?", (school_id,)).fetchone()
        if row is None:
            return None
        return {"online": bool(row["online"]), "updated_at": row["updated_at"]}

    def operations(self, since=None):
        with self.db.write() as conn:
            handoffs = conn.execute(
                "SELECT * FROM handoffs ORDER BY created_at, id").fetchall()
            sweeps = conn.execute(
                "SELECT * FROM sweep_tasks WHERE resolved_at IS NULL ORDER BY created_at").fetchall()
            return {
                "handoffs": [{
                    "operation_id": row["operation_id"],
                    "delivery": row["delivery_id"],
                    "action": row["action"],
                    "state": row["state"],
                    "partner_state": row["partner_state"],
                    "receipt_id": row["receipt_id"],
                    "last_error": row["last_error"],
                    "attempts": row["attempts"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                } for row in handoffs],
                "open_sweeps": [{
                    "id": row["id"], "cause": row["cause"], "school": row["school"],
                    "book": row["book_id"], "resource": row["resource_id"],
                    "citation": row["citation_id"], "detail": loads(row["detail"]),
                    "created_at": row["created_at"],
                } for row in sweeps],
            }

    def list_schools(self):
        with self.db.write() as conn:
            return [school_dict(row) for row in conn.execute(
                "SELECT * FROM schools ORDER BY id").fetchall()]

    def list_lessons(self, school=None, book=None):
        with self.db.write() as conn:
            sql = "SELECT * FROM lessons"
            clauses, params = [], []
            if school is not None:
                clauses.append("school = ?")
                params.append(school)
            if book is not None:
                clauses.append("book = ?")
                params.append(book)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY start_utc, id"
            return [schema.lesson_brief(lesson_dict(row))
                    for row in conn.execute(sql, params).fetchall()]

    def list_books(self, code=None):
        with self.db.write() as conn:
            if code is not None:
                rows = conn.execute("SELECT * FROM books WHERE code = ?", (code,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM books ORDER BY isbn, edition, run, code").fetchall()
            return [book_dict(row) for row in rows]

    # ================================================================ 小工具

    def _handoff_counts(self, conn):
        rows = conn.execute(
            "SELECT action, state, COUNT(*) AS n FROM handoffs GROUP BY action, state").fetchall()
        return {f"{row['action']}.{row['state']}": row["n"] for row in rows}

    def _one(self, sql, params=()):
        with self.db.write() as conn:
            return conn.execute(sql, params).fetchone()

    def _fetch(self, sql, params=()):
        with self.db.write() as conn:
            return conn.execute(sql, params).fetchall()

    def _write(self, sql, params=()):
        with self.db.write() as conn:
            conn.execute(sql, params)

    def _event(self, conn, operation_id, delivery_id, event, detail, at):
        conn.execute(
            "INSERT INTO handoff_events (operation_id, delivery_id, event, detail, recorded_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (operation_id, delivery_id, event, dumps(detail or {}), at),
        )

    def _event_external(self, operation_id, delivery_id, event, detail, at):
        with self.db.write() as conn:
            self._event(conn, operation_id, delivery_id, event, detail, at)

    def _resolve_sweeps(self, school, citation_id, at, delivery_id=None):
        with self.db.write() as conn:
            conn.execute(
                "UPDATE sweep_tasks SET resolved_at = ? WHERE resolved_at IS NULL "
                "AND school = ? AND (citation_id IS NULL OR citation_id = ?)",
                (at, school, citation_id))


def build_service(db_path=None, partner_url=None, clock=None):
    """给脚本与 HTTP 服务使用的构造器。"""
    from .store import open_database
    partner = PartnerClient(partner_url) if partner_url else None
    return Service(open_database(db_path), partner=partner, clock=clock)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="推进合作方交接对账")
    parser.add_argument("--db", default=None)
    parser.add_argument("--partner", default=None)
    args = parser.parse_args(argv)
    service = build_service(args.db, args.partner)
    service.sync_once()
    report = service.operations()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
