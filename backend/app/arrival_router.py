"""到货补证回执 HTTP 接口：把 A19 场景的每个业务动作暴露为可调用契约。

路径前缀 ``/api/arrival-proof``（同时在通用资源表注册 ``arrival_proof`` 模块，
见 app/services/__init__.py）。请求体直接使用中文字段名，便于仓库/货主系统对接。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services.arrival_proof import ArrivalError, arrival_service

router = APIRouter(prefix="/api/arrival-proof", tags=["到货补证回执"])


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class PaperIn(_Base):
    纸单编号: str = Field(min_length=1)
    终点仓编号: str = "WH-WH01"
    终点仓名称: str | None = None
    关联运单: str | None = None
    货主: str | None = None
    收货员编号: str | None = "C-REC-LX"
    收货员: str | None = None
    申报件数: int = 12
    凭证类型: str = "终点仓核实纸单"
    签字: bool = True
    备注: str | None = None


class ClerkIn(_Base):
    clerk_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    role: str = Field(default="收货员")
    warehouse_code: str = "WH-WH01"
    warehouse_name: str = "武汉终点仓"


class UnloadIn(_Base):
    纸单编号: str = Field(min_length=1)
    仓库编号: str = "WH-WH01"
    件号: list[str] | None = None
    实际卸货件数: int | None = None
    货位分配: str = "自动"  # 自动 / 不分配
    货位编号: str | None = None


class AcceptanceIn(_Base):
    纸单编号: str = Field(min_length=1)
    仓库编号: str = "WH-WH01"
    收货员编号: str = "C-REC-LX"
    提交件数: int | None = None
    备注: str | None = None


class CorrectionIn(_Base):
    受理号: str = Field(min_length=1)
    核验员编号: str = "C-VERIFY-ZH"
    实际卸货件数: int | None = None
    仍在车上件数: int | None = None
    更正件号: list[str] | None = None
    更正原因: str | None = None


class ReportIn(_Base):
    纸单编号: str = Field(min_length=1)
    仓库编号: str = "WH-WH01"
    上报节点: str = Field(min_length=1)  # 中转站 / 终点 / 预约
    上报类型: str | None = None
    司机: str | None = None
    坐标: str | None = None
    上报时间: str | None = None
    去重键: str | None = None


class ReserveIn(_Base):
    受理号: str = Field(min_length=1)
    货位编号: str = Field(min_length=1)
    预留件号: str | None = None
    用途: str | None = None


class ReleaseIn(_Base):
    仓库编号: str = "WH-WH01"
    货位编号: str = Field(min_length=1)
    原因: str | None = None


class SlotApplyIn(_Base):
    纸单编号: str = Field(min_length=1)
    仓库编号: str = "WH-WH01"
    件数: int | None = None
    货位编号: str | None = None
    申请号: str | None = None
    备注: str | None = None


class MoveInternalIn(_Base):
    受理号: str = Field(min_length=1)
    件号: str = Field(min_length=1)
    目标仓内货位: str | None = None


class ConfirmIn(_Base):
    收货员编号: str = "C-REC-LX"
    件号: list[str] | None = None
    签收时间: str | None = None
    备注: str | None = None


class SupplementRetryIn(_Base):
    操作人编号: str | None = "C-KEEPER-WK"
    库管编号: str | None = None
    补收件号: list[str] | None = None
    货位编号: str | None = None
    备注: str | None = None


def _call(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except ArrivalError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/meta", summary="凭证规则与场景常量")
def meta() -> dict[str, Any]:
    return arrival_service.meta()


@router.get("/overview", summary="到货补证看板")
def overview() -> dict[str, Any]:
    return arrival_service.overview()


@router.get("/clerks", summary="仓库人员名册（含归属仓与角色）")
def clerks() -> list[dict[str, Any]]:
    return arrival_service.list_clerks()


@router.post("/clerks", status_code=201, summary="登记仓库人员")
def register_clerk(body: ClerkIn) -> dict[str, Any]:
    from app.arrival_store import arrival_store
    from app.services.arrival_proof import now_text
    with arrival_store.connect(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO clerks(clerk_id,name,role,warehouse_code,warehouse_name)"
            " VALUES (?,?,?,?,?)",
            (body.clerk_id, body.name, body.role, body.warehouse_code, body.warehouse_name),
        )
    return {"ok": True, "clerk": body.model_dump(), "时间": now_text()}


@router.post("/papers", status_code=201, summary="登记签字纸单并形成唯一到货资格")
def register_paper(body: PaperIn) -> dict[str, Any]:
    result = _call(arrival_service.register_paper, body.model_dump())
    return {"ok": True, "message": "纸单已登记" + ("（重复登记返回原记录）" if not result["created"] else ""),
            **result}


@router.get("/papers", summary="查询纸单")
def list_papers(仓库编号: str | None = None) -> list[dict[str, Any]]:
    return arrival_service.list_papers(仓库编号)


@router.post("/unloads", summary="登记件级卸货（可自动分配货台货位）")
def record_unloads(body: UnloadIn) -> dict[str, Any]:
    return {"ok": True, **_call(arrival_service.record_unloads, body.model_dump())}


@router.post("/acceptances", status_code=201, summary="收货员凭纸单提交入库，取得原受理号")
def create_acceptance(body: AcceptanceIn) -> dict[str, Any]:
    entry = _call(arrival_service.create_acceptance, body.model_dump())
    return {"ok": True, "message": f"已受理，受理号 {entry['accept_no']}（原受理号后续全程复用）",
            "受理号": entry["accept_no"], "entry": entry}


@router.get("/acceptances", summary="查询受理单")
def list_acceptances(纸单编号: str | None = None) -> list[dict[str, Any]]:
    return arrival_service.list_acceptances(纸单编号)


@router.get("/acceptances/{accept_no}", summary="受理单完整聚合（件/更正/回执/签收/核账/补报）")
def get_acceptance(accept_no: str) -> dict[str, Any]:
    return _call(arrival_service.get_acceptance, accept_no)


@router.post("/corrections", summary="核验员更正末件卸货情况并出具到货补证回执")
def correct_unloading(body: CorrectionIn) -> dict[str, Any]:
    result = _call(arrival_service.correct_unloading, body.model_dump())
    return {"ok": True, "message": "卸货更正已记录，到货补证回执已出具", **result}


@router.post("/reports", summary="司机补报节点（中转无效/终点有效，资格去重）")
def record_report(body: ReportIn) -> dict[str, Any]:
    result = _call(arrival_service.record_report, body.model_dump())
    return {"ok": True, **result}


@router.get("/qualifications", summary="到货资格列表（纸单维度唯一）")
def qualifications() -> list[dict[str, Any]]:
    return arrival_service.list_qualifications()


@router.get("/receipts", summary="到货补证回执列表")
def receipts() -> list[dict[str, Any]]:
    return arrival_service.list_receipts()


@router.get("/slots", summary="12 个货位当前有效占用")
def slots(仓库编号: str = "WH-WH01") -> list[dict[str, Any]]:
    return arrival_service.list_slots(仓库编号)


@router.post("/slots/reserve", summary="为已受理未核完货物保留货位")
def reserve_slot(body: ReserveIn) -> dict[str, Any]:
    result = _call(arrival_service.reserve_slot, body.model_dump())
    return {"ok": True, **result}


@router.post("/slots/release", summary="释放货位预留/占用")
def release_slot(body: ReleaseIn) -> dict[str, Any]:
    result = _call(arrival_service.release_slot, body.model_dump())
    return {"ok": True, **result}


@router.post("/slots/apply", summary="另一票申请货位（无空位则进入续办队列）")
def apply_slot(body: SlotApplyIn) -> dict[str, Any]:
    result = _call(arrival_service.apply_slot, body.model_dump())
    return {"ok": True, **result}


@router.get("/queue", summary="货位续办队列与日志")
def queue() -> dict[str, Any]:
    from app.arrival_store import arrival_store
    from app.services.arrival_proof import _rows
    with arrival_store.connect() as conn:
        requests = _rows(conn, "SELECT * FROM slot_requests ORDER BY rowid")
        logs = _rows(conn, "SELECT * FROM queue_logs ORDER BY id")
    return {"requests": requests, "logs": logs}


@router.post("/slots/queue/pump", summary="驱动排队申请按原申请续办分配")
def pump_queue() -> dict[str, Any]:
    return {"ok": True, **arrival_service.pump_queue()}


@router.post("/slots/move-internal", summary="一件从货台移入仓内，腾出貨台货位")
def move_internal(body: MoveInternalIn) -> dict[str, Any]:
    result = _call(arrival_service.move_piece_internal, body.model_dump())
    return {"ok": True, **result}


@router.post("/acceptances/{accept_no}/confirm", summary="用原受理号确认已具备凭证的已交付件（前11件）")
def confirm_delivery(accept_no: str, body: ConfirmIn) -> dict[str, Any]:
    result = _call(arrival_service.confirm_delivery, accept_no, body.model_dump())
    return {"ok": True, **result}


@router.post("/acceptances/{accept_no}/supplement-retry",
             summary="库管沿原受理补收重试（末件卸货+终证齐备后补确认并驱动队列）")
def supplement_retry(accept_no: str, body: SupplementRetryIn) -> dict[str, Any]:
    result = _call(arrival_service.supplement_retry, accept_no, body.model_dump())
    return {"ok": True, **result}


@router.get("/signoffs/{sign_no}", summary="按原签收编号追溯两票关联货位与核账记录")
def signoff_trace(sign_no: str) -> dict[str, Any]:
    return _call(arrival_service.get_signoff, sign_no)


@router.get("/reconciliations", summary="财务核账视图：仅可复核的已交货件")
def reconciliations(签收编号: str | None = None, 受理号: str | None = None) -> dict[str, Any]:
    return arrival_service.list_reconciliations(sign_no=签收编号, accept_no=受理号)
