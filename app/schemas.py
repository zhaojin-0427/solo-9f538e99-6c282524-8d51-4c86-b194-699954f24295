"""FastAPI 请求模型（长度一律整厘米，使用 StrictInt 拒绝小数/布尔）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

SegmentKind = Literal["waste", "sample"]

_ORDER_EXAMPLE = {
    "title": "试布批次-001",
    "required_blocks": 2,
    "segments": [
        {"id": "w0", "kind": "waste", "name": "头道废边", "length_cm": 20},
        {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 100},
        {"id": "w1", "kind": "waste", "name": "间隔废边", "length_cm": 20},
        {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 100},
        {"id": "w2", "kind": "waste", "name": "尾废边", "length_cm": 20},
    ],
    "cones": [
        {"id": "c1", "label": "余纱筒1", "length_cm": 160},
        {"id": "c2", "label": "余纱筒2", "length_cm": 160},
    ],
}


class SegmentIn(BaseModel):
    id: Optional[str] = Field(default=None, description="段的业务编号，可省略；省略时服务端生成")
    kind: SegmentKind = Field(..., description="waste=废边，sample=试布")
    length_cm: StrictInt = Field(..., ge=1, le=1_000_000, description="段长（整厘米）")
    name: Optional[str] = Field(default=None, description="段名称，如“试布A1”“头道废边”")
    scrapped: bool = Field(
        default=False,
        description="该试布是否已是报废块（仅 sample 有意义）；报废试布内允许落接头",
    )


class ConeIn(BaseModel):
    id: Optional[str] = Field(default=None, description="筒的业务编号，可省略")
    length_cm: StrictInt = Field(..., ge=1, le=1_000_000, description="该筒余纱长度（整厘米）")
    label: Optional[str] = Field(default=None, description="筒标签/色号备注")


class OrderCreate(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": _ORDER_EXAMPLE})

    title: Optional[str] = Field(default=None, description="工单标题")
    required_blocks: StrictInt = Field(
        ..., ge=0, le=10_000, description="最低交样块数（未报废试布块）"
    )
    segments: list[SegmentIn] = Field(
        ..., min_length=1, max_length=500, description="试布与废边的排列（按经纱方向顺序）"
    )
    cones: list[ConeIn] = Field(
        ..., min_length=1, max_length=8, description="至多 8 筒同色余纱，数组顺序即给定筒序"
    )


class ReportIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"step_no": 1, "actual_cm": 140}})

    step_no: StrictInt = Field(..., ge=1, description="当前续绕单上的步骤号（从 1 开始）")
    actual_cm: StrictInt = Field(
        ..., ge=0, le=1_000_000, description="绕工凭步骤号报的实绕长度（整厘米）"
    )


class BreakIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"step_no": 1, "wound_cm": 60}})

    step_no: StrictInt = Field(..., ge=1, description="断纱时正在执行的步骤号")
    wound_cm: Optional[StrictInt] = Field(
        default=None, ge=0, description="本步骤断前已实绕长度；与 at_cm 二选一"
    )
    at_cm: Optional[StrictInt] = Field(
        default=None, ge=0, description="断口在经纱上的绝对坐标；与 wound_cm 二选一"
    )

    @model_validator(mode="after")
    def _check_location(self) -> "BreakIn":
        if (self.wound_cm is None) == (self.at_cm is None):
            raise ValueError("wound_cm 与 at_cm 必须且只能提供一个")
        return self


class RewindIn(BaseModel):
    note: Optional[str] = None


class ScrapIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"segment_id": "s1", "reason": "断纱报废"}})

    segment_id: Optional[str] = Field(
        default=None, description="要报废的试布段 id（业务 id 或服务端 uid）；缺省按当前游标定位"
    )
    at_cm: Optional[StrictInt] = Field(default=None, ge=0, description="报废块内坐标；缺省用当前游标")
    reason: Optional[str] = None


# ---------------------------------------------------------------------------
# 试洗对比（两种新洗法 vs 原洗法，同批试布对照）
# ---------------------------------------------------------------------------

WashRole = Literal["original", "new1", "new2"]

_WASH_ROUND_EXAMPLE = {
    "title": "两种新洗法对比-批次001",
    "original_method": "常规水洗 40℃",
    "new_method_1": "酵素洗 35℃",
    "new_method_2": "低温轻柔洗 25℃",
    "order_id": "ord_xxxxxxxxxxxx",
    "claims": [
        {"role": "original", "segment_id": "c1"},
        {"role": "new1", "segment_id": "c2"},
        {"role": "new2", "segment_id": "c3"},
    ],
}


class WashClaimSpec(BaseModel):
    """一块试布与一个洗法角色的对应。"""

    role: WashRole = Field(..., description="洗法角色：original=原洗法，new1/new2=两种新洗法")
    segment_id: str = Field(
        ..., min_length=1, max_length=100,
        description="完工工单内试布段的业务 id（segments[].id）或服务端 uid",
    )


class WashClaimsSelection(BaseModel):
    """建轮/换单时的三块领样选择；省略 claims 则由系统按段顺序自动挑前三块可领试布。"""

    claims: Optional[list[WashClaimSpec]] = Field(
        default=None, min_length=3, max_length=3,
        description="恰好三块：original/new1/new2 各一块且 segment_id 互不相同；"
        "缺省=系统自动分配该工单前三块未被占用的未报废试布",
    )

    @model_validator(mode="after")
    def _check_claims(self) -> "WashClaimsSelection":
        if self.claims is not None:
            roles = [c.role for c in self.claims]
            if sorted(roles) != ["new1", "new2", "original"]:
                raise ValueError("claims 必须恰好包含 original、new1、new2 三个角色各一块")
            seg_ids = [c.segment_id for c in self.claims]
            if len(set(seg_ids)) != len(seg_ids):
                raise ValueError("同一次领样的三块试布 segment_id 不能重复（不能占同一块）")
        return self


class WashRoundCreate(WashClaimsSelection):
    model_config = ConfigDict(json_schema_extra={"example": _WASH_ROUND_EXAMPLE})

    title: Optional[str] = Field(default=None, max_length=120, description="轮次标题，可省略")
    original_method: str = Field(..., min_length=1, max_length=60, description="原洗法名称（每轮填写）")
    new_method_1: str = Field(..., min_length=1, max_length=60, description="第一种新洗法名称")
    new_method_2: str = Field(..., min_length=1, max_length=60, description="第二种新洗法名称")
    order_id: str = Field(..., min_length=1, max_length=64, description="来源【完工工单】id")

    @model_validator(mode="after")
    def _strip_text(self) -> "WashRoundCreate":
        for fname in ("original_method", "new_method_1", "new_method_2"):
            value = getattr(self, fname).strip()
            if not value:
                raise ValueError("洗法名称不能为空白")
            setattr(self, fname, value)
        if self.title is not None:
            self.title = self.title.strip() or None
        return self


class WashStartIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"operator": "洗工-阿珍"}})

    operator: Optional[str] = Field(default=None, max_length=60, description="开洗登记人（可选，入事件流）")
    note: Optional[str] = Field(default=None, max_length=200, description="备注")


class WashMeasurementIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {"length_before_mm": 1000, "length_after_mm": 970, "operator": "量布-阿强",
                        "note": "平摊测量，取三次均值"}
        }
    )

    length_before_mm: StrictInt = Field(
        ..., ge=1, le=10_000_000, description="洗前长度（正整数毫米）"
    )
    length_after_mm: StrictInt = Field(
        ..., ge=1, le=10_000_000, description="洗后长度（正整数毫米）"
    )
    note: Optional[str] = Field(default=None, max_length=200, description="测量备注")
    operator: Optional[str] = Field(default=None, max_length=60, description="测量人（可选）")


class WashDamageIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"reason": "开洗前发现边角脱线破损", "operator": "洗工-阿珍"}}
    )

    reason: Optional[str] = Field(default=None, max_length=200, description="报损原因；报损即停用该领样号")
    operator: Optional[str] = Field(default=None, max_length=60, description="报损人（可选）")


class WashReplenishIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"role": "new2", "segment_id": "c4", "reason": "换一块同批试布补样"}}
    )

    role: WashRole = Field(..., description="待补的洗法角色（其当前领样号须已报损）")
    segment_id: Optional[str] = Field(
        default=None, min_length=1, max_length=100,
        description="从原工单换领的新试布段 id/uid；省略则自动挑原工单下一块可领试布",
    )
    reason: Optional[str] = Field(default=None, max_length=200, description="补样原因")
    operator: Optional[str] = Field(default=None, max_length=60, description="经办人（可选）")


class WashSwitchOrderIn(WashClaimsSelection):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "order_id": "ord_yyyyyyyyyyyy",
                "operator": "织坊主管",
                "note": "原工单样布混用，整轮换到另一张完工工单重做",
                "claims": [
                    {"role": "original", "segment_id": "c1"},
                    {"role": "new1", "segment_id": "c2"},
                    {"role": "new2", "segment_id": "c3"},
                ],
            }
        }
    )

    order_id: str = Field(..., min_length=1, max_length=64, description="换用的另一张【完工工单】id")
    operator: Optional[str] = Field(default=None, max_length=60, description="经办人（可选）")
    note: Optional[str] = Field(default=None, max_length=200, description="换单原因")
