"""跨合同配货 API：批量确认分配、分配签收回执、逐条签收、分车出库、改约与重发。

路由前缀 ``/api/allocation``。该路由在 ``app.routers`` 中先于通用资源路由
注册，避免 ``/api/{module}/{entry_id}`` 之类的动态路径抢先匹配固定路径。

业务规则全部在 ``app.services.allocation.AllocationService`` 中，
路由层只做请求解析与响应包装；领域规则失败统一返回 HTTP 200 + ``{ok: false}``，
与平台既有动作接口约定保持一致。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services.allocation import AllocationError, allocation_service

router = APIRouter(prefix="/api/allocation", tags=["跨合同配货"])


class BatchConfirmIn(BaseModel):
    batch_code: str
    client_ref: str | None = None
    operator: str | None = ""
    note: str | None = ""
    items: list[dict[str, Any]] = Field(default_factory=list)


class BatchIn(BaseModel):
    code: str
    total_kg: float | str
    name: str | None = ""
    harvest_ref: str | None = ""


class ContractIn(BaseModel):
    code: str
    buyer: str
    variety: str | None = ""
    demand_kg: float | str | None = 0


class SignIn(BaseModel):
    kg: float | str | None = None
    signer: str | None = ""
    proof_no: str | None = None
    buyer: str | None = None
    contract_code: str | None = None


class ResendIn(BaseModel):
    reason: str | None = ""
    operator: str | None = ""


class ShipmentIn(BaseModel):
    receipt_no: str | None = None
    item_id: int | None = None
    kg: float | str | None = None
    truck_no: str | None = ""
    driver: str | None = ""
    operator: str | None = ""
    proof_no: str | None = ""
    ship_no: str | None = None


class ReleaseIn(BaseModel):
    kg: float | str | None = None
    reason: str | None = ""
    operator: str | None = ""


class RescheduleIn(BaseModel):
    batch_code: str | None = None
    kg: float | str | None = None
    target_batch: str | None = ""
    target_date: str | None = ""
    reason: str | None = ""
    operator: str | None = ""


def _run(fn, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """执行服务调用，把重量解析等领域异常转成平台统一的 ok=false 响应。"""
    try:
        return fn(*args, **kwargs)
    except AllocationError as exc:
        return {"ok": False, "message": str(exc)}


# ---------------------------------------------------------------- 查询
@router.get("/state")
def allocation_state() -> dict[str, Any]:
    """配货工作台一次性快照：批次余额、合同对应、回执台账、装车单、事件。"""
    return allocation_service.state()


@router.get("/batches")
def list_batches() -> dict[str, Any]:
    return allocation_service.list_batches()


@router.get("/batches/{batch_code}")
def batch_detail(batch_code: str) -> dict[str, Any]:
    return allocation_service.batch_detail(batch_code)


@router.get("/contracts")
def list_contracts() -> dict[str, Any]:
    return allocation_service.list_contracts()


@router.get("/contracts/{code}")
def contract_status(code: str) -> dict[str, Any]:
    return allocation_service.contract_status(code)


@router.get("/receipts")
def list_receipts(
    batch_code: str | None = None,
    contract_code: str | None = None,
    buyer: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    filters = {k: v for k, v in {
        "batch_code": batch_code, "contract_code": contract_code,
        "buyer": buyer, "status": status,
    }.items() if v}
    return allocation_service.list_receipts(filters)


@router.get("/receipts/{receipt_no}")
def receipt_detail(receipt_no: str) -> dict[str, Any]:
    return allocation_service.receipt_detail(receipt_no)


@router.get("/submissions/{submission_id}")
def submission_detail(submission_id: int) -> dict[str, Any]:
    return allocation_service.submission_detail(submission_id)


@router.get("/loading-check")
def loading_check(batch_code: str, contract_code: str) -> dict[str, Any]:
    """核对同一笔重量当前归合同先出（reserved）还是已退回供重新分配（returned）。"""
    return allocation_service.loading_check(batch_code, contract_code)


# ---------------------------------------------------------------- 登记
@router.post("/batches")
def register_batch(payload: BatchIn) -> dict[str, Any]:
    return _run(allocation_service.upsert_batch, payload.model_dump())


@router.post("/contracts")
def register_contract(payload: ContractIn) -> dict[str, Any]:
    return _run(allocation_service.upsert_contract, payload.model_dump())


# ---------------------------------------------------------------- 批量确认
@router.post("/batch-confirm")
def batch_confirm(payload: BatchConfirmIn) -> dict[str, Any]:
    """按合同编号一次提交多条合同分配，签发分项分配签收回执。

    相同 ``client_ref`` 重放返回原回执；并发下由事务锁 + 合同级防重保证
    一个合同不会在同一批次重复消耗余量。
    """
    return _run(allocation_service.confirm_batch, payload.model_dump(exclude_none=True))


# ---------------------------------------------------------------- 签收 / 重发
@router.post("/receipts/{receipt_no}/sign")
def sign_receipt(receipt_no: str, payload: SignIn) -> dict[str, Any]:
    """收购商对分项回执逐条签收；签收凭据与合同/收购商绑定，不可跨合同挪用。"""
    return _run(allocation_service.sign_receipt, receipt_no,
                payload.model_dump(exclude_none=True))


@router.post("/receipts/{receipt_no}/resend")
def resend_receipt(receipt_no: str, payload: ResendIn | None = None) -> dict[str, Any]:
    """回执丢失补发：只重发凭据副本，台账重量不变、不重复核销。"""
    return allocation_service.resend_receipt(
        receipt_no, payload.model_dump() if payload is not None else {})


@router.post("/submissions/{submission_id}/resend")
def resend_submission(submission_id: int, payload: ResendIn | None = None) -> dict[str, Any]:
    """整批批量回执重发（含全部分项），已签收部分不会重复核销。"""
    return allocation_service.resend_submission(
        submission_id, payload.model_dump() if payload is not None else {})


# ---------------------------------------------------------------- 出库 / 释放 / 改约
@router.post("/shipments")
def create_shipment(payload: ShipmentIn) -> dict[str, Any]:
    """收获工作台确认装车出库：凭签收凭据扣减对应合同实发，同一回执可分多车。"""
    return _run(allocation_service.create_shipment, payload.model_dump(exclude_none=True))


@router.post("/items/{item_id}/release")
def release_item(item_id: int, payload: ReleaseIn) -> dict[str, Any]:
    """把未签收的在配重量释放回批次可配余量；已签收/已出库量禁止回并。"""
    return _run(allocation_service.release_item, item_id, payload.model_dump(exclude_none=True))


@router.post("/contracts/{code}/reschedule")
def reschedule_contract(code: str, payload: RescheduleIn) -> dict[str, Any]:
    """整笔改约：未签收部分可退回余量池，缺口登记到目标批次/交期。"""
    return _run(allocation_service.reschedule_contract, code,
                payload.model_dump(exclude_none=True))


# ---------------------------------------------------------------- 场景 / 运维
@router.post("/scenario/load")
def load_demo_scenario() -> dict[str, Any]:
    """一键载入题目给定的 H8/S1/S2/S3 冲突局面（幂等）。"""
    return allocation_service.load_demo_scenario()


@router.post("/admin/reset")
def admin_reset() -> dict[str, Any]:
    """清空配货台账并恢复标准场景（测试与演示用）。"""
    return allocation_service.reset()
