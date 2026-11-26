"""输入规范、标识与时间处理。

这里只回答“输入长什么样、如何规范化”，不实现审核、下发或撤回流程。
所有写入状态库的输入都必须先经过本模块，避免脏数据进入版本化记录。

术语
====
- 书版（book）：ISBN + 版次（edition）。
- 印刷批次（run）+ 页内码（code）：一张实际印在纸上的码。二者与书版共同确定
  一个 book 记录。
- 页内用途（page + purpose）：该码在书页上要提供的教学内容。
- 资源版本（resource）：由 locator + digest 区分。同一 locator 可以承载新版本，
  但每个 (locator, digest) 都是不可变记录；内容标识以 digest 为准。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DOCUMENTS = ("books", "resources", "citations", "schools", "lessons")

ALL_SCHOOLS = "*"
BOOK_IDENTITY_FIELDS = ("isbn", "edition", "run", "code")

SCHOOL_MODES = ("online", "gateway")

_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ValidationError(ValueError):
    """输入不满足契约；message 直接面向接入方。"""

    def __init__(self, message, *, field=None, status=400, code="invalid_input"):
        super().__init__(message)
        self.field = field
        self.status = status
        self.code = code

    def as_json(self):
        body = {"error": self.code, "message": str(self)}
        if self.field:
            body["field"] = self.field
        return body


# ---------------------------------------------------------------- 基础字段

def require_text(value, field, *, max_length=256):
    if not isinstance(value, str):
        raise ValidationError(f"{field} 必须是字符串", field=field)
    if not value:
        raise ValidationError(f"{field} 不能为空", field=field)
    if len(value) > max_length:
        raise ValidationError(f"{field} 超过 {max_length} 字符", field=field)
    if value != value.strip():
        # 前后空白通常来自复制粘贴；直接拒绝，避免同一码出现两个身份。
        raise ValidationError(f"{field} 不能带首尾空白", field=field)
    return value


def require_optional_text(value, field, *, max_length=256):
    if value is None:
        return None
    return require_text(value, field, max_length=max_length)


def require_choice(value, field, choices):
    text = require_text(value, field)
    if text not in choices:
        raise ValidationError(f"{field} 必须是 {', '.join(choices)} 之一", field=field)
    return text


def require_non_negative_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationError(f"{field} 必须是非负整数", field=field)
    return value


def require_id(value, field):
    if not isinstance(value, str) or not _ID.match(value):
        raise ValidationError(f"{field} 必须是 1-64 位字母、数字、下划线或连字符", field=field)
    return value


def require_object(value, field, fields, *, optional=()):
    if not isinstance(value, dict):
        raise ValidationError(f"{field} 必须是 JSON 对象", field=field)
    missing = [name for name in fields if name not in value and name not in optional]
    if missing:
        raise ValidationError(f"{field} 缺少字段: {', '.join(missing)}", field=missing[0])
    unknown = sorted(set(value) - set(fields) - set(optional))
    if unknown:
        raise ValidationError(f"{field} 含有未定义字段: {', '.join(unknown)}", field=unknown[0])
    return value


def require_evidence(value, field="evidence", *, required=True):
    """依据材料可以是一条字符串，或字符串/对象数组。

    null 表示材料未提供相应事实。送审与审核动作必须至少提供一项依据。
    """
    if value is None:
        if required:
            raise ValidationError(f"{field} 不能为空：送审和审核必须说明依据材料", field=field)
        return []
    items = value if isinstance(value, list) else [value]
    if required and not items:
        raise ValidationError(f"{field} 不能为空：送审和审核必须说明依据材料", field=field)
    if len(items) > 100:
        raise ValidationError(f"{field} 最多 100 项", field=field)
    result = []
    for item in items:
        if isinstance(item, str):
            result.append(require_text(item, field, max_length=1024))
        elif isinstance(item, dict):
            if not item:
                raise ValidationError(f"{field} 中的对象不能为空", field=field)
            text = json.dumps(item, ensure_ascii=False, sort_keys=True)
            if len(text) > 4096:
                raise ValidationError(f"{field} 中的对象过大", field=field)
            result.append(item)
        else:
            raise ValidationError(f"{field} 的每一项必须是字符串或对象", field=field)
    return result


# ---------------------------------------------------------------- 时间

def parse_instant(value, field):
    """解析带时区的 ISO-8601 时刻，归一为 UTC。"""
    if not isinstance(value, str) or "T" not in value:
        raise ValidationError(f"{field} 必须是带时区的 ISO-8601 时刻", field=field)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        result = datetime.fromisoformat(text)
    except ValueError:
        raise ValidationError(f"{field} 不是可解析的 ISO-8601 时刻", field=field) from None
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValidationError(f"{field} 必须带时区偏移", field=field)
    return result.astimezone(timezone.utc)


def require_instant(value, field):
    return parse_instant(value, field)


def format_instant(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = parse_instant(value, "timestamp")
    # 保留微秒：同一秒内到达的审核决定仍需有先后，供“最新决定”判定使用。
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_stored_instant(value):
    return parse_instant(value, "stored timestamp")


def now():
    return datetime.now(timezone.utc)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_of(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def deterministic_id(prefix, value):
    return prefix + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()[:28]


# ---------------------------------------------------------------- 资料记录

def normalise_book(raw):
    require_object(raw, "book", ("isbn", "edition", "run", "code", "page", "purpose"),
                   optional=("id",))
    page = raw["page"]
    if isinstance(page, int) and not isinstance(page, bool):
        page = str(page)
    book = {
        "isbn": require_text(raw["isbn"], "book.isbn", max_length=32),
        "edition": require_text(raw["edition"], "book.edition", max_length=64),
        "run": require_text(raw["run"], "book.run", max_length=64),
        "code": require_text(raw["code"], "book.code", max_length=64),
        "page": require_text(page, "book.page", max_length=32),
        "purpose": require_text(raw["purpose"], "book.purpose", max_length=128),
    }
    if raw.get("id") is not None:
        book["id"] = require_id(raw["id"], "book.id")
    return book


def book_key(book):
    return tuple(book[field] for field in BOOK_IDENTITY_FIELDS)


def normalise_resource(raw):
    require_object(raw, "resource", ("locator", "digest"),
                   optional=("id", "kind", "notes"))
    resource = {
        "locator": require_text(raw["locator"], "resource.locator", max_length=2048),
        "digest": require_text(raw["digest"], "resource.digest", max_length=512),
        "kind": require_optional_text(raw.get("kind"), "resource.kind", max_length=64),
        "notes": require_optional_text(raw.get("notes"), "resource.notes", max_length=2048),
    }
    if raw.get("id") is not None:
        resource["id"] = require_id(raw["id"], "resource.id")
    return resource


def normalise_school(raw):
    require_object(raw, "school", ("id", "mode", "tz", "max_minutes"),
                   optional=("name", "lan_gateway"))
    school = {
        "id": require_id(raw["id"], "school.id"),
        "mode": require_choice(raw["mode"], "school.mode", SCHOOL_MODES),
        "tz": require_text(raw["tz"], "school.tz", max_length=64),
        "max_minutes": require_non_negative_int(raw["max_minutes"], "school.max_minutes"),
        "name": require_optional_text(raw.get("name"), "school.name", max_length=128),
        "lan_gateway": require_optional_text(raw.get("lan_gateway"), "school.lan_gateway",
                                             max_length=2048),
    }
    try:
        ZoneInfo(school["tz"])
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError("school.tz 不是可识别的时区", field="tz") from None
    if school["mode"] == "online" and school["max_minutes"] != 0:
        raise ValidationError("在线入口学校的 max_minutes 必须为 0", field="max_minutes")
    if school["mode"] == "gateway" and school["max_minutes"] <= 0:
        raise ValidationError("网关学校必须有正的 max_minutes", field="max_minutes")
    if school["lan_gateway"] is None:
        school["lan_gateway"] = f"https://gateway.{school['id']}.invalid"
    return school


def normalise_lesson(raw, school_by_id, book_by_id):
    require_object(raw, "lesson", ("id", "school", "book", "start", "end"))
    school_id = require_id(raw["school"], "lesson.school")
    school = school_by_id.get(school_id)
    if school is None:
        raise ValidationError(f"lesson.school 引用了不存在的校点 {school_id}", field="school")
    book_id = require_id(raw["book"], "lesson.book")
    if book_id not in book_by_id:
        raise ValidationError(f"lesson.book 引用了不存在的书版 {book_id}", field="book")
    start = require_instant(raw["start"], "lesson.start")
    end = require_instant(raw["end"], "lesson.end")
    if end <= start:
        raise ValidationError("lesson.end 必须晚于 lesson.start", field="end")
    minutes = int((end - start).total_seconds() // 60)
    if school["mode"] == "gateway" and minutes > school["max_minutes"]:
        raise ValidationError(
            f"课时长 {minutes} 分钟超过该校点最长离线许可 {school['max_minutes']} 分钟",
            field="end",
        )
    return {
        "id": require_id(raw["id"], "lesson.id"),
        "school": school_id,
        "book": book_id,
        "start": start,
        "end": end,
    }


def lesson_brief(lesson):
    if isinstance(lesson, dict) and "start" in lesson and isinstance(lesson["start"], str):
        start = parse_stored_instant(lesson["start"])
        end = parse_stored_instant(lesson["end"])
    else:
        start = lesson["start"]
        end = lesson["end"]
    return {
        "id": lesson["id"],
        "school": lesson["school"],
        "book": lesson["book"],
        "start": format_instant(start),
        "end": format_instant(end),
        "minutes": int((end - start).total_seconds() // 60),
    }
