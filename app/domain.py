"""领域规则：当前公开、停用范围、替代与离线可用性。

这一层只读库、不写库，被 HTTP 服务与测试共同调用。
判定只有一个来源，避免查询结果与交付流程各算一套。

核心不变式
==========
1. 印刷码身份 = (isbn, edition, run, code)。资源升级或重新送审都不换码，
   也不会让一张码指向别册的内容。
2. 一条用途（citation）= 某印刷码 + 某学校范围 + 某资源版本。
   它只有在最新审核决定为发布、且该资源版本未被整体停用时才公开。
3. 停用只作用于范围内：按用途停用只影响该条引用；按资源版本停用影响所有引用
   该版本的用途。两者都不会改写历史记录与依据。
4. 替代 = 针对同一印刷码（同一版次/页码/页内用途）与覆盖该学校的另一条用途，
   必须有自己的发布决定。别处已获准的资源版本不能自动顶替。
5. 网关包在预先确认的课时内可用；可用截止取课时结束、授权截止、学校最长离线
   许可三者最早者。重新联网确认后或收到停用后立即失效。
   “已离网”不等于“已收回”。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from . import schema
from .store import loads

ONLINE = "online"
GATEWAY = "gateway"


@dataclass(frozen=True)
class Decision:
    id: str
    citation_id: str
    action: str
    scope: str
    target_resource_id: str | None
    evidence: list
    note: str | None
    actor: str
    recorded_at: object
    effective_at: object
    sequence: int = 0

    def brief(self):
        return {
            "decision_id": self.id,
            "citation": self.citation_id,
            "action": self.action,
            "scope": self.scope,
            "target_resource": self.target_resource_id,
            "actor": self.actor,
            "recorded_at": schema.format_instant(self.recorded_at),
            "effective_at": schema.format_instant(self.effective_at),
            "evidence": self.evidence,
            "note": self.note,
        }


def decision_from_row(row):
    return Decision(
        id=row["id"],
        citation_id=row["citation_id"],
        action=row["action"],
        scope=row["scope"],
        target_resource_id=row["target_resource_id"],
        evidence=loads(row["evidence"]) or [],
        note=row["note"],
        actor=row["actor"],
        recorded_at=schema.parse_stored_instant(row["recorded_at"]),
        effective_at=schema.parse_stored_instant(row["effective_at"]),
        sequence=row["seq"],
    )


def book_dict(row):
    return {
        "id": row["id"],
        "isbn": row["isbn"],
        "edition": row["edition"],
        "run": row["run"],
        "code": row["code"],
        "page": row["page"],
        "purpose": row["purpose"],
        "created_at": row["created_at"],
    }


def resource_dict(row):
    if row is None:
        return None
    return {
        "id": row["id"],
        "locator": row["locator"],
        "digest": row["digest"],
        "kind": row["kind"],
        "notes": row["notes"],
        "created_at": row["created_at"],
    }


def school_dict(row):
    return {
        "id": row["id"],
        "mode": row["mode"],
        "tz": row["tz"],
        "max_minutes": row["max_minutes"],
        "name": row["name"],
        "lan_gateway": row["lan_gateway"],
    }


def lesson_dict(row):
    return {
        "id": row["id"],
        "school": row["school"],
        "book": row["book"],
        "start": schema.parse_stored_instant(row["start_utc"]),
        "end": schema.parse_stored_instant(row["end_utc"]),
    }


# ---------------------------------------------------------------- 发布状态

def latest_decision(conn, citation_id):
    row = conn.execute(
        "SELECT rowid AS seq, * FROM decisions WHERE citation_id = ? "
        "ORDER BY recorded_at DESC, rowid DESC LIMIT 1",
        (citation_id,),
    ).fetchone()
    return decision_from_row(row) if row else None


def version_retirement(conn, resource_id):
    return conn.execute(
        "SELECT * FROM version_retirements WHERE resource_id = ?", (resource_id,)
    ).fetchone()


def publication(conn, citation):
    """一条用途的当前公开状态。

    优先级：无决定 → 有决定但非发布 → 资源版本整体停用。
    返回 (published, reason, decision, retirement)。
    """
    decision = latest_decision(conn, citation["id"])
    retirement = version_retirement(conn, citation["resource_id"])
    if retirement is not None:
        return False, "resource_version_retired", decision, retirement
    if decision is None:
        return False, "not_reviewed", None, None
    if decision.action != "publish":
        return False, "use_retired", decision, None
    return True, "published", decision, None


def all_citations_for_school(conn, book_id, school):
    """覆盖某学校的全部用途（含 '*' 全校点）。"""
    return conn.execute(
        """
        SELECT c.*, r.locator AS resource_locator, r.digest AS resource_digest,
               r.kind AS resource_kind
        FROM citations c
        JOIN resources r ON r.id = c.resource_id
        WHERE c.book_id = ? AND (c.school = '*' OR c.school = ?)
        ORDER BY c.submitted_at, c.id
        """,
        (book_id, school),
    ).fetchall()


# ---------------------------------------------------------------- 离线可用性

def lesson_cap(school, lesson, lease_until):
    """可用截止：课时结束、授权截止、课时起点 + 学校最长离线许可的最小值。"""
    candidates = [lesson["end"], lease_until]
    if school["max_minutes"] > 0:
        candidates.append(lesson["start"] + timedelta(minutes=school["max_minutes"]))
    return min(candidates)
