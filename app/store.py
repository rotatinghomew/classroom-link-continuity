"""SQLite 状态库。

所有对外可见结论都从库里现算；内存只保存单次请求的中间结果。
每个线程自建连接，写操作经进程内锁串行化为 `BEGIN IMMEDIATE`，
保证“审核决定 → 交付/撤回任务 → 处置项”在同一提交里落地。
服务重启后，未完成的交接仍留在 handoffs / deliveries 里，可继续对账。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 印刷码：ISBN + 版次 + 印次 + 页内码。四者共同确定一张已经印出去的码。
-- page / purpose 是这张码在书页上的用途，登记后不可改。
CREATE TABLE IF NOT EXISTS books (
    id TEXT PRIMARY KEY,
    isbn TEXT NOT NULL,
    edition TEXT NOT NULL,
    run TEXT NOT NULL,
    code TEXT NOT NULL,
    page TEXT NOT NULL,
    purpose TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT,
    evidence TEXT NOT NULL DEFAULT '[]',
    UNIQUE (isbn, edition, run, code)
);

-- 资源版本：同一 locator 可以有多个 digest，每个 (locator, digest) 是不可变版本。
-- 资源升级 = 登记新版本 + 另行送审，不改写旧版本、不改写已印码。
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    locator TEXT NOT NULL,
    digest TEXT NOT NULL,
    kind TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    created_by TEXT,
    evidence TEXT NOT NULL DEFAULT '[]',
    UNIQUE (locator, digest)
);

CREATE TABLE IF NOT EXISTS schools (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('online', 'gateway')),
    tz TEXT NOT NULL,
    max_minutes INTEGER NOT NULL CHECK (max_minutes >= 0),
    name TEXT,
    lan_gateway TEXT,
    created_at TEXT NOT NULL,
    created_by TEXT,
    evidence TEXT NOT NULL DEFAULT '[]',
    CHECK ((mode = 'online' AND max_minutes = 0) OR (mode = 'gateway' AND max_minutes > 0))
);

-- 预先确认的课时。网关只在课时内使用已下发包，授权截止不会超过课时结束。
CREATE TABLE IF NOT EXISTS lessons (
    id TEXT PRIMARY KEY,
    school TEXT NOT NULL REFERENCES schools(id),
    book TEXT NOT NULL REFERENCES books(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT,
    evidence TEXT NOT NULL DEFAULT '[]',
    CHECK (end_utc > start_utc)
);
CREATE INDEX IF NOT EXISTS lessons_school_book ON lessons (school, book, start_utc);

-- 送审用途：某张印刷码在某学校范围使用某个资源版本的申请，附依据材料。
CREATE TABLE IF NOT EXISTS citations (
    id TEXT PRIMARY KEY,
    book_id TEXT NOT NULL REFERENCES books(id),
    school TEXT NOT NULL,
    resource_id TEXT NOT NULL REFERENCES resources(id),
    evidence TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    submitted_by TEXT,
    UNIQUE (book_id, school, resource_id)
);
CREATE INDEX IF NOT EXISTS citations_book ON citations (book_id, school);
CREATE INDEX IF NOT EXISTS citations_resource ON citations (resource_id);

-- 审核决定。同一引用的最新决定约束其当前公开状态。
-- scope = resource_version 的停用写入 version_retirements，压过单条发布决定。
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    citation_id TEXT NOT NULL REFERENCES citations(id),
    action TEXT NOT NULL CHECK (action IN ('publish', 'retire')),
    scope TEXT NOT NULL CHECK (scope IN ('use', 'resource_version')),
    target_resource_id TEXT REFERENCES resources(id),
    evidence TEXT NOT NULL,
    note TEXT,
    actor TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    idempotency_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS decisions_citation ON decisions (citation_id, recorded_at);

-- 资源版本整体停用：压过所有引用该版本的发布决定，且不可撤销。
CREATE TABLE IF NOT EXISTS version_retirements (
    id TEXT PRIMARY KEY,
    resource_id TEXT NOT NULL REFERENCES resources(id),
    decision_id TEXT NOT NULL REFERENCES decisions(id),
    evidence TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (resource_id)
);

-- 交付：每个 (校点, 引用, 资源版本, 课时) 一条。回执迟到时保留“曾领过哪一包”，
-- 但 state 不会因迟到回执回到当前可用。
CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY,
    school TEXT NOT NULL REFERENCES schools(id),
    citation_id TEXT NOT NULL REFERENCES citations(id),
    book_id TEXT NOT NULL REFERENCES books(id),
    resource_id TEXT NOT NULL REFERENCES resources(id),
    lesson_id TEXT NOT NULL REFERENCES lessons(id),
    package_digest TEXT NOT NULL,
    package_locator TEXT NOT NULL,
    package_kind TEXT,
    lease_until TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'pending', 'staging', 'delivered', 'stale', 'retiring',
        'retired', 'expired', 'failed', 'cancelled'
    )),
    reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    received_at TEXT,
    retired_at TEXT,
    retired_reason TEXT,
    UNIQUE (school, citation_id, resource_id, lesson_id)
);
CREATE INDEX IF NOT EXISTS deliveries_school ON deliveries (school, state);
CREATE INDEX IF NOT EXISTS deliveries_book ON deliveries (book_id, state);
CREATE INDEX IF NOT EXISTS deliveries_citation ON deliveries (citation_id, state);

-- 与合作方的交接。operation_id 由 (交付, 动作) 确定，重试沿用同一号。
-- 首次 POST 可能在对方受理之后断线：本地保持 pending，查询后继续推进。
CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL UNIQUE,
    delivery_id TEXT NOT NULL REFERENCES deliveries(id),
    action TEXT NOT NULL CHECK (action IN ('stage', 'retire')),
    request TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN (
        'pending', 'accepted', 'unknown', 'completed', 'failed', 'cancelled'
    )),
    receipt_id TEXT,
    partner_state TEXT,
    last_error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE (delivery_id, action)
);
CREATE INDEX IF NOT EXISTS handoffs_state ON handoffs (state, updated_at);
CREATE INDEX IF NOT EXISTS handoffs_delivery ON handoffs (delivery_id, action);

-- 回执事件流：包括后到的旧回执。只解释“曾经领过哪一包”，不恢复可用性。
CREATE TABLE IF NOT EXISTS handoff_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    event TEXT NOT NULL,
    detail TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS handoff_events_delivery ON handoff_events (delivery_id, id);

-- 停用已记录、但某校点某张包是否交付尚未查清时的处置项。
CREATE TABLE IF NOT EXISTS sweep_tasks (
    id TEXT PRIMARY KEY,
    cause TEXT NOT NULL,
    school TEXT,
    book_id TEXT,
    resource_id TEXT,
    citation_id TEXT,
    delivery_id TEXT,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS sweep_tasks_open ON sweep_tasks (resolved_at, created_at);

-- 校点在线状态。网关离线时旧包可能仍在教室使用，不能当作已收回。
CREATE TABLE IF NOT EXISTS presence (
    school TEXT PRIMARY KEY REFERENCES schools(id),
    online INTEGER NOT NULL CHECK (online IN (0, 1)),
    updated_at TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path):
        self.path = str(path)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # :memory: 每个连接各有一个独立库；共享同一连接，才能被多线程服务访问。
        self._shared = self._connect(shared=True) if self.path == ":memory:" else None
        self._initialize()

    # -- 事务深度：嵌套调用复用外层事务，避免 BEGIN 嵌套。
    @property
    def _depth(self):
        return getattr(self._local, "depth", 0)

    @_depth.setter
    def _depth(self, value):
        self._local.depth = value

    def _connect(self, shared=False):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                               check_same_thread=not shared)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def connection(self):
        if self._shared is not None:
            return self._shared
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def _initialize(self):
        # executescript 会自行提交；不能在 BEGIN IMMEDIATE 里调用。
        with self._write_lock:
            self.connection().executescript(SCHEMA_SQL)

    @contextmanager
    def write(self):
        with self._write_lock:
            conn = self.connection()
            if self._depth > 0:
                # 已在事务内：复用外层事务，异常交给最外层回滚。
                self._depth += 1
                try:
                    yield conn
                finally:
                    self._depth -= 1
                return
            conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield conn
            except BaseException:
                self._depth = 0
                conn.execute("ROLLBACK")
                raise
            else:
                self._depth = 0
                conn.execute("COMMIT")

    def close(self):
        if self._shared is not None:
            self._shared.close()
            self._shared = None
            return
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def loads(value):
    return json.loads(value) if value else None


def open_database(path=None):
    if path is None:
        path = os.environ.get("RESOURCE_DB", "var/resources.sqlite3")
    return Database(path)
