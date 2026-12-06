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

-- ===========================================================================
-- 团体课：班次 / 团体预约 / 联组换班单 / 按名单签到
-- ===========================================================================

-- 班次：指定一条现有线路版本、教练、UTC 起止时刻与人数上限。
-- is_paid=1 为付费班：按名单签到成功即扣家庭课包一课时。
CREATE TABLE IF NOT EXISTS sessions (
    id               INTEGER PRIMARY KEY,
    session_no       TEXT NOT NULL UNIQUE,
    route_version_id INTEGER NOT NULL REFERENCES route_versions(id),
    trainer          TEXT NOT NULL,
    start_at         TEXT NOT NULL,   -- UTC 'YYYY-MM-DD HH:MM:SS'
    end_at           TEXT NOT NULL,
    capacity         INTEGER NOT NULL CHECK (capacity > 0),
    is_paid          INTEGER NOT NULL DEFAULT 0,
    note             TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_sessions_start ON sessions(start_at);

-- 团体预约（整组同进退；status: booked/cancelled/swapped 仅作审计，
-- 有效预约恒为 status='booked'，换班通过生成新安排承接）。
CREATE TABLE IF NOT EXISTS appointments (
    id            INTEGER PRIMARY KEY,
    appt_no       TEXT NOT NULL UNIQUE,
    leader_code   TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'booked'
                      CHECK (status IN ('booked', 'cancelled', 'swapped')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    cancelled_at  TEXT,
    cancel_reason TEXT,
    -- 该预约当前挂在哪张待确认换班单上（NULL = 无）；同一预约至多参加一张。
    pending_sheet_id INTEGER REFERENCES swap_sheets(id)
);
CREATE INDEX IF NOT EXISTS ix_appt_status ON appointments(status);

-- 预约名单：不同成员编号组成；一次预约整组共用名单。
CREATE TABLE IF NOT EXISTS appointment_members (
    id             INTEGER PRIMARY KEY,
    appointment_id INTEGER NOT NULL REFERENCES appointments(id),
    member_code    TEXT NOT NULL,
    ord            INTEGER NOT NULL DEFAULT 0,
    UNIQUE (appointment_id, member_code)
);
CREATE INDEX IF NOT EXISTS ix_am_member ON appointment_members(member_code);

-- 正式安排：一个有效预约在某场班次上的一组席位；换班生效即作废旧安排、
-- 另开新安排（新编号），旧编号永久作废。
CREATE TABLE IF NOT EXISTS arrangements (
    id             INTEGER PRIMARY KEY,
    arr_no         TEXT NOT NULL UNIQUE,
    appointment_id INTEGER NOT NULL REFERENCES appointments(id),
    session_id     INTEGER NOT NULL REFERENCES sessions(id),
    seat_count     INTEGER NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active'
                       CHECK (status IN ('active', 'void')),
    source         TEXT NOT NULL DEFAULT 'booking'
                       CHECK (source IN ('booking', 'swap')),
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    voided_at      TEXT,
    void_reason    TEXT,
    swap_sheet_id  INTEGER REFERENCES swap_sheets(id)
);
CREATE INDEX IF NOT EXISTS ix_arr_session ON arrangements(session_id);
CREATE INDEX IF NOT EXISTS ix_arr_appt ON arrangements(appointment_id);

-- 联组换班单（status: pending/effective/failed）。
CREATE TABLE IF NOT EXISTS swap_sheets (
    id                  INTEGER PRIMARY KEY,
    sheet_no            TEXT NOT NULL UNIQUE,
    status              TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'effective', 'failed')),
    requested_deadline  TEXT NOT NULL,   -- 馆方给出的截止时刻
    deadline_at         TEXT NOT NULL,   -- 实际截止（取请求值与所有原班/目标班开课最早者）
    preferences_json    TEXT NOT NULL,   -- 建单请求（各组偏好，留档）
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    resolved_at         TEXT,
    fail_reason         TEXT
);
CREATE INDEX IF NOT EXISTS ix_sheet_status ON swap_sheets(status);

-- 换班单条目：入选组一行；target_session_id NULL = 留在原班。
CREATE TABLE IF NOT EXISTS swap_entries (
    id                INTEGER PRIMARY KEY,
    sheet_id          INTEGER NOT NULL REFERENCES swap_sheets(id),
    appointment_id    INTEGER NOT NULL REFERENCES appointments(id),
    ord               INTEGER NOT NULL,          -- 登记顺序
    from_session_id   INTEGER NOT NULL REFERENCES sessions(id),
    target_session_id INTEGER REFERENCES sessions(id),
    preference_rank   INTEGER,                   -- 志愿序号（0 起）；留原为 NULL
    reply             TEXT CHECK (reply IN ('accepted', 'rejected')),
    replied_at        TEXT,
    responder         TEXT,
    reply_note        TEXT,
    UNIQUE (sheet_id, appointment_id)
);
CREATE INDEX IF NOT EXISTS ix_se_appt ON swap_entries(appointment_id);
CREATE INDEX IF NOT EXISTS ix_se_sheet ON swap_entries(sheet_id);

-- 签到：前台凭正式安排编号为名单中的一名成员开训练单；发出训练单才算成功。
CREATE TABLE IF NOT EXISTS checkins (
    id             INTEGER PRIMARY KEY,
    checkin_no     TEXT NOT NULL UNIQUE,
    arrangement_id INTEGER NOT NULL REFERENCES arrangements(id),
    session_id     INTEGER NOT NULL REFERENCES sessions(id),
    member_code    TEXT NOT NULL,
    order_id       INTEGER REFERENCES orders(id),  -- 成功时指向已发出的训练单
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (arrangement_id, member_code)
);
CREATE INDEX IF NOT EXISTS ix_checkin_session ON checkins(session_id);

-- ===========================================================================
-- 家庭课包：家庭账户 / 购买批次 / 扣课回执 / 退款申请
-- ===========================================================================

-- 家庭账户：一家人共用课时的户头。
CREATE TABLE IF NOT EXISTS family_accounts (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 课包购买批次：原付款编号全馆唯一（重送同内容取回原登记，冲突拒绝）。
-- created_at 即登记时刻；只有 created_at <= 扣课发生时刻的批次才可承担该扣课。
CREATE TABLE IF NOT EXISTS purchase_batches (
    id                  INTEGER PRIMARY KEY,
    batch_no            TEXT NOT NULL UNIQUE,
    family_id           INTEGER NOT NULL REFERENCES family_accounts(id),
    original_payment_no TEXT NOT NULL UNIQUE,
    session_count       INTEGER NOT NULL CHECK (session_count > 0),
    unit_price_cents    INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    valid_from          TEXT NOT NULL,   -- UTC 可用时段起点（含）
    valid_to            TEXT NOT NULL,   -- UTC 可用时段终点（不含）
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_batch_family ON purchase_batches(family_id);

-- 批次适用成员（与预约名单同一套成员编号）
CREATE TABLE IF NOT EXISTS purchase_batch_members (
    batch_id    INTEGER NOT NULL REFERENCES purchase_batches(id),
    member_code TEXT NOT NULL,
    PRIMARY KEY (batch_id, member_code)
);

-- 批次适用线路
CREATE TABLE IF NOT EXISTS purchase_batch_routes (
    batch_id INTEGER NOT NULL REFERENCES purchase_batches(id),
    route_id INTEGER NOT NULL REFERENCES routes(id),
    PRIMARY KEY (batch_id, route_id)
);

-- 扣课回执：付费班每次成功签到产生一条（与签到同事务，签到重送不重复扣）。
-- occurred_at = 服务端首次办成该次签到的时刻，承担资格按它判定。
CREATE TABLE IF NOT EXISTS session_debits (
    id          INTEGER PRIMARY KEY,
    debit_no    TEXT NOT NULL UNIQUE,
    family_id   INTEGER NOT NULL REFERENCES family_accounts(id),
    checkin_id  INTEGER NOT NULL UNIQUE REFERENCES checkins(id),
    member_code TEXT NOT NULL,
    route_id    INTEGER NOT NULL REFERENCES routes(id),
    occurred_at TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_debit_family ON session_debits(family_id);

-- 退款申请：request_no 幂等（同号同内容取回原申请，冲突拒绝）。
-- status: pending（在途，课时被冻结）/ success（课时永久扣除）/ failed（课时释放）。
CREATE TABLE IF NOT EXISTS refunds (
    id                  INTEGER PRIMARY KEY,
    refund_no           TEXT NOT NULL UNIQUE,
    request_no          TEXT NOT NULL UNIQUE,
    family_id           INTEGER NOT NULL REFERENCES family_accounts(id),
    batch_id            INTEGER NOT NULL REFERENCES purchase_batches(id),
    original_payment_no TEXT NOT NULL,
    sessions            INTEGER NOT NULL CHECK (sessions > 0),
    amount_cents        INTEGER NOT NULL CHECK (amount_cents >= 0),
    status              TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'success', 'failed')),
    sync_count          INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT,
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    last_sync_at        TEXT,
    resolved_at         TEXT
);
CREATE INDEX IF NOT EXISTS ix_refund_batch ON refunds(batch_id);
CREATE INDEX IF NOT EXISTS ix_refund_family ON refunds(family_id);

-- ===========================================================================
-- 救援派工：救援队 / 按件编号便携装备 / 装备可覆盖的「落脚台→出口」组合 /
-- 派工单与逐台备选 / 四类动作的请求号幂等台账
-- 装备可用范围独立于普通线路过渡图（rescue_equipment_covers 直接引用落脚台）。
-- ===========================================================================

-- 馆方登记的救援队
CREATE TABLE IF NOT EXISTS rescue_teams (
    id          INTEGER PRIMARY KEY,
    team_no     TEXT NOT NULL UNIQUE,              -- 队号，如 RT-01
    name        TEXT NOT NULL,
    leader      TEXT,                              -- 队长
    members_json TEXT,                             -- 队员编号/姓名数组（JSON）
    contact     TEXT,
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 按件编号的便携装备（每件一行；占用关系由派工备选推导）
CREATE TABLE IF NOT EXISTS rescue_equipment (
    id          INTEGER PRIMARY KEY,
    equip_no    TEXT NOT NULL UNIQUE,              -- 单件编号，如 EQ-001
    name        TEXT NOT NULL,
    kind        TEXT,                              -- 类型：绳组/担架/急救包…
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 一件装备可用于若干「落脚台 platform -> 该单出口 exit」组合。
-- 这张表与 routes/transitions 完全独立：救援方案不经过普通攀岩过渡。
CREATE TABLE IF NOT EXISTS rescue_equipment_covers (
    id                INTEGER PRIMARY KEY,
    equipment_id      INTEGER NOT NULL REFERENCES rescue_equipment(id),
    platform_id       INTEGER NOT NULL REFERENCES platforms(id),
    exit_platform_id  INTEGER NOT NULL REFERENCES platforms(id),
    note              TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (equipment_id, platform_id, exit_platform_id),
    CHECK (platform_id <> exit_platform_id)
);
CREATE INDEX IF NOT EXISTS ix_rec_cover_eq ON rescue_equipment_covers(equipment_id);
CREATE INDEX IF NOT EXISTS ix_rec_cover_pair
    ON rescue_equipment_covers(platform_id, exit_platform_id);

-- 救援派工单。
-- status 生命周期：
--   dispatched 已派工、尚未接管（全部备选装备与队、单都占位）
--   active     救援队已接管（只保留选中备选的装备；其余备选装备即时释放）
--   withdrawn   接管前值班员撤回（终态，全部资源释放，训练单按原规则继续）
--   closed      现场交回完成（终态，剩余装备与队伍归还）
--   auto_closed 接管前原回报确认人已到出口，派工自动结束（终态，资源释放）
CREATE TABLE IF NOT EXISTS rescue_dispatches (
    id                          INTEGER PRIMARY KEY,
    dispatch_no                 TEXT NOT NULL UNIQUE,  -- DSP-0001
    request_no                  TEXT NOT NULL UNIQUE,  -- 建派工请求号
    order_id                    INTEGER NOT NULL REFERENCES orders(id),
    team_id                     INTEGER NOT NULL REFERENCES rescue_teams(id),
    status                      TEXT NOT NULL DEFAULT 'dispatched'
                                CHECK (status IN
                                    ('dispatched','active','withdrawn','closed','auto_closed')),
    source_instruction_id       INTEGER REFERENCES instructions(id), -- 派工时该单未决指令快照
    requested_by                TEXT,
    note                        TEXT,
    request_json                TEXT NOT NULL,         -- 建单原始请求（同号异参比对）
    chosen_option_id            INTEGER,                -- 接管时选中的备选（rescue_dispatch_options.id）
    created_at                  TEXT NOT NULL DEFAULT (datetime('now')),
    -- 接管
    taken_over_at               TEXT,
    takeover_request_no         TEXT,
    takeover_responder          TEXT,
    takeover_team_id            INTEGER REFERENCES rescue_teams(id),
    takeover_seen_platform_id   INTEGER REFERENCES platforms(id),  -- 接管时确认看到人的落脚台
    verified_result             TEXT CHECK (verified_result IN ('succeeded','failed')),
    verified_instruction_id     INTEGER REFERENCES instructions(id),
    -- 撤回（仅接管前）
    withdrawn_at                TEXT,
    withdraw_request_no         TEXT,
    withdrawn_by                TEXT,
    withdraw_reason             TEXT,
    -- 交回（接管后唯一终结方式）
    handover_at                 TEXT,
    handover_request_no         TEXT,
    handover_responder          TEXT,
    handover_outcome            TEXT CHECK (handover_outcome IN ('delivered','returned')),
    handover_platform_id        INTEGER REFERENCES platforms(id),
    handover_note               TEXT,
    -- 终态
    closed_at                   TEXT,
    end_reason                  TEXT
);
CREATE INDEX IF NOT EXISTS ix_rd_order ON rescue_dispatches(order_id);
CREATE INDEX IF NOT EXISTS ix_rd_team ON rescue_dispatches(team_id);
CREATE INDEX IF NOT EXISTS ix_rd_status ON rescue_dispatches(status);
CREATE INDEX IF NOT EXISTS ix_rd_source_instr ON rescue_dispatches(verified_instruction_id);

-- 派工备选：派工时该单每个可能落脚台一行（UNIQUE(dispatch,platform)）。
-- equipment_id 为 NULL 表示该候选台本身就是出口，安排原地确认、不用装备。
CREATE TABLE IF NOT EXISTS rescue_dispatch_options (
    id                INTEGER PRIMARY KEY,
    dispatch_id       INTEGER NOT NULL REFERENCES rescue_dispatches(id) ON DELETE CASCADE,
    ord               INTEGER NOT NULL DEFAULT 0,
    platform_id       INTEGER NOT NULL REFERENCES platforms(id),
    exit_platform_id  INTEGER NOT NULL REFERENCES platforms(id),
    equipment_id      INTEGER REFERENCES rescue_equipment(id),
    UNIQUE (dispatch_id, platform_id)
);
CREATE INDEX IF NOT EXISTS ix_rdo_dispatch ON rescue_dispatch_options(dispatch_id);
CREATE INDEX IF NOT EXISTS ix_rdo_equipment ON rescue_dispatch_options(equipment_id);

-- 派工/接管/撤回/交回请求号统一幂等台账：请求号全局唯一，
-- 同号同参原样重送取回原办理结果；同号异参 409 拒绝。
CREATE TABLE IF NOT EXISTS rescue_requests (
    request_no      TEXT PRIMARY KEY,
    action          TEXT NOT NULL CHECK (action IN
                        ('dispatch','takeover','withdraw','handover')),
    dispatch_id     INTEGER REFERENCES rescue_dispatches(id),
    canonical_json  TEXT NOT NULL,
    response_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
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
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Idempotent column additions for databases created by older versions."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    if cols and "is_paid" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN is_paid INTEGER NOT NULL DEFAULT 0")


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


@contextmanager
def read_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Consistent multi-statement read snapshot (WAL) for detail queries."""
    conn.execute("BEGIN")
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
