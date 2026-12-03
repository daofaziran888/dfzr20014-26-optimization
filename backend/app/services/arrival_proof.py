"""到货补证回执领域服务。

业务主线（A19 场景）：

1. 签字纸单 A19 归属武汉终点仓，当班收货员凭纸单按 12 件提交入库，取得原受理号；
2. 核验员更正第 12 件仍在车上、最终货台实际只卸 11 件，系统出具《到货补证回执》：
   说明缺证原因，向仓库给出可入库数量（11），并指明前 11 件「办确认」、第 12 件「补证」；
3. 12 个货位中 11 个被 A19 已卸件占用，最后一个货位按「为已受理且未核完货物保留」
   政策预留；凭证齐备的另一票 B20 申请最后货位时进入续办队列，不产生双重有效占用；
4. 用 A19 原受理号确认前 11 件，生成并复用原签收编号 QS-A19，财务只对 11 件
   已交货且可复核的件生成核账记录；
5. 服务重启后司机依次补报中转（无效终证）与终点（有效终证）；一件前 11 件移入仓内
   腾出貨台货位，第 12 件实际卸入，库管沿原受理补收重试，QS-A19 增至 12 件核账，
   预留释放，队列中的 B20 按原申请续办取得 CW-12 并完成入库。

不变量：
- 中转站上报、仅有预约时间不是最终到货凭证；终点上报、终点仓核实纸单才是；
- 纸单与司机多次补报只形成一次到货资格；
- 未实际交付的件不得计入可入库/核账；
- 只有归属最终仓的收货员能确认该笔交付，其他仓相同纸单编号无效；
- 每个货位同一时刻至多一个有效占用（空闲/预留/占用三态，预留与占用互斥）；
- 历史已签收运单仍可按原回执编号读取。
"""
from __future__ import annotations

from datetime import datetime
import json
import sqlite3
from typing import Any

from app.arrival_store import SLOT_COUNT, arrival_store
from app.services.base import BaseModuleService
from app.store import store


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        try:
            return int(float(str(value).strip()))
        except (ValueError, TypeError):
            return default


class ArrivalError(Exception):
    """业务规则拒绝；status 对应 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status


# 凭证效力分类
VALID_FINAL_PROOF_KINDS = {"终点上报", "终点仓核实纸单"}
INVALID_FINAL_PROOF_KINDS = {"中转站上报", "预约时间"}
REPORT_NODE_TO_KIND = {
    "终点": "终点上报",
    "中转站": "中转站上报",
    "中转": "中转站上报",
    "预约": "预约时间",
    "预约时间": "预约时间",
}

# 补证回执 / 签收 / 受理状态
RECEIPT_STATUSES = ["待补证", "部分确认", "已补证办结"]
SIGN_STATUSES = ["部分签收", "已签收"]
ACCEPT_STATUSES = ["已受理", "更正中", "部分确认", "已办结"]
QUEUE_STATUSES = ["排队中", "已分配", "已入库", "已取消"]


def _row(conn, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row else None


def _rows(conn, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


class ArrivalProofService(BaseModuleService):
    """到货补证回执 + 货位 + 原签收核账的领域服务（同时适配通用资源路由）。"""

    MODULE = "arrival_proof"
    ENTITY = "到货补证回执"
    LIST_FIELDS = [
        "回执编号", "受理号", "纸单编号", "终点仓", "缺证原因",
        "可入库数量", "待补数量", "下一步", "状态", "负责人", "备注说明",
    ]
    REQUIRED_FIELDS = ["纸单编号", "缺证原因"]
    STATUS_ORDER = RECEIPT_STATUSES
    ACTION_RULES = {"确认补证": "已补证办结", "更新回执": "待补证"}
    NEGATIVE_ACTIONS: list[str] = []

    # ─────────────────────────── 基础查询 ───────────────────────────

    def meta(self) -> dict[str, Any]:
        return {
            "feature": "到货补证回执",
            "slot_count": SLOT_COUNT,
            "valid_final_proof": sorted(VALID_FINAL_PROOF_KINDS),
            "invalid_final_proof": sorted(INVALID_FINAL_PROOF_KINDS),
            "rules": [
                "中转站上报、仅有预约时间不能作为最终到货凭证",
                "终点上报与终点仓核实的纸单均可作为最终到货凭证",
                "未实际交付的货件不计入可入库数量与核账",
                "仅归属最终仓的收货员可确认实际交付，其他仓相同纸单编号无效",
                "纸单与司机多次补报只形成一次到货资格",
                "每个货位同一时刻只能有一个有效占用，预留与占用互斥",
                "确认与补收始终复用原受理号、原签收编号",
            ],
        }

    def list_clerks(self) -> list[dict[str, Any]]:
        with arrival_store.connect() as conn:
            return _rows(conn, "SELECT * FROM clerks ORDER BY clerk_id")

    def _get_clerk(self, conn, clerk_id: str | None) -> dict[str, Any] | None:
        if not clerk_id:
            return None
        return _row(conn, "SELECT * FROM clerks WHERE clerk_id=?", (clerk_id,))

    def _require_clerk(self, conn, clerk_id: str | None, *, roles: set[str],
                       warehouse_code: str) -> dict[str, Any]:
        clerk = self._get_clerk(conn, clerk_id)
        if clerk is None:
            raise ArrivalError(f"收货员/操作人 {clerk_id} 未在仓库人员名册登记", 400)
        if clerk["role"] not in roles:
            raise ArrivalError(f"{clerk['name']} 的角色为{clerk['role']}，无权执行该操作（需要{'/'.join(sorted(roles))}）", 403)
        if clerk["warehouse_code"] != warehouse_code:
            raise ArrivalError(
                f"只有归属最终仓（{warehouse_code}）的收货员才能确认这笔实际交付；"
                f"{clerk['name']}归属{clerk['warehouse_name']}（{clerk['warehouse_code']}），"
                f"其他仓的相同纸单编号无效",
                403,
            )
        return clerk

    def list_papers(self, warehouse_code: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM paper_slips"
        args: tuple = ()
        if warehouse_code:
            sql += " WHERE warehouse_code=?"
            args = (warehouse_code,)
        sql += " ORDER BY created_at, paper_no"
        with arrival_store.connect() as conn:
            return _rows(conn, sql, args)

    def list_slots(self, warehouse_code: str = "WH-WH01") -> list[dict[str, Any]]:
        with arrival_store.connect() as conn:
            arrival_store.ensure_slots(conn, warehouse_code)
            return _rows(
                conn,
                "SELECT * FROM slots WHERE warehouse_code=? ORDER BY slot_no",
                (warehouse_code,),
            )

    def list_queue(self) -> list[dict[str, Any]]:
        with arrival_store.connect() as conn:
            return _rows(conn, "SELECT * FROM slot_requests ORDER BY rowid")

    def list_qualifications(self) -> list[dict[str, Any]]:
        with arrival_store.connect() as conn:
            return _rows(conn, "SELECT * FROM qualifications ORDER BY created_at, qual_key")

    def list_receipts(self) -> list[dict[str, Any]]:
        with arrival_store.connect() as conn:
            rows = _rows(conn, "SELECT * FROM proof_receipts ORDER BY created_at")
            for r in rows:
                r["snapshot"] = json.loads(r["snapshot"]) if r.get("snapshot") else None
            return rows

    def list_reconciliations(self, sign_no: str | None = None,
                             accept_no: str | None = None) -> dict[str, Any]:
        sql = "SELECT * FROM reconciliation_items WHERE 1=1"
        args: list[Any] = []
        if sign_no:
            sql += " AND sign_no=?"
            args.append(sign_no)
        if accept_no:
            sql += " AND accept_no=?"
            args.append(accept_no)
        sql += " ORDER BY seq"
        with arrival_store.connect() as conn:
            items = _rows(conn, sql, tuple(args))
        return {
            "items": items,
            "核账件数": len(items),
            "可复核已交货件数": sum(1 for i in items if i["verifiable"] == 1),
            "核账状态": "仅对能复核的已交货件继续核账",
        }

    def overview(self) -> dict[str, Any]:
        with arrival_store.connect() as conn:
            def count(table: str, where: str = "", args: tuple = ()) -> int:
                return conn.execute(f"SELECT COUNT(*) c FROM {table} {where}", args).fetchone()["c"]
            return {
                "纸单": count("paper_slips"),
                "受理": count("acceptances"),
                "补证回执": count("proof_receipts"),
                "到货资格": count("qualifications"),
                "货位总数": SLOT_COUNT,
                "货位空闲": count("slots", "WHERE status='空闲'"),
                "货位预留": count("slots", "WHERE status='预留'"),
                "货位占用": count("slots", "WHERE status='占用'"),
                "排队申请": count("slot_requests", "WHERE status='排队中'"),
                "签收编号": count("signoffs"),
                "核账记录": count("reconciliation_items"),
            }

    # ─────────────────────────── 纸单登记与到货资格 ───────────────────────────

    def register_paper(self, values: dict[str, Any]) -> dict[str, Any]:
        paper_no = str(values.get("纸单编号", "")).strip()
        warehouse_code = str(values.get("终点仓编号", "WH-WH01")).strip()
        if not paper_no:
            raise ArrivalError("纸单编号必填")
        warehouse_name = str(values.get("终点仓名称") or warehouse_code).strip()
        clerk_id = values.get("收货员编号")
        with arrival_store.connect(write=True) as conn:
            clerk = self._get_clerk(conn, clerk_id) if clerk_id else None
            clerk_name = values.get("收货员") or (clerk["name"] if clerk else "")
            declared = int(values.get("申报件数") or 0)
            if declared <= 0:
                raise ArrivalError("纸单申报件数必须大于 0")
            existing = _row(
                conn,
                "SELECT * FROM paper_slips WHERE warehouse_code=? AND paper_no=?",
                (warehouse_code, paper_no),
            )
            if existing:
                # 同仓同纸单重复登记：返回原纸单，不产生第二条到货资格
                return {"paper": existing, "created": False,
                        "qualification": self._qualification_for(conn, paper_no, warehouse_code)}

            ts = now_text()
            conn.execute(
                "INSERT INTO paper_slips(warehouse_code,paper_no,warehouse_name,waybill_ref,"
                "cargo_owner,clerk_id,clerk_name,declared_qty,signed,proof_kind,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (warehouse_code, paper_no, warehouse_name, values.get("关联运单"),
                 values.get("货主"), clerk_id, clerk_name, declared,
                 1 if values.get("签字", True) else 0,
                 str(values.get("凭证类型") or "终点仓核实纸单"), ts),
            )
            for seq in range(1, declared + 1):
                conn.execute(
                    "INSERT INTO pieces(warehouse_code,paper_no,seq,piece_code,location_state,"
                    "unloaded,confirmed,proof_ok,updated_at) VALUES (?,?,?,?, '车上',0,0,0,?)",
                    (warehouse_code, paper_no, seq, f"{paper_no}-P{seq:02d}", ts),
                )
            qual = self._upsert_qualification(
                conn, paper_no, warehouse_code, accept_no=None,
                source="终点仓核实纸单", proof_kind="终点仓核实纸单",
            )
            paper = _row(conn, "SELECT * FROM paper_slips WHERE warehouse_code=? AND paper_no=?",
                         (warehouse_code, paper_no))
            return {"paper": paper, "created": True, "qualification": qual}

    def _qualification_for(self, conn, paper_no: str, warehouse_code: str) -> dict[str, Any]:
        return _row(conn, "SELECT * FROM qualifications WHERE qual_key=?",
                    (f"{paper_no}@{warehouse_code}",))

    def _upsert_qualification(self, conn, paper_no: str, warehouse_code: str, *,
                              accept_no: str | None, source: str,
                              proof_kind: str | None) -> dict[str, Any]:
        key = f"{paper_no}@{warehouse_code}"
        ts = now_text()
        row = self._qualification_for(conn, paper_no, warehouse_code)
        if row is None:
            conn.execute(
                "INSERT INTO qualifications(qual_key,warehouse_code,paper_no,accept_no,source,"
                "proof_kinds,report_count,created_at,updated_at) VALUES (?,?,?,?,?,?,0,?,?)",
                (key, warehouse_code, paper_no, accept_no, source, proof_kind or source, ts, ts),
            )
        else:
            kinds = {k for k in (row["proof_kinds"] or "").split(",") if k}
            if proof_kind:
                kinds.add(proof_kind)
            conn.execute(
                "UPDATE qualifications SET accept_no=COALESCE(?,accept_no),"
                " proof_kinds=?, updated_at=? WHERE qual_key=?",
                (accept_no, ",".join(sorted(kinds)), ts, key),
            )
        return self._qualification_for(conn, paper_no, warehouse_code)

    # ─────────────────────────── 卸货登记与更正 ───────────────────────────

    def record_unloads(self, values: dict[str, Any]) -> dict[str, Any]:
        paper_no = str(values.get("纸单编号", "")).strip()
        warehouse_code = str(values.get("仓库编号", "WH-WH01")).strip()
        with arrival_store.connect(write=True) as conn:
            paper = _row(conn, "SELECT * FROM paper_slips WHERE warehouse_code=? AND paper_no=?",
                         (warehouse_code, paper_no))
            if paper is None:
                raise ArrivalError(f"纸单 {paper_no} 在 {warehouse_code} 未登记")
            codes = values.get("件号") or []
            if not codes:
                count = int(values.get("实际卸货件数") or 0)
                codes = [f"{paper_no}-P{i:02d}" for i in range(1, count + 1)]
            allocate = str(values.get("货位分配", "自动"))
            explicit_slot = values.get("货位编号")
            paper_proof_valid = paper["proof_kind"] in VALID_FINAL_PROOF_KINDS
            results = []
            for code in codes:
                piece = _row(
                    conn,
                    "SELECT * FROM pieces WHERE warehouse_code=? AND paper_no=? AND piece_code=?",
                    (warehouse_code, paper_no, code),
                )
                if piece is None:
                    raise ArrivalError(f"件号 {code} 不属于纸单 {paper_no}", 404)
                slot_no = None
                if explicit_slot:
                    slot_no = explicit_slot
                elif allocate == "自动":
                    arrival_store.ensure_slots(conn, warehouse_code)
                    free = _row(
                        conn,
                        "SELECT slot_no FROM slots WHERE warehouse_code=? AND status='空闲'"
                        " ORDER BY slot_no LIMIT 1",
                        (warehouse_code,),
                    )
                    if free is not None:
                        slot_no = free["slot_no"]
                if slot_no:
                    self._occupy_slot(conn, warehouse_code, slot_no, paper_no=paper_no,
                                      piece_code=code, accept_no=piece["accept_no"],
                                      request_no=None, action="卸货占位",
                                      detail=f"{code} 实际卸入 {slot_no}")
                    conn.execute(
                        "UPDATE pieces SET unloaded=1, location_state='货台', slot_no=?, updated_at=? "
                        "WHERE warehouse_code=? AND paper_no=? AND seq=?",
                        (slot_no, now_text(), warehouse_code, paper_no, piece["seq"]),
                    )
                    state = "货台"
                else:
                    # 没有指定/分配到货位：已卸但待位（例如 B 票申请货位前的状态）
                    conn.execute(
                        "UPDATE pieces SET unloaded=1, location_state='待位', updated_at=? "
                        "WHERE warehouse_code=? AND paper_no=? AND seq=?",
                        (now_text(), warehouse_code, paper_no, piece["seq"]),
                    )
                    state = "待位"
                # 终点仓核实纸单对新卸下的件构成有效凭证；但核验员已更正剔除的件
                # （带更正说明、凭证被清空）不得被原纸单自动恢复，须等终点补报/补证。
                if paper_proof_valid and not piece["proof_ok"] and not piece["proof_note"]:
                    conn.execute(
                        "UPDATE pieces SET proof_ok=1, proof_source=?, "
                        "proof_note='终点仓核实纸单 + 实际卸货', updated_at=? "
                        "WHERE warehouse_code=? AND paper_no=? AND seq=?",
                        (paper["proof_kind"], now_text(),
                         warehouse_code, paper_no, piece["seq"]),
                    )
                results.append({"件号": code, "货位": slot_no, "状态": state})
            return {"纸单编号": paper_no, "仓库编号": warehouse_code, "卸货明细": results,
                    "message": f"已登记 {len(results)} 件卸货情况"}

    @staticmethod
    def _piece_rowid(conn, warehouse_code, paper_no, code):
        row = conn.execute(
            "SELECT rowid rid FROM pieces WHERE warehouse_code=? AND paper_no=? AND piece_code=?",
            (warehouse_code, paper_no, code),
        ).fetchone()
        return row["rid"] if row else None

    def _occupy_slot(self, conn, warehouse_code: str, slot_no: str, *, paper_no: str,
                     piece_code: str, accept_no: str | None, request_no: str | None,
                     action: str, detail: str) -> dict[str, Any]:
        slot = _row(conn, "SELECT * FROM slots WHERE warehouse_code=? AND slot_no=?",
                    (warehouse_code, slot_no))
        if slot is None:
            raise ArrivalError(f"货位 {slot_no} 不存在", 404)
        if slot["status"] != "空闲":
            raise ArrivalError(
                f"货位 {slot_no} 当前为「{slot['status']}」（"
                f"关联 {slot.get('accept_no') or slot.get('request_no') or slot.get('paper_no')}），"
                f"每个货位同一时刻只能有一个有效占用", 409,
            )
        ts = now_text()
        conn.execute(
            "UPDATE slots SET status='占用', accept_no=?, paper_no=?, piece_code=?, request_no=?, "
            "reserved_for_accept=NULL, reserved_piece=NULL, updated_at=? "
            "WHERE warehouse_code=? AND slot_no=?",
            (accept_no, paper_no, piece_code, request_no, ts, warehouse_code, slot_no),
        )
        conn.execute(
            "INSERT INTO slot_events(warehouse_code,slot_no,action,accept_no,paper_no,piece_code,"
            "request_no,detail,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (warehouse_code, slot_no, action, accept_no, paper_no, piece_code, request_no, detail, ts),
        )
        return _row(conn, "SELECT * FROM slots WHERE warehouse_code=? AND slot_no=?",
                    (warehouse_code, slot_no))

    def _release_slot(self, conn, warehouse_code: str, slot_no: str, *, action: str,
                      detail: str) -> None:
        slot = _row(conn, "SELECT * FROM slots WHERE warehouse_code=? AND slot_no=?",
                    (warehouse_code, slot_no))
        if slot is None or slot["status"] == "空闲":
            return
        ts = now_text()
        conn.execute(
            "UPDATE slots SET status='空闲', accept_no=NULL, paper_no=NULL, piece_code=NULL, "
            "request_no=NULL, reserved_for_accept=NULL, reserved_piece=NULL, updated_at=? "
            "WHERE warehouse_code=? AND slot_no=?",
            (ts, warehouse_code, slot_no),
        )
        conn.execute(
            "INSERT INTO slot_events(warehouse_code,slot_no,action,accept_no,paper_no,piece_code,"
            "request_no,detail,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (warehouse_code, slot_no, action, slot["accept_no"], slot["paper_no"],
             slot["piece_code"], slot["request_no"], detail, ts),
        )

    # ─────────────────────────── 受理（原受理号） ───────────────────────────

    def create_acceptance(self, values: dict[str, Any]) -> dict[str, Any]:
        paper_no = str(values.get("纸单编号", "")).strip()
        warehouse_code = str(values.get("仓库编号", values.get("终点仓编号", "WH-WH01"))).strip()
        clerk_id = values.get("收货员编号", "C-REC-LX")
        with arrival_store.connect(write=True) as conn:
            clerk = self._require_clerk(
                conn, clerk_id, roles={"收货员"}, warehouse_code=warehouse_code)
            paper = _row(conn, "SELECT * FROM paper_slips WHERE warehouse_code=? AND paper_no=?",
                         (warehouse_code, paper_no))
            if paper is None:
                raise ArrivalError(f"纸单 {paper_no} 在 {warehouse_code} 未登记，不能受理")
            n = conn.execute(
                "SELECT COUNT(*) c FROM acceptances WHERE warehouse_code=? AND paper_no=?",
                (warehouse_code, paper_no),
            ).fetchone()["c"] + 1
            accept_no = f"SL-{paper_no}-{n:03d}"
            submitted = int(values.get("提交件数") or paper["declared_qty"])
            ts = now_text()
            unloaded = conn.execute(
                "SELECT COUNT(*) c FROM pieces WHERE warehouse_code=? AND paper_no=? AND unloaded=1",
                (warehouse_code, paper_no),
            ).fetchone()["c"]
            conn.execute(
                "INSERT INTO acceptances(accept_no,warehouse_code,paper_no,clerk_id,clerk_name,"
                "submitted_qty,unloaded_qty,status,created_at,updated_at,remark)"
                " VALUES (?,?,?,?,?,?,?, '已受理',?,?,?)",
                (accept_no, warehouse_code, paper_no, clerk["clerk_id"], clerk["name"],
                 submitted, unloaded, ts, ts, values.get("备注") or "当班收货员凭签字纸单提交入库"),
            )
            # 回填件与货位的受理号（卸货可能先于受理登记）
            conn.execute(
                "UPDATE pieces SET accept_no=? WHERE warehouse_code=? AND paper_no=?",
                (accept_no, warehouse_code, paper_no),
            )
            conn.execute(
                "UPDATE slots SET accept_no=? WHERE warehouse_code=? AND paper_no=? "
                "AND status='占用' AND accept_no IS NULL",
                (accept_no, warehouse_code, paper_no),
            )
            self._upsert_qualification(conn, paper_no, warehouse_code, accept_no=accept_no,
                                        source="终点仓核实纸单", proof_kind="终点仓核实纸单")
            self._project_waybill(conn, accept_no, paper, clerk)
            return self.get_acceptance(accept_no, conn=conn)

    def _project_waybill(self, conn, accept_no: str, paper: dict[str, Any],
                         clerk: dict[str, Any]) -> int | None:
        """在通用 waybill 模块中建立/关联电子运单（只建档案，不直接置已签收）。"""
        waybill_label = paper.get("waybill_ref") or f"WAYB-{paper['paper_no']}"
        with store.edit("waybill"):
            rows = store.rows("waybill")
            wb = next((r for r in rows if str(r.get("登记编号")) == waybill_label), None)
            if wb is None:
                wb_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
                wb = {
                    "id": wb_id,
                    "调度单号": f"DISP-{paper['paper_no']}",
                    "实际装车时间": now_text(),
                    "预计到达": now_text(),
                    "签收状态": "未签收",
                    "登记编号": waybill_label,
                    "负责人": clerk["name"],
                    "生效版本": "v1",
                    "备注说明": f"纸单{paper['paper_no']}（{paper['warehouse_name']}）到货补证流程关联运单",
                    "status": "已确认", "pending": False, "abnormal": False,
                    "纸单编号": paper["paper_no"],
                    "终点仓": paper["warehouse_name"],
                }
                rows.append(wb)
            else:
                wb_id = int(wb["id"])
        # acceptances 表在 arrival 库连接内，更新 waybill_id
        conn.execute("UPDATE acceptances SET waybill_id=? WHERE accept_no=?", (wb_id, accept_no))
        return wb_id

    def get_acceptance(self, accept_no: str, conn=None) -> dict[str, Any]:
        own = conn is None
        cm = arrival_store.connect() if own else _NullCM(conn)
        with cm as c:
            acc = _row(c, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            if acc is None:
                raise ArrivalError(f"受理号 {accept_no} 不存在", 404)
            acc["pieces"] = _rows(
                c, "SELECT * FROM pieces WHERE accept_no=? ORDER BY seq", (accept_no,))
            acc["corrections"] = _rows(
                c, "SELECT * FROM corrections WHERE accept_no=? ORDER BY id", (accept_no,))
            acc["receipt"] = _row(
                c, "SELECT * FROM proof_receipts WHERE accept_no=?", (accept_no,))
            if acc["receipt"] and acc["receipt"].get("snapshot"):
                acc["receipt"]["snapshot"] = json.loads(acc["receipt"]["snapshot"])
            acc["signoff"] = _row(c, "SELECT * FROM signoffs WHERE accept_no=?", (accept_no,))
            acc["slot_requests"] = _rows(
                c, "SELECT * FROM slot_requests WHERE accept_no=?", (accept_no,))
            acc["reports"] = _rows(
                c, "SELECT * FROM proof_reports WHERE accept_no=? OR paper_no=? "
                "ORDER BY id", (accept_no, acc["paper_no"]))
            acc["reconciliation"] = _rows(
                c, "SELECT * FROM reconciliation_items WHERE accept_no=? ORDER BY seq",
                (accept_no,))
            return acc

    def list_acceptances(self, paper_no: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM acceptances"
        args: tuple = ()
        if paper_no:
            sql += " WHERE paper_no=?"
            args = (paper_no,)
        sql += " ORDER BY created_at"
        with arrival_store.connect() as conn:
            return _rows(conn, sql, args)

    # ─────────────────────────── 卸货更正 → 到货补证回执 ───────────────────────────

    def correct_unloading(self, values: dict[str, Any]) -> dict[str, Any]:
        accept_no = str(values.get("受理号", "")).strip()
        verifier_id = values.get("核验员编号", "C-VERIFY-ZH")
        with arrival_store.connect(write=True) as conn:
            acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            if acc is None:
                raise ArrivalError(f"受理号 {accept_no} 不存在", 404)
            verifier = self._require_clerk(
                conn, verifier_id, roles={"核验员", "管理员"},
                warehouse_code=acc["warehouse_code"])
            corrected_codes = values.get("更正件号") or []
            actual = values.get("实际卸货件数")
            still = values.get("仍在车上件数")
            pieces = _rows(conn, "SELECT * FROM pieces WHERE accept_no=? ORDER BY seq", (accept_no,))
            if actual is None:
                actual = sum(1 for p in pieces if p["unloaded"] == 1 and p["piece_code"] not in corrected_codes)
            if still is None:
                still = len(pieces) - int(actual)
            reason = str(values.get("更正原因") or
                         "核验员现场更正：末件仍在车上，未在最终货台实际卸货")

            for code in corrected_codes:
                p = _row(conn, "SELECT * FROM pieces WHERE accept_no=? AND piece_code=?",
                         (accept_no, code))
                if p is None:
                    raise ArrivalError(f"更正件号 {code} 不属于受理 {accept_no}", 404)
                if p["slot_no"]:
                    self._release_slot(
                        conn, acc["warehouse_code"], p["slot_no"],
                        action="更正释放货位",
                        detail=f"核验更正 {code} 未实际卸货，释放其货位 {p['slot_no']}")
                conn.execute(
                    "UPDATE pieces SET unloaded=0, location_state='车上', slot_no=NULL, "
                    "proof_ok=0, proof_source=NULL, proof_note=?, updated_at=? WHERE rowid=?",
                    (f"更正：{reason}；原纸单申报数不能作为未交件的到站凭证", now_text(),
                     self._piece_rowid(conn, acc["warehouse_code"], acc["paper_no"], code)),
                )

            # 终点仓核实纸单 A19 对「已实际卸下」的件构成有效凭证；被更正掉的件除外
            for p in _rows(conn,
                           "SELECT * FROM pieces WHERE accept_no=? AND unloaded=1 AND proof_ok=0",
                           (accept_no,)):
                conn.execute(
                    "UPDATE pieces SET proof_ok=1, proof_source=?, proof_note=?, updated_at=? "
                    "WHERE rowid=?",
                    (f"终点仓核实纸单 {acc['paper_no']}",
                     "纸单经终点仓核实且货物已在最终货台实际卸下", now_text(),
                     self._piece_rowid(conn, acc["warehouse_code"], acc["paper_no"], p["piece_code"])),
                )

            unloaded_qty = conn.execute(
                "SELECT COUNT(*) c FROM pieces WHERE accept_no=? AND unloaded=1",
                (accept_no,)).fetchone()["c"]
            conn.execute(
                "INSERT INTO corrections(accept_no,verifier_id,verifier_name,actual_unloaded,"
                "still_on_truck,corrected_codes,reason,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (accept_no, verifier["clerk_id"], verifier["name"], int(actual), int(still),
                 json.dumps(corrected_codes, ensure_ascii=False), reason, now_text()),
            )
            conn.execute(
                "UPDATE acceptances SET unloaded_qty=?, status='更正中', updated_at=? WHERE accept_no=?",
                (unloaded_qty, now_text(), accept_no),
            )
            receipt = self._issue_receipt(conn, acc, reason)
            return {"correction": {"受理号": accept_no, "核验员": verifier["name"],
                                   "实际卸货件数": unloaded_qty, "仍在车上件数": int(still),
                                   "更正件号": corrected_codes, "原因": reason},
                    "receipt": receipt}

    def _issue_receipt(self, conn, acc: dict[str, Any], reason: str) -> dict[str, Any]:
        """根据件级卸货 + 凭证状态生成/更新《到货补证回执》。"""
        ts = now_text()
        pieces = _rows(conn, "SELECT * FROM pieces WHERE accept_no=? ORDER BY seq", (acc["accept_no"],))
        qualified = [p for p in pieces if p["unloaded"] == 1 and p["proof_ok"] == 1]
        pending = [p for p in pieces if not (p["unloaded"] == 1 and p["proof_ok"] == 1)]
        qualified_qty = len(qualified)
        pending_qty = len(pending)
        pending_codes = [p["piece_code"] for p in pending]
        receipt_no = f"BZ-{acc['paper_no']}-001"
        missing_reason = (
            f"{reason}。第 {('、'.join(pending_codes)) or '末件'} 尚未在最终货台实际交付，"
            f"司机离线且无有效终点凭证；中转站上报与仅有预约时间均不能作为最终到货凭证。"
            f"纸单 {acc['paper_no']} 经终点仓核实，仅对已实际卸下的 {qualified_qty} 件构成有效凭证。"
        )
        next_step = (
            f"下一步分流：前 {qualified_qty} 件（{('、'.join(p['piece_code'] for p in qualified))}）"
            f"凭证齐备且已卸货，走「办确认」——按原受理号 {acc['accept_no']} 确认签收，"
            f"仓库可入库 {qualified_qty} 件、财务可核账 {qualified_qty} 件；"
            f"待补 {pending_qty} 件（{('、'.join(pending_codes))}）走「补证」——"
            f"先取得终点上报或终点仓核实纸单（中转站上报、预约时间无效），实际卸货后沿原受理号 "
            f"{acc['accept_no']} 补收重试，不得新开受理号或签收编号。"
        )
        snapshot = {
            "受理号": acc["accept_no"], "纸单编号": acc["paper_no"],
            "终点仓": acc["warehouse_code"], "可入库数量": qualified_qty,
            "可核账数量": qualified_qty, "待补数量": pending_qty,
            "已具备凭证件号": [p["piece_code"] for p in qualified],
            "待补证件号": pending_codes, "下一步": next_step,
            "凭证规则": meta_rules(),
        }
        existing = _row(conn, "SELECT * FROM proof_receipts WHERE receipt_no=?", (receipt_no,))
        if existing is None:
            conn.execute(
                "INSERT INTO proof_receipts(receipt_no,accept_no,warehouse_code,paper_no,reason,"
                "qualified_qty,pending_qty,next_step,status,snapshot,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?, '待补证',?,?,?)",
                (receipt_no, acc["accept_no"], acc["warehouse_code"], acc["paper_no"],
                 missing_reason, qualified_qty, pending_qty, next_step,
                 json.dumps(snapshot, ensure_ascii=False), ts, ts),
            )
        else:
            status = existing["status"]
            if status == "已补证办结":
                status = "已补证办结"
            elif qualified_qty > 0 and acc.get("sign_no"):
                status = "部分确认"
            conn.execute(
                "UPDATE proof_receipts SET reason=?, qualified_qty=?, pending_qty=?, next_step=?, "
                "status=?, snapshot=?, updated_at=? WHERE receipt_no=?",
                (missing_reason, qualified_qty, pending_qty, next_step, status,
                 json.dumps(snapshot, ensure_ascii=False), ts, receipt_no),
            )
        conn.execute("UPDATE acceptances SET proof_receipt_no=?, updated_at=? WHERE accept_no=?",
                     (receipt_no, ts, acc["accept_no"]))
        return _row(conn, "SELECT * FROM proof_receipts WHERE receipt_no=?", (receipt_no,))

    # ─────────────────────────── 司机补报（中转/终点）与去重 ───────────────────────────

    def record_report(self, values: dict[str, Any]) -> dict[str, Any]:
        paper_no = str(values.get("纸单编号", "")).strip()
        warehouse_code = str(values.get("仓库编号", "WH-WH01")).strip()
        node = str(values.get("上报节点") or values.get("节点") or "").strip()
        kind = REPORT_NODE_TO_KIND.get(node, str(values.get("上报类型") or node))
        valid = kind in VALID_FINAL_PROOF_KINDS
        reported_at = values.get("上报时间") or now_text()
        dedup_key = str(values.get("去重键") or f"{paper_no}@{warehouse_code}:{kind}:{reported_at}:{values.get('坐标','')}")
        with arrival_store.connect(write=True) as conn:
            paper = _row(conn, "SELECT * FROM paper_slips WHERE warehouse_code=? AND paper_no=?",
                         (warehouse_code, paper_no))
            if paper is None:
                raise ArrivalError(f"纸单 {paper_no} 在 {warehouse_code} 未登记")
            acc = _row(conn,
                       "SELECT * FROM acceptances WHERE warehouse_code=? AND paper_no=? "
                       "ORDER BY created_at DESC LIMIT 1",
                       (warehouse_code, paper_no))
            ts = now_text()
            duplicate = _row(conn, "SELECT * FROM proof_reports WHERE dedup_key=?", (dedup_key,))
            created = False
            if duplicate is None:
                conn.execute(
                    "INSERT INTO proof_reports(paper_no,warehouse_code,accept_no,node,report_kind,"
                    "valid_final_proof,driver,coordinate,reported_at,received_at,dedup_key)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (paper_no, warehouse_code, acc["accept_no"] if acc else None, node, kind,
                     1 if valid else 0, values.get("司机"), values.get("坐标"), reported_at, ts,
                     dedup_key),
                )
                created = True
            # 资格始终只有一条；补报只丰富凭证来源与计数，不新增到货资格
            existing_qual = self._qualification_for(conn, paper_no, warehouse_code)
            qual = self._upsert_qualification(
                conn, paper_no, warehouse_code,
                accept_no=acc["accept_no"] if acc else None,
                source=existing_qual["source"] if existing_qual else
                ("终点上报" if valid else "终点仓核实纸单"),
                proof_kind=kind if valid else None,
            )
            report_count = conn.execute(
                "SELECT COUNT(*) c FROM proof_reports WHERE paper_no=? AND warehouse_code=?",
                (paper_no, warehouse_code)).fetchone()["c"]
            conn.execute("UPDATE qualifications SET report_count=?, updated_at=? WHERE qual_key=?",
                         (report_count, ts, qual["qual_key"]))
            # 有效终点凭证补齐待补件的件级凭证状态（仍需实际卸货+补收才入库）
            marked = []
            if valid and acc:
                for p in _rows(conn, "SELECT * FROM pieces WHERE accept_no=? AND proof_ok=0",
                               (acc["accept_no"],)):
                    conn.execute(
                        "UPDATE pieces SET proof_ok=1, proof_source=?, proof_note=?, updated_at=? "
                        "WHERE rowid=?",
                        (kind, f"司机补报{kind}（{reported_at}）补齐到站凭证；待实际卸货后补收",
                         ts, self._piece_rowid(conn, warehouse_code, paper_no, p["piece_code"])),
                    )
                    marked.append(p["piece_code"])
            qual_count = conn.execute(
                "SELECT COUNT(*) c FROM qualifications WHERE paper_no=? AND warehouse_code=?",
                (paper_no, warehouse_code)).fetchone()["c"]
            report = _row(conn, "SELECT * FROM proof_reports WHERE dedup_key=?", (dedup_key,))
            return {
                "report": report, "created": created, "valid_final_proof": valid,
                "qualification": qual, "到货资格数": qual_count,
                "补报次数": report_count, "补齐凭证件号": marked,
                "message": (
                    f"{kind}可作为最终到货凭证，已挂接到纸单 {paper_no} 的唯一到货资格"
                    if valid else
                    f"{kind}不能作为最终到货凭证（中转站上报/仅有预约时间均无效），"
                    f"仅记录补报；纸单 {paper_no} 仍只有一次到货资格"),
            }

    # ─────────────────────────── 货位预留 / 申请 / 排队续办 ───────────────────────────

    def reserve_slot(self, values: dict[str, Any]) -> dict[str, Any]:
        accept_no = str(values.get("受理号", "")).strip()
        slot_no = str(values.get("货位编号", "")).strip()
        with arrival_store.connect(write=True) as conn:
            acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            if acc is None:
                raise ArrivalError(f"受理号 {accept_no} 不存在", 404)
            arrival_store.ensure_slots(conn, acc["warehouse_code"])
            slot = _row(conn, "SELECT * FROM slots WHERE warehouse_code=? AND slot_no=?",
                        (acc["warehouse_code"], slot_no))
            if slot is None:
                raise ArrivalError(f"货位 {slot_no} 不存在", 404)
            if slot["status"] == "占用":
                raise ArrivalError(f"货位 {slot_no} 已被 {slot['piece_code']} 有效占用，不能预留", 409)
            if slot["status"] == "预留" and slot["reserved_for_accept"] != accept_no:
                raise ArrivalError(
                    f"货位 {slot_no} 已为受理 {slot['reserved_for_accept']} 保留，"
                    f"每个货位同一时刻只能有一个有效占用", 409)
            pending = _row(
                conn,
                "SELECT * FROM pieces WHERE accept_no=? AND unloaded=0 ORDER BY seq LIMIT 1",
                (accept_no,))
            reserved_piece = values.get("预留件号") or (pending["piece_code"] if pending else None)
            ts = now_text()
            conn.execute(
                "UPDATE slots SET status='预留', accept_no=?, paper_no=?, reserved_for_accept=?, "
                "reserved_piece=?, updated_at=? WHERE warehouse_code=? AND slot_no=?",
                (accept_no, acc["paper_no"], accept_no, reserved_piece, ts,
                 acc["warehouse_code"], slot_no),
            )
            conn.execute(
                "INSERT INTO slot_events(warehouse_code,slot_no,action,accept_no,paper_no,"
                "piece_code,detail,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (acc["warehouse_code"], slot_no, "预留货位", accept_no, acc["paper_no"],
                 reserved_piece,
                 values.get("用途") or f"仓库政策：为已受理且未核完的 {accept_no} 保留货位", ts),
            )
            return {"slot": _row(conn, "SELECT * FROM slots WHERE warehouse_code=? AND slot_no=?",
                                  (acc["warehouse_code"], slot_no)),
                    "message": f"货位 {slot_no} 已为 {accept_no}（末件 {reserved_piece}）保留"}

    def release_slot(self, values: dict[str, Any]) -> dict[str, Any]:
        warehouse_code = str(values.get("仓库编号", "WH-WH01")).strip()
        slot_no = str(values.get("货位编号", "")).strip()
        with arrival_store.connect(write=True) as conn:
            self._release_slot(conn, warehouse_code, slot_no,
                               action="手动释放", detail=values.get("原因") or "仓库手动释放货位")
            return {"slot": _row(conn, "SELECT * FROM slots WHERE warehouse_code=? AND slot_no=?",
                                  (warehouse_code, slot_no))}

    def apply_slot(self, values: dict[str, Any]) -> dict[str, Any]:
        paper_no = str(values.get("纸单编号", "")).strip()
        warehouse_code = str(values.get("仓库编号", "WH-WH01")).strip()
        with arrival_store.connect(write=True) as conn:
            paper = _row(conn, "SELECT * FROM paper_slips WHERE warehouse_code=? AND paper_no=?",
                         (warehouse_code, paper_no))
            if paper is None:
                raise ArrivalError(f"纸单 {paper_no} 在 {warehouse_code} 未登记", 404)
            acc = _row(conn,
                       "SELECT * FROM acceptances WHERE warehouse_code=? AND paper_no=? "
                       "ORDER BY created_at DESC LIMIT 1",
                       (warehouse_code, paper_no))
            if acc is None:
                clerk = self._get_clerk(conn, paper["clerk_id"]) if paper.get("clerk_id") else None
                ts = now_text()
                n = conn.execute(
                    "SELECT COUNT(*) c FROM acceptances WHERE warehouse_code=? AND paper_no=?",
                    (warehouse_code, paper_no)).fetchone()["c"] + 1
                accept_no = f"SL-{paper_no}-{n:03d}"
                conn.execute(
                    "INSERT INTO acceptances(accept_no,warehouse_code,paper_no,clerk_id,clerk_name,"
                    "submitted_qty,unloaded_qty,status,created_at,updated_at,remark)"
                    " VALUES (?,?,?,?,?,?,?, '已受理',?,?,?)",
                    (accept_no, warehouse_code, paper_no, paper["clerk_id"], paper["clerk_name"],
                     paper["declared_qty"],
                     conn.execute("SELECT COUNT(*) c FROM pieces WHERE warehouse_code=? AND paper_no=? AND unloaded=1",
                                  (warehouse_code, paper_no)).fetchone()["c"],
                     ts, ts, "货位申请触发受理登记"),
                )
                conn.execute("UPDATE pieces SET accept_no=? WHERE warehouse_code=? AND paper_no=?",
                             (accept_no, warehouse_code, paper_no))
                acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
                self._project_waybill(
                    conn, accept_no, paper,
                    clerk or {"name": paper.get("clerk_name") or "收货员"})
                acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            n = conn.execute(
                "SELECT COUNT(*) c FROM slot_requests WHERE paper_no=? AND warehouse_code=?",
                (paper_no, warehouse_code)).fetchone()["c"] + 1
            request_no = str(values.get("申请号") or f"SQ-{paper_no}-{n:03d}")
            qty = int(values.get("件数") or paper["declared_qty"])
            preferred = values.get("货位编号") or values.get("期望货位")
            ts = now_text()
            conn.execute(
                "INSERT INTO slot_requests(request_no,warehouse_code,paper_no,accept_no,qty,"
                "preferred_slot,proof_ready,status,created_at,updated_at,note)"
                " VALUES (?,?,?,?,?,?,1, '排队中',?,?,?)",
                (request_no, warehouse_code, paper_no, acc["accept_no"], qty, preferred,
                 ts, ts, values.get("备注") or "凭证齐备，申请最终货位"),
            )
            conn.execute("INSERT INTO queue_logs(request_no,action,detail,created_at) VALUES (?,?,?,?)",
                         (request_no, "入队",
                          f"{paper_no} 申请 {qty} 个货位，期望 {preferred or '自动'}；凭证齐备", ts))
            allocated = self._try_allocate(conn, request_no)
            req = _row(conn, "SELECT * FROM slot_requests WHERE request_no=?", (request_no,))
            slots = _rows(conn, "SELECT slot_no,status,accept_no,paper_no,piece_code FROM slots "
                               "WHERE warehouse_code=? ORDER BY slot_no", (warehouse_code,))
            return {
                "request": req,
                "能否入库": req["status"] == "已分配",
                "状态": req["status"],
                "分配货位": req["slot_no"],
                "排队位置": self._queue_position(conn, request_no) if req["status"] == "排队中" else 0,
                "货位现状": slots,
                "续办说明": (
                    "已按原申请进入续办队列：凭证与已卸状态保留，货位释放后按 FIFO 沿原申请号自动分配，"
                    "无需重新提交凭证" if req["status"] == "排队中"
                    else f"已分配货位 {req['slot_no']}，可继续办理入库确认"),
            }

    def _queue_position(self, conn, request_no: str) -> int:
        rows = _rows(conn,
                     "SELECT request_no FROM slot_requests WHERE status='排队中' ORDER BY rowid")
        return next((i + 1 for i, r in enumerate(rows) if r["request_no"] == request_no), 0)

    def _try_allocate(self, conn, request_no: str) -> bool:
        req = _row(conn, "SELECT * FROM slot_requests WHERE request_no=?", (request_no,))
        if req is None or req["status"] != "排队中":
            return False
        arrival_store.ensure_slots(conn, req["warehouse_code"])
        target = None
        if req["preferred_slot"]:
            target = _row(
                conn,
                "SELECT * FROM slots WHERE warehouse_code=? AND slot_no=? AND status='空闲'",
                (req["warehouse_code"], req["preferred_slot"]))
        if target is None:
            target = _row(
                conn,
                "SELECT * FROM slots WHERE warehouse_code=? AND status='空闲' ORDER BY slot_no LIMIT 1",
                (req["warehouse_code"],))
        if target is None:
            return False
        # 关联本票一件已卸待位/货台的件
        piece = _row(
            conn,
            "SELECT * FROM pieces WHERE accept_no=? AND unloaded=1 AND (slot_no IS NULL OR slot_no='') "
            "ORDER BY seq LIMIT 1",
            (req["accept_no"],))
        piece_code = piece["piece_code"] if piece else None
        self._occupy_slot(conn, req["warehouse_code"], target["slot_no"],
                          paper_no=req["paper_no"], piece_code=piece_code or req["paper_no"],
                          accept_no=req["accept_no"], request_no=request_no,
                          action="队列续办分配",
                          detail=f"排队申请 {request_no} 按原申请续办分配 {target['slot_no']}")
        if piece:
            conn.execute(
                "UPDATE pieces SET location_state='货台', slot_no=?, updated_at=? WHERE rowid=?",
                (target["slot_no"], now_text(),
                 self._piece_rowid(conn, req["warehouse_code"], req["paper_no"], piece["piece_code"])))
        ts = now_text()
        conn.execute(
            "UPDATE slot_requests SET status='已分配', slot_no=?, allocated_at=?, retry_count="
            "retry_count+1, updated_at=? WHERE request_no=?",
            (target["slot_no"], ts, ts, request_no))
        conn.execute("INSERT INTO queue_logs(request_no,action,detail,created_at) VALUES (?,?,?,?)",
                     (request_no, "分配", f"货位释放/有空位，沿原申请分配 {target['slot_no']}", ts))
        return True

    def pump_queue(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        """公开入口：新开写事务驱动排队申请续办。"""
        with arrival_store.connect(write=True) as conn:
            return self._pump_queue_conn(conn)

    def _pump_queue_conn(self, conn: sqlite3.Connection) -> dict[str, Any]:
        processed = []
        waiting = _rows(conn, "SELECT * FROM slot_requests WHERE status='排队中' ORDER BY rowid")
        for req in waiting:
            if self._try_allocate(conn, req["request_no"]):
                req_after = _row(conn, "SELECT * FROM slot_requests WHERE request_no=?",
                                 (req["request_no"],))
                completed = self._complete_request_if_ready(conn, req_after)
                processed.append({"申请号": req["request_no"], "状态": req_after["status"],
                                  "货位": req_after["slot_no"], "已入库": completed})
        return {"processed": processed, "剩余排队":
                conn.execute("SELECT COUNT(*) c FROM slot_requests WHERE status='排队中'").fetchone()["c"]}

    def _complete_request_if_ready(self, conn, req: dict[str, Any]) -> bool:
        """凭证齐备且有已卸件的排队申请，分配货位后沿原受理完成签收与核账。"""
        if req["status"] != "已分配" or not req["proof_ready"]:
            return False
        acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (req["accept_no"],))
        if acc is None:
            return False
        pieces = _rows(conn, "SELECT * FROM pieces WHERE accept_no=? AND unloaded=1 ORDER BY seq",
                       (acc["accept_no"],))
        if not pieces:
            return False
        clerk = self._get_clerk(conn, acc["clerk_id"]) or self._get_clerk(conn, "C-REC-LX")
        confirmed = self._confirm_pieces(conn, acc, [p["piece_code"] for p in pieces],
                                        clerk, remark="排队续办：货位分配后凭证齐备，完成入库确认")
        ts = now_text()
        conn.execute("UPDATE slot_requests SET status='已入库', completed_at=?, updated_at=? "
                     "WHERE request_no=?", (ts, ts, req["request_no"]))
        conn.execute("INSERT INTO queue_logs(request_no,action,detail,created_at) VALUES (?,?,?,?)",
                     (req["request_no"], "入库",
                      f"沿原受理 {acc['accept_no']} 确认 {confirmed['累计签收件数']} 件，"
                      f"签收编号 {confirmed['sign_no']}", ts))
        return True

    def move_piece_internal(self, values: dict[str, Any]) -> dict[str, Any]:
        accept_no = str(values.get("受理号", "")).strip()
        piece_code = str(values.get("件号", "")).strip()
        inner = str(values.get("目标仓内货位") or "").strip()
        with arrival_store.connect(write=True) as conn:
            acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            if acc is None:
                raise ArrivalError(f"受理号 {accept_no} 不存在", 404)
            piece = _row(conn, "SELECT * FROM pieces WHERE accept_no=? AND piece_code=?",
                         (accept_no, piece_code))
            if piece is None:
                raise ArrivalError(f"件号 {piece_code} 不属于受理 {accept_no}", 404)
            if not piece["slot_no"]:
                raise ArrivalError(f"{piece_code} 当前不在最终货台货位上（状态 {piece['location_state']}）", 409)
            dock_slot = piece["slot_no"]
            if not inner:
                n = conn.execute(
                    "SELECT COUNT(*) c FROM pieces WHERE inner_location LIKE 'IN-%'").fetchone()["c"] + 1
                inner = f"IN-A-{n:02d}"
            ts = now_text()
            self._release_slot(conn, acc["warehouse_code"], dock_slot, action="移入仓内",
                               detail=f"{piece_code} 从货台 {dock_slot} 移入仓内 {inner}，腾出貨台货位")
            conn.execute(
                "UPDATE pieces SET location_state='仓内', slot_no=NULL, inner_location=?, updated_at=? "
                "WHERE rowid=?",
                (inner, ts, self._piece_rowid(conn, acc["warehouse_code"], acc["paper_no"], piece_code)))
            return {"件号": piece_code, "腾出貨台货位": dock_slot, "仓内货位": inner,
                    "message": f"{piece_code} 已移入仓内 {inner}，货台 {dock_slot} 释放"}

    # ─────────────────────────── 原受理号确认签收 + 核账 ───────────────────────────

    def confirm_delivery(self, accept_no: str, values: dict[str, Any]) -> dict[str, Any]:
        clerk_id = values.get("收货员编号", "C-REC-LX")
        with arrival_store.connect(write=True) as conn:
            acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            if acc is None:
                raise ArrivalError(f"受理号 {accept_no} 不存在", 404)
            clerk = self._require_clerk(
                conn, clerk_id, roles={"收货员"}, warehouse_code=acc["warehouse_code"])
            codes = values.get("件号")
            if codes:
                target = [c for c in codes]
            else:
                target = [p["piece_code"] for p in _rows(
                    conn,
                    "SELECT piece_code FROM pieces WHERE accept_no=? AND unloaded=1 AND proof_ok=1 "
                    "AND confirmed=0 ORDER BY seq", (accept_no,))]
            result = self._confirm_pieces(conn, acc, target, clerk,
                                          remark=values.get("备注") or "按原受理号确认已交付件")
            receipt = self._refresh_receipt_after_confirm(conn, acc)
            return {**result, "receipt": receipt,
                    "message": f"已按原受理号 {accept_no} 确认 {result['本次确认件数']} 件，"
                               f"原签收编号 {result['sign_no']} 累计 {result['累计签收件数']} 件"}

    def supplement_retry(self, accept_no: str, values: dict[str, Any]) -> dict[str, Any]:
        """库管沿原受理补收并重试：登记末件实际卸货 → 校验终证 → 复用原签收编号补确认 →
        释放保留货位 → 驱动排队续办。"""
        operator_id = values.get("操作人编号") or values.get("库管编号") or "C-KEEPER-WK"
        with arrival_store.connect(write=True) as conn:
            acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            if acc is None:
                raise ArrivalError(f"受理号 {accept_no} 不存在", 404)
            operator = self._require_clerk(
                conn, operator_id, roles={"收货员", "库管"}, warehouse_code=acc["warehouse_code"])
            codes = values.get("补收件号") or [
                p["piece_code"] for p in _rows(
                    conn, "SELECT piece_code FROM pieces WHERE accept_no=? AND confirmed=0 ORDER BY seq",
                    (accept_no,))]
            # 可选：在重试请求中直接登记末件卸入指定腾出的货位
            slot_no = values.get("货位编号")
            for code in codes:
                piece = _row(conn, "SELECT * FROM pieces WHERE accept_no=? AND piece_code=?",
                             (accept_no, code))
                if piece is None:
                    raise ArrivalError(f"补收件号 {code} 不属于受理 {accept_no}", 404)
                if not piece["unloaded"]:
                    if slot_no:
                        self._occupy_slot(conn, acc["warehouse_code"], slot_no,
                                          paper_no=acc["paper_no"], piece_code=code,
                                          accept_no=accept_no, request_no=None,
                                          action="末件实际卸货补收",
                                          detail=f"第 {piece['seq']} 件实际卸入腾出的 {slot_no}")
                        conn.execute(
                            "UPDATE pieces SET unloaded=1, location_state='货台', slot_no=?, "
                            "updated_at=? WHERE rowid=?",
                            (slot_no, now_text(),
                             self._piece_rowid(conn, acc["warehouse_code"], acc["paper_no"], code)))
                    else:
                        raise ArrivalError(
                            f"{code} 尚未实际卸货，不能补收入库；请先登记实际卸货与货位", 409)
                piece = _row(conn, "SELECT * FROM pieces WHERE accept_no=? AND piece_code=?",
                             (accept_no, code))
                if not piece["proof_ok"]:
                    raise ArrivalError(
                        f"{code} 缺少有效终点凭证（终点上报或终点仓核实纸单），"
                        f"中转站上报/预约时间无效，不能补收确认", 409)
            clerk = self._get_clerk(conn, acc["clerk_id"]) or operator
            result = self._confirm_pieces(conn, acc, codes, clerk,
                                          remark=f"库管{operator['name']}沿原受理补收重试")
            # 末件已落位：释放本受理针对末件的货位预留（如 CW-12）
            released = []
            for s in _rows(conn,
                           "SELECT * FROM slots WHERE warehouse_code=? AND status='预留' "
                           "AND reserved_for_accept=?",
                           (acc["warehouse_code"], accept_no)):
                self._release_slot(conn, acc["warehouse_code"], s["slot_no"],
                                   action="补收完成释放预留",
                                   detail=f"{acc['paper_no']} 末件已实际卸货补收，预留货位 {s['slot_no']} 释放给续办队列")
                released.append(s["slot_no"])
            acc2 = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?", (accept_no,))
            receipt = self._issue_receipt(
                conn, acc2, "末件已取得有效终点凭证并实际卸货，库管沿原受理补收重试完成")
            if result["累计签收件数"] >= result["总件数"]:
                conn.execute("UPDATE proof_receipts SET status='已补证办结', updated_at=? "
                             "WHERE accept_no=?", (now_text(), accept_no))
                conn.execute("UPDATE acceptances SET status='已办结', updated_at=? WHERE accept_no=?",
                             (now_text(), accept_no))
            # 驱动等待中的货位申请续办（复用当前事务连接，避免嵌套写锁）
            queue_result = self._pump_queue_conn(conn)
            return {"补收": result, "释放预留货位": released, "receipt":
                    _row(conn, "SELECT * FROM proof_receipts WHERE accept_no=?", (accept_no,)),
                    "queue": queue_result,
                    "message": f"沿原受理 {accept_no} 补收重试完成，原签收编号 {result['sign_no']} "
                               f"累计 {result['累计签收件数']}/{result['总件数']} 件"}

    def _refresh_receipt_after_confirm(self, conn, acc: dict[str, Any]) -> dict[str, Any] | None:
        receipt = _row(conn, "SELECT * FROM proof_receipts WHERE accept_no=?", (acc["accept_no"],))
        if receipt is None:
            return None
        sign = _row(conn, "SELECT * FROM signoffs WHERE accept_no=?", (acc["accept_no"],))
        if sign and sign["confirmed_qty"] > 0 and receipt["status"] == "待补证":
            conn.execute("UPDATE proof_receipts SET status='部分确认', updated_at=? WHERE receipt_no=?",
                         (now_text(), receipt["receipt_no"]))
        return _row(conn, "SELECT * FROM proof_receipts WHERE receipt_no=?", (receipt["receipt_no"],))

    def _confirm_pieces(self, conn, acc: dict[str, Any], codes: list[str],
                        clerk: dict[str, Any], *, remark: str) -> dict[str, Any]:
        """在给定事务内按件确认交付、复用/创建原签收编号并写件级核账记录。"""
        ts = now_text()
        total = conn.execute("SELECT COUNT(*) c FROM pieces WHERE accept_no=?",
                             (acc["accept_no"],)).fetchone()["c"]
        sign_no = acc["sign_no"] or f"QS-{acc['paper_no']}"
        sign = _row(conn, "SELECT * FROM signoffs WHERE sign_no=?", (sign_no,))
        if sign is None:
            conn.execute(
                "INSERT INTO signoffs(sign_no,accept_no,warehouse_code,paper_no,waybill_id,"
                "confirmed_qty,total_qty,status,confirmed_by,created_at,updated_at,remark)"
                " VALUES (?,?,?,?,?,0,?, '部分签收',?,?,?,?)",
                (sign_no, acc["accept_no"], acc["warehouse_code"], acc["paper_no"],
                 acc.get("waybill_id"), total, clerk["clerk_id"], ts, ts, remark),
            )
        confirmed_now = 0
        for code in codes:
            p = _row(conn, "SELECT * FROM pieces WHERE accept_no=? AND piece_code=?",
                     (acc["accept_no"], code))
            if p is None:
                raise ArrivalError(f"件号 {code} 不属于受理 {acc['accept_no']}", 404)
            if p["confirmed"]:
                continue
            if not p["unloaded"]:
                raise ArrivalError(f"{code} 尚未实际卸货，不能确认签收/入库", 409)
            if not p["proof_ok"]:
                raise ArrivalError(f"{code} 缺少有效到站凭证，不能确认签收", 409)
            conn.execute("UPDATE pieces SET confirmed=1, updated_at=? WHERE rowid=?",
                         (ts, self._piece_rowid(conn, acc["warehouse_code"], acc["paper_no"], code)))
            recon_no = f"HZ-{sign_no}-{p['seq']:02d}"
            conn.execute(
                "INSERT OR IGNORE INTO reconciliation_items(recon_no,sign_no,accept_no,"
                "warehouse_code,paper_no,seq,piece_code,slot_no,inner_location,status,"
                "verifiable,basis,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?, '可核账',1,?,?,?)",
                (recon_no, sign_no, acc["accept_no"], acc["warehouse_code"], acc["paper_no"],
                 p["seq"], code, p["slot_no"], p["inner_location"],
                 f"{p['proof_source'] or '终点仓核实纸单'} + 原受理 {acc['accept_no']} 确认", ts, ts),
            )
            confirmed_now += 1
        confirmed_qty = conn.execute(
            "SELECT COUNT(*) c FROM pieces WHERE accept_no=? AND confirmed=1",
            (acc["accept_no"],)).fetchone()["c"]
        status = "已签收" if confirmed_qty >= total else "部分签收"
        conn.execute(
            "UPDATE signoffs SET confirmed_qty=?, total_qty=?, status=?, confirmed_by=?, "
            "updated_at=?, remark=? WHERE sign_no=?",
            (confirmed_qty, total, status, clerk["clerk_id"], ts, remark, sign_no),
        )
        conn.execute("UPDATE acceptances SET sign_no=?, status=?, updated_at=? WHERE accept_no=?",
                     (sign_no, "已办结" if status == "已签收" else "部分确认", ts, acc["accept_no"]))
        self._project_signoff_generic(conn, acc, sign_no, confirmed_qty, total, status, clerk, remark)
        recon_count = conn.execute(
            "SELECT COUNT(*) c FROM reconciliation_items WHERE sign_no=? AND verifiable=1",
            (sign_no,)).fetchone()["c"]
        return {
            "sign_no": sign_no,
            "本次确认件数": confirmed_now,
            "累计签收件数": confirmed_qty,
            "总件数": total,
            "签收状态": status,
            "可核账件数": recon_count,
            "可入库数量": confirmed_qty,
        }

    def _project_signoff_generic(self, conn, acc: dict[str, Any], sign_no: str,
                                 confirmed_qty: int, total: int, status: str,
                                 clerk: dict[str, Any], remark: str) -> None:
        """把补证流程的部分/全部签收投影到既有 waybill / receipt 模块。

        关键：绝不在缺证时把整票运单直接写成「已签收」；数量以补证回执驱动。
        历史回执（receipt 模块中已有记录）不覆盖。
        """
        waybill_id = acc.get("waybill_id")
        wb_state = "已签收" if status == "已签收" else f"部分签收（{confirmed_qty}/{total}件）"
        with store.edit("waybill"):
            rows = store.rows("waybill")
            for wb in rows:
                if waybill_id and str(wb.get("id")) == str(waybill_id):
                    wb["签收状态"] = wb_state
                    wb["签收件数"] = confirmed_qty
                    wb["申报件数"] = total
                    if status != "已签收":
                        wb["abnormal"] = True
                        wb["异常备注"] = f"到货补证：已确认{confirmed_qty}/{total}件，余件待补证"
                    else:
                        wb["abnormal"] = False
                        wb["异常备注"] = ""
                    break
        with store.edit("receipt"):
            rows = store.rows("receipt")
            existing = next((r for r in rows if str(r.get("登记编号")) == sign_no), None)
            ts = now_text().replace("-", "/")
            if existing is None:
                rows.append({
                    "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
                    "status": "已确认", "pending": False,
                    "abnormal": status != "已签收",
                    "运单号": str(waybill_id) if waybill_id else acc["paper_no"],
                    "收货人": f"{clerk['name']}（{acc['warehouse_code']}）",
                    "签收时间": ts,
                    "异常备注": "" if status == "已签收"
                    else f"到货补证回执驱动：本次仅确认已交付可核账 {confirmed_qty}/{total} 件",
                    "登记编号": sign_no,
                    "负责人": clerk["name"],
                    "生效版本": "v1",
                    "备注说明": f"原受理号 {acc['accept_no']}；{remark}；可入库/可核账 {confirmed_qty} 件",
                })
            else:
                existing["status"] = "已确认"
                existing["异常备注"] = (existing.get("异常备注") or "")

    # ─────────────────────────── 按原签收编号追溯 ───────────────────────────

    def get_signoff(self, sign_no: str) -> dict[str, Any]:
        with arrival_store.connect() as conn:
            sign = _row(conn, "SELECT * FROM signoffs WHERE sign_no=?", (sign_no,))
            if sign is not None:
                acc = _row(conn, "SELECT * FROM acceptances WHERE accept_no=?",
                           (sign["accept_no"],))
                pieces = _rows(conn, "SELECT * FROM pieces WHERE accept_no=? ORDER BY seq",
                               (sign["accept_no"],))
                slots = _rows(
                    conn,
                    "SELECT e.* FROM slot_events e WHERE e.accept_no=? ORDER BY e.id",
                    (sign["accept_no"],))
                recon = _rows(conn, "SELECT * FROM reconciliation_items WHERE sign_no=? ORDER BY seq",
                              (sign_no,))
                qual = self._qualification_for(conn, acc["paper_no"], acc["warehouse_code"])
                reports = _rows(conn,
                               "SELECT * FROM proof_reports WHERE paper_no=? AND warehouse_code=? ORDER BY id",
                               (acc["paper_no"], acc["warehouse_code"]))
                current_slots = []
                for p in pieces:
                    current_slots.append({
                        "件号": p["piece_code"], "序号": p["seq"],
                        "交付状态": "已确认" if p["confirmed"] else "未确认",
                        "当前位置": p["inner_location"] or (p["slot_no"] or p["location_state"]),
                        "区域": "仓内" if p["location_state"] == "仓内" else
                                ("最终货台" if p["slot_no"] else "车上/待位"),
                        "凭证来源": p["proof_source"],
                    })
                return {
                    "来源": "到货补证流程",
                    "签收编号": sign_no,
                    "原受理号": sign["accept_no"],
                    "纸单编号": sign["paper_no"],
                    "终点仓": sign["warehouse_code"],
                    "签收状态": sign["status"],
                    "确认件数": sign["confirmed_qty"],
                    "总件数": sign["total_qty"],
                    "到货资格数": 1 if qual else 0,
                    "资格来源": qual["source"] if qual else None,
                    "补报次数": qual["report_count"] if qual else 0,
                    "司机补报": reports,
                    "件与货位": current_slots,
                    "货位事件": slots,
                    "核账记录": recon,
                    "核账件数": len(recon),
                    "可复核已交货件数": sum(1 for r in recon if r["verifiable"] == 1),
                }
        # 历史已签收运单：按原回执（通用 receipt 模块）只读返回
        legacy = self._legacy_receipt(sign_no)
        if legacy is not None:
            return legacy
        raise ArrivalError(f"签收编号 {sign_no} 不存在", 404)

    def _legacy_receipt(self, sign_no: str) -> dict[str, Any] | None:
        rows = store.rows("receipt")
        rec = next((r for r in rows if str(r.get("登记编号")) == str(sign_no)
                    or str(r.get("id")) == str(sign_no)), None)
        if rec is None:
            return None
        wb = next((w for w in store.rows("waybill") if str(w.get("id")) == str(rec.get("运单号"))), None)
        return {
            "来源": "历史签收回执（原回执读取）",
            "签收编号": rec.get("登记编号") or rec.get("id"),
            "回执记录": rec,
            "关联运单": wb,
            "签收状态": wb.get("签收状态") if wb else rec.get("status"),
            "件与货位": [],
            "货位事件": [],
            "核账记录": [],
            "核账件数": 0,
            "说明": "历史已经签收的运单按原回执读取，不参与本次补证流程",
        }

    # ─────────────────────────── 通用资源路由适配（/api/arrival_proof） ───────────────────────────

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        with arrival_store.connect() as conn:
            rows = _rows(conn, "SELECT rowid AS rid, * FROM proof_receipts ORDER BY rowid")
        entries = []
        for r in rows:
            entries.append({
                "id": r["rid"],
                "回执编号": r["receipt_no"], "受理号": r["accept_no"],
                "纸单编号": r["paper_no"], "终点仓": r["warehouse_code"],
                "缺证原因": r["reason"], "可入库数量": r["qualified_qty"],
                "待补数量": r["pending_qty"], "下一步": r["next_step"],
                "状态": r["status"], "负责人": "", "备注说明": "",
            })
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                entries = [e for e in entries
                           if expected.casefold() in str(e.get(field, "")).casefold()]
        if keyword and self.LIST_FIELDS:
            kw = keyword.casefold()
            entries = [e for e in entries
                       if any(kw in str(e.get(f, "")).casefold() for f in self.LIST_FIELDS)]
        if status:
            entries = [e for e in entries if e.get("status") == status]
        total = len(entries)
        return entries[(page - 1) * size: page * size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        with arrival_store.connect() as conn:
            r = _row(conn, "SELECT rowid AS rid, * FROM proof_receipts WHERE rowid=?", (entry_id,))
        if r is None:
            return None
        r["id"] = r.pop("rid")
        return r

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS
                   if values.get(f) is None or str(values.get(f)).strip() == ""]
        if missing:
            return None, missing
        paper_no = str(values.get("纸单编号", "手工补证")).strip()
        ts = now_text()
        with arrival_store.connect(write=True) as conn:
            rid = conn.execute(
                "INSERT INTO proof_receipts(receipt_no,accept_no,warehouse_code,paper_no,reason,"
                "qualified_qty,pending_qty,next_step,status,snapshot,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?, '待补证',?,?,?)",
                (f"BZ-MAN-{ts.replace('-', '').replace(':', '').replace(' ', '')}",
                 values.get("受理号") or f"MAN-{paper_no}",
                 values.get("终点仓编号", "WH-WH01"), paper_no, values["缺证原因"],
                 _safe_int(values.get("可入库数量")), _safe_int(values.get("待补数量")),
                 values.get("下一步") or "仓库核对凭证后办理确认或补证",
                 json.dumps({"手工登记": True}, ensure_ascii=False), ts, ts),
            ).lastrowid
        return self.get_entry(rid), []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        with arrival_store.connect(write=True) as conn:
            r = _row(conn, "SELECT rowid AS rid, * FROM proof_receipts WHERE rowid=?", (entry_id,))
            if r is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            conn.execute("UPDATE proof_receipts SET status=?, updated_at=? WHERE rowid=?",
                        (target, now_text(), entry_id))
        entry = self.get_entry(entry_id)
        return entry, f"{self.ENTITY}已{action}"


class _NullCM:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


def meta_rules() -> list[str]:
    return ArrivalProofService().meta()["rules"]


arrival_service = ArrivalProofService()
