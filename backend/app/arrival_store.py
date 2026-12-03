"""到货补证上下文的持久化存储。

与 ``dispatch_feature.py`` 同样采用独立 sqlite 库（默认 ``runtime/arrival_proof.sqlite3``，
可用环境变量 ``ARRIVAL_DB`` 覆盖），保证仓库服务重启后受理号、货位占用、补证回执、
原签收编号与核账记录均可继续读取。所有写操作走 ``BEGIN IMMEDIATE`` 单事务，
货位唯一占用、纸单去重等不变量在库内 + 服务层双重保证。
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS clerks (
    clerk_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,                 -- 收货员 / 核验员 / 库管
    warehouse_code TEXT NOT NULL,
    warehouse_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_slips (
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,             -- 纸单编号，如 A19
    warehouse_name TEXT NOT NULL,
    waybill_ref TEXT,
    cargo_owner TEXT,                   -- 货主
    clerk_id TEXT,                      -- 登记纸单的当班收货员
    clerk_name TEXT,
    declared_qty INTEGER NOT NULL,      -- 纸单申报件数
    signed INTEGER NOT NULL DEFAULT 1,
    proof_kind TEXT NOT NULL DEFAULT '终点仓核实纸单',
    created_at TEXT NOT NULL,
    PRIMARY KEY (warehouse_code, paper_no)
);
CREATE TABLE IF NOT EXISTS acceptances (
    accept_no TEXT PRIMARY KEY,         -- 受理号，如 SL-A19-001（原受理号全程复用）
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,
    waybill_id INTEGER,                 -- 通用 waybill 模块中的运单 id
    clerk_id TEXT,
    clerk_name TEXT,
    submitted_qty INTEGER NOT NULL,     -- 收货员凭纸单提交的件数
    unloaded_qty INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,               -- 已受理/更正中/部分确认/已办结/待货位
    sign_no TEXT,                       -- 原签收编号 QS-A19，确认时生成并复用
    proof_receipt_no TEXT,              -- 到货补证回执编号
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    remark TEXT
);
CREATE TABLE IF NOT EXISTS pieces (
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,
    seq INTEGER NOT NULL,
    piece_code TEXT NOT NULL,            -- 展示件号，如 A19-P12
    accept_no TEXT,
    location_state TEXT NOT NULL DEFAULT '车上', -- 车上/待位/货台/仓内
    slot_no TEXT,                       -- 当前最终货台货位 CW-xx
    inner_location TEXT,                -- 移入仓内后的库内货位
    unloaded INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,
    proof_ok INTEGER NOT NULL DEFAULT 0,
    proof_source TEXT,
    proof_note TEXT,
    updated_at TEXT,
    PRIMARY KEY (warehouse_code, paper_no, seq)
);
CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    accept_no TEXT NOT NULL,
    verifier_id TEXT,
    verifier_name TEXT,
    actual_unloaded INTEGER NOT NULL,
    still_on_truck INTEGER NOT NULL,
    corrected_codes TEXT,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proof_receipts (
    receipt_no TEXT PRIMARY KEY,        -- 到货补证回执编号，如 BZ-A19-001
    accept_no TEXT NOT NULL UNIQUE,
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,
    reason TEXT NOT NULL,               -- 缺证原因（向仓库/货主说明）
    qualified_qty INTEGER NOT NULL,     -- 回执向仓库提供的可入库数量
    pending_qty INTEGER NOT NULL,       -- 待补证件数
    next_step TEXT NOT NULL,            -- 下一步：办确认 / 补证
    status TEXT NOT NULL,               -- 待补证/部分确认/已补证办结
    snapshot TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proof_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_no TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    accept_no TEXT,
    node TEXT NOT NULL,                 -- 中转站/终点/预约
    report_kind TEXT NOT NULL,         -- 中转站上报/终点上报/预约时间
    valid_final_proof INTEGER NOT NULL,
    driver TEXT,
    coordinate TEXT,
    reported_at TEXT,
    received_at TEXT NOT NULL,
    dedup_key TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS qualifications (
    qual_key TEXT PRIMARY KEY,          -- A19@WH-WH01：纸单维度唯一到货资格
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,
    accept_no TEXT,
    source TEXT NOT NULL,               -- 首次形成资格的有效凭证
    proof_kinds TEXT NOT NULL DEFAULT '',
    report_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slots (
    warehouse_code TEXT NOT NULL,
    slot_no TEXT NOT NULL,              -- CW-01..CW-12
    zone TEXT NOT NULL DEFAULT '最终货台',
    status TEXT NOT NULL DEFAULT '空闲', -- 空闲/预留/占用（预留与占用都是有效占用）
    accept_no TEXT,
    paper_no TEXT,
    piece_code TEXT,
    request_no TEXT,
    reserved_for_accept TEXT,
    reserved_piece TEXT,
    updated_at TEXT,
    PRIMARY KEY (warehouse_code, slot_no)
);
CREATE TABLE IF NOT EXISTS slot_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    warehouse_code TEXT NOT NULL,
    slot_no TEXT NOT NULL,
    action TEXT NOT NULL,
    accept_no TEXT,
    paper_no TEXT,
    piece_code TEXT,
    request_no TEXT,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS slot_requests (
    request_no TEXT PRIMARY KEY,        -- 货位申请号 SQ-B20-001（排队续办沿原申请）
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,
    accept_no TEXT,
    qty INTEGER NOT NULL DEFAULT 1,
    preferred_slot TEXT,
    proof_ready INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,               -- 排队中/已分配/已入库/已取消
    slot_no TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    allocated_at TEXT,
    completed_at TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS queue_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_no TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signoffs (
    sign_no TEXT PRIMARY KEY,           -- 原签收编号 QS-A19，多次补收始终复用
    accept_no TEXT NOT NULL UNIQUE,
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,
    waybill_id INTEGER,
    confirmed_qty INTEGER NOT NULL DEFAULT 0,
    total_qty INTEGER NOT NULL,
    status TEXT NOT NULL,               -- 部分签收/已签收
    confirmed_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    remark TEXT
);
CREATE TABLE IF NOT EXISTS reconciliation_items (
    recon_no TEXT PRIMARY KEY,          -- HZ-QS-A19-P12：按件核账记录
    sign_no TEXT NOT NULL,
    accept_no TEXT NOT NULL,
    warehouse_code TEXT NOT NULL,
    paper_no TEXT NOT NULL,
    seq INTEGER NOT NULL,
    piece_code TEXT NOT NULL,
    slot_no TEXT,
    inner_location TEXT,
    status TEXT NOT NULL,               -- 可核账/已核账
    verifiable INTEGER NOT NULL DEFAULT 1,
    basis TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (sign_no, piece_code)
);
"""

DEFAULT_CLERKS = [
    ("C-REC-LX", "林晓", "收货员", "WH-WH01", "武汉终点仓"),
    ("C-VERIFY-ZH", "郑核", "核验员", "WH-WH01", "武汉终点仓"),
    ("C-KEEPER-WK", "王库", "库管", "WH-WH01", "武汉终点仓"),
    ("C-REC-CF", "陈芳", "收货员", "WH-CD01", "成都终点仓"),
]

SLOT_COUNT = 12


class ArrivalStore:
    """每个操作打开短连接；路径可在测试中通过环境变量或直接改 ``path`` 重定向。"""

    def __init__(self):
        self.path = Path(os.environ.get("ARRIVAL_DB", "runtime/arrival_proof.sqlite3"))

    def resolve_path(self) -> Path:
        return Path(os.environ.get("ARRIVAL_DB", str(self.path)))

    @contextmanager
    def connect(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        path = self.resolve_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：交给我们显式 BEGIN/COMMIT，避免种子 INSERT 隐式开事务
        conn = sqlite3.connect(str(path), timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            conn.executescript(SCHEMA)
            for clerk in DEFAULT_CLERKS:
                conn.execute(
                    "INSERT OR IGNORE INTO clerks(clerk_id,name,role,warehouse_code,warehouse_name)"
                    " VALUES (?,?,?,?,?)",
                    clerk,
                )
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except Exception:
            if write:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def ensure_slots(self, conn: sqlite3.Connection, warehouse_code: str) -> None:
        for i in range(1, SLOT_COUNT + 1):
            conn.execute(
                "INSERT OR IGNORE INTO slots(warehouse_code,slot_no,zone,status,updated_at)"
                " VALUES (?,?, '最终货台','空闲', datetime('now','localtime'))",
                (warehouse_code, f"CW-{i:02d}"),
            )


arrival_store = ArrivalStore()
