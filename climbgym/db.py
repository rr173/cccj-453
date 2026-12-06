"""SQLite schema, connection handling and tiny helpers.

Concurrency model
----------------
* Every HTTP request gets its own sqlite3 connection (WAL mode).
* All read-check-write business operations run inside one
  ``BEGIN IMMEDIATE`` transaction, so the check and the commit are atomic
  against other requests.  SQLite serialises the write transactions; the
  ``op_log.seq`` assigned in the same transaction is the committed total
  order of state-changing operations.
* Read-only GETs run in autocommit and always see a committed snapshot.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
PRAGMA foreign_keys = ON;

-- 墙面
CREATE TABLE IF NOT EXISTS walls (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 落脚台（不依赖岩点，选手可以在台上等待）
CREATE TABLE IF NOT EXISTS platforms (
    id          INTEGER PRIMARY KEY,
    wall_id     INTEGER NOT NULL REFERENCES walls(id),
    code        TEXT NOT NULL,
    name        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (wall_id, code)
);

-- 岩点孔位（墙上的固定位置）
CREATE TABLE IF NOT EXISTS holes (
    id          INTEGER PRIMARY KEY,
    wall_id     INTEGER NOT NULL REFERENCES walls(id),
    code        TEXT NOT NULL,
    name        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (wall_id, code)
);

-- 岩点安装记录。同一件岩点拆下再装 = 新的一行（新安装）。
-- removed_at IS NULL 表示当前安装；部分唯一索引保证每个孔位至多一件当前岩点。
CREATE TABLE IF NOT EXISTS installations (
    id              INTEGER PRIMARY KEY,
    wall_id         INTEGER NOT NULL REFERENCES walls(id),
    hole_id         INTEGER NOT NULL REFERENCES holes(id),
    hold_code       TEXT NOT NULL,              -- 岩点实物编号
    installed_at    TEXT NOT NULL DEFAULT (datetime('now')),
    removed_at      TEXT,
    install_batch_id INTEGER REFERENCES modifications(id)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_install_hole_current
    ON installations(hole_id) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_install_hole ON installations(hole_id);

-- 检验记录：每次检验针对一条具体安装（安装编号）。
CREATE TABLE IF NOT EXISTS inspections (
    id              INTEGER PRIMARY KEY,
    installation_id INTEGER NOT NULL REFERENCES installations(id),
    result          TEXT NOT NULL CHECK (result IN ('pass', 'fail')),
    inspector       TEXT,
    note            TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_inspection_install ON inspections(installation_id);

-- 现场缺陷上报（与计划拆装是不同的操作）。resolved_at 非空 = 修理完成登记。
CREATE TABLE IF NOT EXISTS faults (
    id              INTEGER PRIMARY KEY,
    installation_id INTEGER NOT NULL REFERENCES installations(id),
    reporter        TEXT,
    note            TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    resolved_at     TEXT,
    resolver        TEXT,
    resolve_note    TEXT
);
CREATE INDEX IF NOT EXISTS ix_fault_active
    ON faults(installation_id) WHERE resolved_at IS NULL;

-- 线路（一条线路可有多个不可变版本；训练单固定开单时的版本）
CREATE TABLE IF NOT EXISTS routes (
    id          INTEGER PRIMARY KEY,
    wall_id     INTEGER NOT NULL REFERENCES walls(id),
    code        TEXT UNIQUE,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS route_versions (
    id          INTEGER PRIMARY KEY,
    route_id    INTEGER NOT NULL REFERENCES routes(id),
    version_no  INTEGER NOT NULL,
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (route_id, version_no)
);

-- 线路版本的出口落脚台（入口在 routes? 不，入口属于版本，见下）
CREATE TABLE IF NOT EXISTS route_version_entries (
    version_id   INTEGER PRIMARY KEY REFERENCES route_versions(id),
    platform_id  INTEGER NOT NULL REFERENCES platforms(id)
);

CREATE TABLE IF NOT EXISTS route_version_exits (
    version_id   INTEGER NOT NULL REFERENCES route_versions(id),
    platform_id  INTEGER NOT NULL REFERENCES platforms(id),
    PRIMARY KEY (version_id, platform_id)
);

-- 允许的单向过渡
CREATE TABLE IF NOT EXISTS transitions (
    id                INTEGER PRIMARY KEY,
    version_id        INTEGER NOT NULL REFERENCES route_versions(id),
    code              TEXT,
    from_platform_id  INTEGER NOT NULL REFERENCES platforms(id),
    to_platform_id    INTEGER NOT NULL REFERENCES platforms(id),
    ord               INTEGER NOT NULL DEFAULT 0,
    UNIQUE (version_id, code)
);
CREATE INDEX IF NOT EXISTS ix_transition_version ON transitions(version_id);

-- 每条过渡列出必须可用的岩点孔位（有序）
CREATE TABLE IF NOT EXISTS transition_holes (
    transition_id INTEGER NOT NULL REFERENCES transitions(id),
    hole_id       INTEGER NOT NULL REFERENCES holes(id),
    ord           INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (transition_id, hole_id)
);
CREATE INDEX IF NOT EXISTS ix_th_hole ON transition_holes(hole_id);

-- 训练单
CREATE TABLE IF NOT EXISTS orders (
    id                    INTEGER PRIMARY KEY,
    order_no              TEXT NOT NULL UNIQUE,
    route_version_id      INTEGER NOT NULL REFERENCES route_versions(id),
    climber_code          TEXT NOT NULL,
    trainer               TEXT,
    status                TEXT NOT NULL DEFAULT 'active'
                              CHECK (status IN ('active', 'completed', 'cancelled')),
    position_id           INTEGER NOT NULL REFERENCES platforms(id), -- 最后确认位置
    pending_instruction_id INTEGER REFERENCES instructions(id),
    created_at            TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at          TEXT,
    cancel_reason         TEXT
);
CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(status);

-- 一张单上走成“没走成”的过渡：该选手在这张单上不能再尝试这条过渡
CREATE TABLE IF NOT EXISTS order_failed_transitions (
    order_id      INTEGER NOT NULL REFERENCES orders(id),
    transition_id INTEGER NOT NULL REFERENCES transitions(id),
    instruction_id INTEGER REFERENCES instructions(id),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (order_id, transition_id)
);

-- 发给现场的稳定指令（请领一步产生）
CREATE TABLE IF NOT EXISTS instructions (
    id                INTEGER PRIMARY KEY,
    instr_no          TEXT NOT NULL UNIQUE,
    order_id          INTEGER NOT NULL REFERENCES orders(id),
    transition_id     INTEGER NOT NULL REFERENCES transitions(id),
    from_platform_id  INTEGER NOT NULL REFERENCES platforms(id),
    to_platform_id     INTEGER NOT NULL REFERENCES platforms(id),
    status            TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'reported')),
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    reported_at       TEXT,
    report_result     TEXT CHECK (report_result IN ('arrived', 'stayed'))
);
CREATE INDEX IF NOT EXISTS ix_instr_order ON instructions(order_id);
CREATE INDEX IF NOT EXISTS ix_instr_pending ON instructions(status) WHERE status = 'pending';

-- 指令列出的实际要用的岩点安装编号（请领时快照）
CREATE TABLE IF NOT EXISTS instruction_holds (
    instruction_id  INTEGER NOT NULL REFERENCES instructions(id),
    installation_id INTEGER NOT NULL REFERENCES installations(id),
    hole_id         INTEGER NOT NULL REFERENCES holes(id),
    ord             INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (instruction_id, ord)
);

-- 现场回报（一条指令至多一条已受理结果；幂等键支持重送）
CREATE TABLE IF NOT EXISTS reports (
    id                INTEGER PRIMARY KEY,
    instruction_id    INTEGER NOT NULL UNIQUE REFERENCES instructions(id),
    result            TEXT NOT NULL CHECK (result IN ('arrived', 'stayed')),
    reporter          TEXT,
    note              TEXT,
    idempotency_key   TEXT UNIQUE,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 计划改装批次（一次可涉及多个孔位；整批成功或整批拒绝，现场状态不变）
CREATE TABLE IF NOT EXISTS modifications (
    id          INTEGER PRIMARY KEY,
    mod_no      TEXT NOT NULL UNIQUE,
    requester   TEXT,
    note        TEXT,
    status      TEXT NOT NULL CHECK (status IN ('applied', 'rejected')),
    plan_json   TEXT NOT NULL,           -- 提交的拆装项
    report_json TEXT,                    -- 评估/影响分析（拒绝时为完整原因）
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    applied_at  TEXT
);

CREATE TABLE IF NOT EXISTS modification_items (
    id              INTEGER PRIMARY KEY,
    modification_id INTEGER NOT NULL REFERENCES modifications(id),
    seq             INTEGER NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('remove', 'install')),
    hole_id         INTEGER NOT NULL REFERENCES holes(id),
    installation_id INTEGER REFERENCES installations(id), -- 拆除目标 / 新产生的安装
    hold_code       TEXT
);

-- 全局操作顺序日志：seq 即提交后的完整先后顺序（线性化点）
CREATE TABLE IF NOT EXISTS op_log (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    op          TEXT NOT NULL,
    ref_type    TEXT,
    ref_id      INTEGER,
    detail      TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection with sane concurrency defaults (autocommit mode)."""
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(db_path: str | Path) -> sqlite3.Connection:
    conn = connect(db_path)
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialize read-check-write blocks with BEGIN IMMEDIATE."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def log_op(conn: sqlite3.Connection, op: str, ref_type: str | None = None,
           ref_id: int | None = None, detail: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO op_log (op, ref_type, ref_id, detail) VALUES (?,?,?,?)",
        (op, ref_type, ref_id, detail),
    )
    return int(cur.lastrowid)
