"""SQLite 存储：工单、段排列、纱筒、续绕单版本、步骤、实绕记录与事件。

所有进度与实绕记录只追加、不物理删除；重报通过 reports 上的
(order_id, rev, seq_in_rev) 唯一约束保证只记一笔。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = os.environ.get("WEAVING_DB", str(PROJECT_ROOT / "data" / "weaving.db"))

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS orders (
    id               TEXT PRIMARY KEY,
    title            TEXT,
    status           TEXT NOT NULL,             -- planned? 使用 in_progress|break_open|awaiting_decision|completed|no_solution
    required_blocks  INTEGER NOT NULL,
    total_cm         INTEGER NOT NULL,
    cursor_cm        INTEGER NOT NULL DEFAULT 0,
    plan_rev         INTEGER NOT NULL DEFAULT 0,
    gap_json         TEXT,
    decision_json    TEXT,
    config_json      TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    uid          TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    ord          INTEGER NOT NULL,
    client_id    TEXT,
    kind         TEXT NOT NULL CHECK (kind IN ('waste','sample')),
    name         TEXT,
    length_cm    INTEGER NOT NULL CHECK (length_cm > 0),
    start_cm     INTEGER NOT NULL,
    end_cm       INTEGER NOT NULL,
    scrapped     INTEGER NOT NULL DEFAULT 0,
    scrap_reason TEXT,
    scraped_at   TEXT,
    UNIQUE(order_id, ord)
);

CREATE TABLE IF NOT EXISTS cones (
    uid           TEXT PRIMARY KEY,
    order_id      TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    ord           INTEGER NOT NULL,              -- 给定筒序（0 起）
    client_id     TEXT,
    label         TEXT,
    declared_cm   INTEGER NOT NULL CHECK (declared_cm > 0),
    consumed_cm   INTEGER NOT NULL DEFAULT 0,    -- 已从该筒拉出的毛长度（含拆下不回用部分）
    exhausted     INTEGER NOT NULL DEFAULT 0,
    exhausted_at  TEXT,
    UNIQUE(order_id, ord)
);

CREATE TABLE IF NOT EXISTS plan_revisions (
    order_id              TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    rev                   INTEGER NOT NULL,
    reason                TEXT NOT NULL,       -- initial|report_exhausted|rewind|scrap
    origin_cm             INTEGER NOT NULL,
    origin_seam_required INTEGER NOT NULL DEFAULT 0,
    created_at            TEXT NOT NULL,
    PRIMARY KEY (order_id, rev)
);

CREATE TABLE IF NOT EXISTS steps (
    order_id          TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    global_step_no    INTEGER NOT NULL,         -- 工单内全局单调步骤号
    rev               INTEGER NOT NULL,
    seq_in_rev        INTEGER NOT NULL,         -- 当前续绕单上的步骤号（绕工凭此报数）
    cone_uid          TEXT NOT NULL REFERENCES cones(uid),
    cone_ord          INTEGER NOT NULL,
    start_cm          INTEGER NOT NULL,
    end_cm            INTEGER NOT NULL,
    planned_cm        INTEGER NOT NULL CHECK (planned_cm > 0),
    joint_position_cm INTEGER,                  -- 行末接头；最后一步为 NULL
    joint_segment_uid TEXT,
    status            TEXT NOT NULL,            -- pending|active|done|broken|disabled
    created_at        TEXT NOT NULL,
    PRIMARY KEY (order_id, global_step_no),
    UNIQUE(order_id, rev, seq_in_rev)
);

CREATE TABLE IF NOT EXISTS reports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    rev              INTEGER NOT NULL,
    seq_in_rev       INTEGER NOT NULL,
    global_step_no   INTEGER NOT NULL,
    actual_cm        INTEGER NOT NULL CHECK (actual_cm >= 0),
    created_at       TEXT NOT NULL,
    UNIQUE(order_id, rev, seq_in_rev),       -- 同一版续绕单同一步骤重报只记一笔
    UNIQUE(order_id, global_step_no)         -- 全局步骤号同样只允许一笔实绕
);

CREATE TABLE IF NOT EXISTS windings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    global_step_no INTEGER NOT NULL,
    cone_uid       TEXT NOT NULL,
    from_cm        INTEGER NOT NULL,
    to_cm          INTEGER NOT NULL,
    length_cm      INTEGER NOT NULL CHECK (length_cm >= 0),
    kind           TEXT NOT NULL,                -- report|break
    ref_kind       TEXT,                        -- report|incident
    ref_id         TEXT,
    removed        INTEGER NOT NULL DEFAULT 0,-- 回拆时该段纱是否已拆下报废（不回用）
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incidents (
    id            TEXT PRIMARY KEY,             -- brk_...
    order_id      TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    rev           INTEGER NOT NULL,
    seq_in_rev    INTEGER NOT NULL,
    global_step_no INTEGER NOT NULL,
    cone_uid      TEXT NOT NULL,
    wound_cm      INTEGER NOT NULL,
    at_cm         INTEGER NOT NULL,
    segment_uid   TEXT NOT NULL,
    status        TEXT NOT NULL,                -- open|resolved_rewind|resolved_scrap
    created_at    TEXT NOT NULL,
    resolved_at   TEXT,
    resolution_json TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    type         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE(order_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_segments_order ON segments(order_id, ord);
CREATE INDEX IF NOT EXISTS idx_cones_order ON cones(order_id, ord);
CREATE INDEX IF NOT EXISTS idx_steps_order_rev ON steps(order_id, rev, seq_in_rev);
CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id, seq);
CREATE INDEX IF NOT EXISTS idx_windings_order ON windings(order_id);

-- ---------------------------------------------------------------------------
-- 试洗对比轮次：每轮登记原洗法 + 两种新洗法，从一张【完工工单】领三块未报废试布
-- （每种洗法一块），凭领样号开洗、报洗前/洗后毫米长度，支持报损补样与整轮换单。
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS wash_rounds (
    id               TEXT PRIMARY KEY,             -- wr_...
    round_no         INTEGER NOT NULL UNIQUE,     -- 展示用轮次序号（库内单调）
    title            TEXT,
    order_id         TEXT NOT NULL REFERENCES orders(id),  -- 当前来源完工工单（整轮换单后更新）
    original_method  TEXT NOT NULL,               -- 原洗法名称
    new_method_1     TEXT NOT NULL,               -- 新洗法一名称
    new_method_2     TEXT NOT NULL,               -- 新洗法二名称
    status           TEXT NOT NULL,               -- active|completed（三种有效实测齐全且同单后 completed）
    result_json      TEXT,                        -- 缩水率差（百分点）对比结果快照
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    completed_at     TEXT
);

CREATE TABLE IF NOT EXISTS wash_claims (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_no           TEXT NOT NULL UNIQUE,      -- 领样号 WL-000001（凭此号开洗/报测/报损）
    round_id           TEXT NOT NULL REFERENCES wash_rounds(id) ON DELETE CASCADE,
    role               TEXT NOT NULL CHECK (role IN ('original','new1','new2')),
    method_name        TEXT NOT NULL,             -- 领样时该角色洗法名快照
    order_id           TEXT NOT NULL REFERENCES orders(id),  -- 领样时所在工单（换单后旧号仍指向旧单）
    segment_uid        TEXT NOT NULL,             -- 领用的试布段（segments.uid）
    segment_client_id  TEXT,                      -- 试布段业务 id 快照
    segment_name       TEXT,
    segment_length_cm INTEGER,                   -- 试布标称段长（厘米）快照
    line_no            INTEGER NOT NULL DEFAULT 1,-- 领取批次：首领=1；同单补样沿用；整轮换单递增
    replaces_claim_id  INTEGER REFERENCES wash_claims(id),  -- 同单补样时指向被报损的旧领样
    is_current         INTEGER NOT NULL DEFAULT 1,-- 是否为本角色当前有效领样（补样/换单后旧号置 0）
    status             TEXT NOT NULL,
                          -- held=已领样待开洗；washing=已登记开洗；measured=已报长度（每号一份）；
                          -- damaged=报损即停用；disabled=整轮换单后旧领样号停用
    wash_started_at    TEXT,                      -- 登记开洗时间（非空表示布已下水，换单后也不可再领）
    damage_reason      TEXT,
    damaged_at         TEXT,
    disabled_reason    TEXT,                      -- switched_order|...
    disabled_at        TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wash_measurements (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id          INTEGER NOT NULL UNIQUE REFERENCES wash_claims(id) ON DELETE CASCADE,  -- 每号只记一份
    length_before_mm  INTEGER NOT NULL CHECK (length_before_mm > 0),  -- 洗前长度（正整数毫米）
    length_after_mm   INTEGER NOT NULL CHECK (length_after_mm > 0),   -- 洗后长度（正整数毫米）
    shrinkage_pct     REAL NOT NULL,              -- (before-after)/before*100 快照
    note              TEXT,
    operator          TEXT,
    reported_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wash_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id     TEXT NOT NULL REFERENCES wash_rounds(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    type         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE(round_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_wash_claims_round ON wash_claims(round_id, role);
CREATE INDEX IF NOT EXISTS idx_wash_claims_segment ON wash_claims(segment_uid);
CREATE INDEX IF NOT EXISTS idx_wash_rounds_order ON wash_rounds(order_id);
CREATE INDEX IF NOT EXISTS idx_wash_events_round ON wash_events(round_id, seq);

-- 硬约束：同一块试布至多被一个“仍占用或已消耗/报损”的领样持有。
-- 换单停用且从未开洗（wash_started_at IS NULL）的旧样释放，可被新轮次再领；
-- 已开洗/已实测/已报损的领样持续占位，保证“已开洗或报损的试布不能再领”。
CREATE UNIQUE INDEX IF NOT EXISTS ux_wash_claim_segment_live
    ON wash_claims(segment_uid)
    WHERE status IN ('held','washing','measured','damaged')
       OR (status = 'disabled' AND wash_started_at IS NOT NULL);

-- 每个轮次、每个洗法角色至多有一个当前有效领样（补样/换单后旧号 is_current=0）。
CREATE UNIQUE INDEX IF NOT EXISTS ux_wash_round_role_current
    ON wash_claims(round_id, role) WHERE is_current = 1;
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个 SQLite 连接（Row 工厂、外键开启）。"""
    path = db_path or DB_PATH
    Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str | None = None) -> None:
    """建表（幂等）。"""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
