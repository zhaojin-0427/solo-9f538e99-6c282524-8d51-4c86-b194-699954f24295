"""试洗对比 API 路由：/api/wash/...

契约以本模块 OpenAPI 为准；除轮次级路径外，每个领样号动作同时提供
``/api/wash/claims/{claim_no}/...`` 顶级路径，便于凭领样号直接操作。
"""

from __future__ import annotations

from fastapi import APIRouter

from . import wash
from .schemas import (
    WashDamageIn,
    WashMeasurementIn,
    WashReplenishIn,
    WashRoundCreate,
    WashStartIn,
    WashSwitchOrderIn,
)

router = APIRouter(prefix="/api/wash", tags=["试洗对比"])


# ---- 轮次 -----------------------------------------------------------------


@router.post(
    "/rounds",
    status_code=201,
    summary="创建试洗轮次：填原洗法+两种新洗法，从一张完工工单原子领三块试布",
    response_description="轮次详情（含三个领样号、角色对应与后续对比结果）",
)
def create_wash_round(payload: WashRoundCreate) -> dict:
    return wash.create_round(payload)


@router.get("/rounds", summary="试洗轮次列表（状态/待补角色/对比是否就绪）")
def list_wash_rounds() -> list[dict]:
    return wash.list_rounds()


@router.get("/rounds/{round_id}", summary="试洗轮次全量详情：领样、开洗、实测、补样链、换单、事件流与缩水率差")
def get_wash_round(round_id: str) -> dict:
    return wash.get_round_safe(round_id)


@router.post(
    "/rounds/{round_id}/replenish",
    status_code=201,
    summary="报损补样方式一：从原工单换一块试布给指定角色，其余实测沿用",
)
def replenish_wash_round(round_id: str, payload: WashReplenishIn) -> dict:
    return wash.replenish(round_id, payload)


@router.post(
    "/rounds/{round_id}/switch-order",
    summary="报损/缺样补样方式二：换一张完工工单，旧领样号停用并整轮重领三块",
)
def switch_wash_order(round_id: str, payload: WashSwitchOrderIn) -> dict:
    return wash.switch_order(round_id, payload)


# ---- 工单可领布 -----------------------------------------------------------------


@router.get(
    "/orders/{order_id}/cloths",
    summary="查询一张工单的全部试布及试洗占用状态（可领/被哪个领样号占用/历史领用）",
)
def list_order_cloths(order_id: str) -> dict:
    return wash.list_cloths(order_id)


# ---- 领样号查询与动作（顶级 claim_no 路径） ---------------------------------------


@router.get("/claims/{claim_no}", summary="按领样号查领样详情（含实测、所属轮次全量）")
def get_wash_claim(claim_no: str) -> dict:
    return wash.get_claim_safe(claim_no)


@router.post("/claims/{claim_no}/start", summary="凭领样号登记开洗（幂等）")
def start_wash_claim(claim_no: str, payload: WashStartIn | None = None) -> dict:
    return wash.start_claim(claim_no, payload)


@router.post(
    "/claims/{claim_no}/measurements",
    summary="报齐洗前/洗后长度（正整数毫米）；每号只记一份，重报幂等",
)
def submit_wash_measurement(claim_no: str, payload: WashMeasurementIn) -> dict:
    return wash.submit_measurement(claim_no, payload)


@router.post("/claims/{claim_no}/damage", summary="回报长度前报损：立即停用该领样号并标记待补")
def damage_wash_claim(claim_no: str, payload: WashDamageIn | None = None) -> dict:
    return wash.report_damage(claim_no, payload)


# ---- 轮次作用域别名（/rounds/{rid}/claims/{no}/...） -----------------------------


@router.post(
    "/rounds/{round_id}/claims/{claim_no}/start",
    summary="（轮次作用域）凭领样号登记开洗",
    include_in_schema=False,
)
def start_wash_claim_scoped(round_id: str, claim_no: str, payload: WashStartIn | None = None) -> dict:
    return wash.start_claim(claim_no, payload, round_id=round_id)


@router.post(
    "/rounds/{round_id}/claims/{claim_no}/measurements",
    summary="（轮次作用域）报洗前/洗后长度",
    include_in_schema=False,
)
def submit_wash_measurement_scoped(
    round_id: str, claim_no: str, payload: WashMeasurementIn
) -> dict:
    return wash.submit_measurement(claim_no, payload, round_id=round_id)


@router.post(
    "/rounds/{round_id}/claims/{claim_no}/damage",
    summary="（轮次作用域）报损停用领样号",
    include_in_schema=False,
)
def damage_wash_claim_scoped(
    round_id: str, claim_no: str, payload: WashDamageIn | None = None
) -> dict:
    return wash.report_damage(claim_no, payload, round_id=round_id)
