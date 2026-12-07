"""试洗对比轮次服务层：同批试布三法对照的领取、开洗、实测、报损补样与换单。

业务规则（与需求逐条对应）
--------------------------
* 每轮登记「原洗法 + 两种新洗法」，只能从一张 **完工工单** 领三块未报废试布，
  每种洗法一块；三块必须来自同一工单。
* 领样是原子操作：三块中任意一块领不齐（不存在/已报废/被占/已消耗），整轮不建轮、
  不占任何样；``BEGIN IMMEDIATE`` 写事务 + 段级部分唯一索引保证并发领样不会占到同一块。
* 每个领样号（``WL-xxxxxx``）先登记开洗（held→washing），再报一次洗前/洗后长度
  （正整数毫米）；``wash_measurements.claim_id`` 唯一约束 + 先查后写保证每号只记一份，
  重复提交幂等返回 ``duplicate=True``。
* 报长度之前可报损：报损即把该领样号置 ``damaged`` 停用，对应试布永久不可再领；
  轮次该角色标 ``pending_replenish``（待补），其余领样号照常开洗/回报。
* 补样二选一：
  1. ``replenish`` 从**原工单**换一块新试布给同一角色，新领样号承接该洗法，
     其余两个领样号的实测原样沿用；旧报损号与实测（若有）仍可查。
  2. ``switch_order`` 换一张完工工单**整轮重做**：旧的当前领样号全部停用
     （damaged 的保持 damaged）；其中「完好且未开洗」（无 wash_started_at）的旧样
     释放可再领，已开洗/已实测/已报损的试布继续占位、不能再领；原领用与实测保留可查。
* 当三个角色的**当前有效领样**均已实测、且三块样布来自同一工单时，轮次置 completed，
  给出两种新洗法相对原洗法的缩水率差（百分点）：
  ``缩水率 = (洗前−洗后)/洗前×100%``，``Δpp = 新洗法缩水率 − 原洗法缩水率``。

所有记录只追加/状态流转留痕于 ``wash_events``，不物理删除。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from . import db
from .schemas import (
    WashDamageIn,
    WashMeasurementIn,
    WashReplenishIn,
    WashRoundCreate,
    WashStartIn,
    WashSwitchOrderIn,
)
from .service import ApiError, _json_dumps, now_iso, new_id

# ---------------------------------------------------------------------------
# 常量与小工具
# ---------------------------------------------------------------------------

ROLES: tuple[str, ...] = ("original", "new1", "new2")
ROLE_LABELS: dict[str, str] = {
    "original": "原洗法",
    "new1": "新洗法一",
    "new2": "新洗法二",
}
METHOD_COLUMN: dict[str, str] = {
    "original": "original_method",
    "new1": "new_method_1",
    "new2": "new_method_2",
}
STATUS_LABELS: dict[str, str] = {
    "held": "已领样·待开洗",
    "washing": "已登记开洗",
    "measured": "已报齐洗前洗后长度",
    "damaged": "报损·领样号停用",
    "disabled": "整轮换单·领样号停用",
}

# 这些状态的领样持续占用/消耗试布，阻止同一试布再次被领。
_BLOCKING_STATUSES = ("held", "washing", "measured", "damaged")


def add_wash_event(conn: sqlite3.Connection, round_id: str, etype: str, payload: dict) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM wash_events WHERE round_id=?",
        (round_id,),
    ).fetchone()
    seq = int(row["next_seq"])
    conn.execute(
        "INSERT INTO wash_events (round_id, seq, type, payload_json, created_at) VALUES (?,?,?,?,?)",
        (round_id, seq, etype, _json_dumps(payload), now_iso()),
    )
    return seq


def _r4(value: Decimal) -> float:
    """百分比/百分点展示统一保留 4 位小数（四舍五入）。"""
    return float(value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def shrinkage_pct(before_mm: int, after_mm: int) -> Decimal:
    return (Decimal(before_mm) - Decimal(after_mm)) * Decimal(100) / Decimal(before_mm)


# ---------------------------------------------------------------------------
# 读取 / 序列化
# ---------------------------------------------------------------------------


def _measurement_dict(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    return {
        "id": row["id"],
        "claim_id": row["claim_id"],
        "length_before_mm": row["length_before_mm"],
        "length_after_mm": row["length_after_mm"],
        "shrinkage_pct": round(float(row["shrinkage_pct"]), 4),
        "note": row["note"],
        "operator": row["operator"],
        "reported_at": row["reported_at"],
    }


def _claim_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    m = conn.execute(
        "SELECT * FROM wash_measurements WHERE claim_id=?", (row["id"],)
    ).fetchone()
    replaced_no = None
    if row["replaces_claim_id"] is not None:
        rr = conn.execute(
            "SELECT claim_no FROM wash_claims WHERE id=?", (row["replaces_claim_id"],)
        ).fetchone()
        replaced_no = rr["claim_no"] if rr else None
    order = conn.execute(
        "SELECT title, status FROM orders WHERE id=?", (row["order_id"],)
    ).fetchone()
    d = dict(row)
    d["is_current"] = bool(row["is_current"])
    d["role_label"] = ROLE_LABELS[row["role"]]
    d["status_label"] = STATUS_LABELS.get(row["status"], row["status"])
    d["segment_id"] = row["segment_client_id"]
    d["replaces_claim_no"] = replaced_no
    d["order_title"] = order["title"] if order else None
    d["order_status"] = order["status"] if order else None
    d["measurement"] = _measurement_dict(m)
    return d


def _event_dict(row: sqlite3.Row) -> dict:
    return {
        "seq": row["seq"],
        "type": row["type"],
        "payload": _json_loads(row["payload_json"]),
        "created_at": row["created_at"],
    }


def _json_loads(text: Optional[str]) -> Any:
    return json.loads(text) if text else None


def _round_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    claims = [
        _claim_dict(conn, r)
        for r in conn.execute(
            "SELECT * FROM wash_claims WHERE round_id=? ORDER BY id", (row["id"],)
        ).fetchall()
    ]
    current_by_role: dict[str, dict] = {}
    for c in claims:
        if c["is_current"]:
            current_by_role[c["role"]] = c

    events = [
        _event_dict(r)
        for r in conn.execute(
            "SELECT * FROM wash_events WHERE round_id=? ORDER BY seq", (row["id"],)
        ).fetchall()
    ]
    order = conn.execute("SELECT title, status FROM orders WHERE id=?", (row["order_id"],)).fetchone()

    roles: list[dict] = []
    pending_roles: list[str] = []
    for role in ROLES:
        c = current_by_role.get(role)
        if c is not None and c["status"] == "damaged":
            pending_roles.append(role)
        roles.append(
            {
                "role": role,
                "role_label": ROLE_LABELS[role],
                "method_name": row[METHOD_COLUMN[role]],
                "state": c["status"] if c else "missing",
                "state_label": STATUS_LABELS.get(c["status"], "") if c else "无领样",
                "pending_replacement": bool(c is not None and c["status"] == "damaged"),
                "claim_no": c["claim_no"] if c else None,
                "claim": c,
                "measurement": c["measurement"] if c else None,
            }
        )

    comparison = _json_loads(row["result_json"])
    phase = (
        "completed"
        if row["status"] == "completed"
        else ("pending_replenish" if pending_roles else "in_progress")
    )
    measured_current = sum(
        1 for role in ROLES if (c := current_by_role.get(role)) is not None and c["status"] == "measured"
    )
    return {
        "id": row["id"],
        "round_no": row["round_no"],
        "title": row["title"],
        "order_id": row["order_id"],
        "order_title": order["title"] if order else None,
        "order_status": order["status"] if order else None,
        "methods": {
            role: {
                "role": role,
                "role_label": ROLE_LABELS[role],
                "method_name": row[METHOD_COLUMN[role]],
            }
            for role in ROLES
        },
        "status": row["status"],
        "phase": phase,
        "pending_roles": pending_roles,
        "measured_roles": measured_current,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
        "roles": roles,
        "claims": claims,
        "events": events,
        "comparison": comparison,
        "comparison_ready": comparison is not None,
    }


def _round_summary(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    counts = conn.execute(
        "SELECT COUNT(*) c, "
        "SUM(CASE WHEN status='measured' THEN 1 ELSE 0 END) m, "
        "SUM(CASE WHEN status='damaged' THEN 1 ELSE 0 END) d, "
        "SUM(CASE WHEN is_current=1 THEN 1 ELSE 0 END) cur "
        "FROM wash_claims WHERE round_id=?",
        (row["id"],),
    ).fetchone()
    pending = [
        r["role"]
        for r in conn.execute(
            "SELECT role FROM wash_claims WHERE round_id=? AND is_current=1 AND status='damaged' "
            "ORDER BY role",
            (row["id"],),
        ).fetchall()
    ]
    order = conn.execute("SELECT title FROM orders WHERE id=?", (row["order_id"],)).fetchone()
    return {
        "id": row["id"],
        "round_no": row["round_no"],
        "title": row["title"],
        "order_id": row["order_id"],
        "order_title": order["title"] if order else None,
        "methods": {role: row[METHOD_COLUMN[role]] for role in ROLES},
        "status": row["status"],
        "phase": "completed" if row["status"] == "completed"
        else ("pending_replenish" if pending else "in_progress"),
        "pending_roles": pending,
        "claim_count": int(counts["c"]),
        "current_claim_count": int(counts["cur"] or 0),
        "measured_count": int(counts["m"] or 0),
        "damaged_count": int(counts["d"] or 0),
        "comparison_ready": bool(row["result_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


def list_rounds() -> list[dict]:
    conn = db.connect()
    try:
        rows = conn.execute("SELECT * FROM wash_rounds ORDER BY round_no DESC").fetchall()
        return [_round_summary(conn, r) for r in rows]
    finally:
        conn.close()


def get_round_safe(round_id: str) -> dict:
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM wash_rounds WHERE id=?", (round_id,)).fetchone()
        if row is None:
            raise ApiError(404, "WASH_ROUND_NOT_FOUND", f"试洗轮次 {round_id} 不存在")
        return _round_dict(conn, row)
    finally:
        conn.close()


def get_claim_safe(claim_no: str) -> dict:
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM wash_claims WHERE claim_no=?", (claim_no,)).fetchone()
        if row is None:
            raise ApiError(404, "WASH_CLAIM_NOT_FOUND", f"领样号 {claim_no} 不存在")
        rrow = conn.execute("SELECT * FROM wash_rounds WHERE id=?", (row["round_id"],)).fetchone()
        return {"claim": _claim_dict(conn, row), "round": _round_dict(conn, rrow)}  # type: ignore[arg-type]
    finally:
        conn.close()


def list_cloths(order_id: str) -> dict:
    conn = db.connect()
    try:
        order = conn.execute("SELECT id, title, status FROM orders WHERE id=?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "WASH_ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
        samples = conn.execute(
            "SELECT * FROM segments WHERE order_id=? AND kind='sample' ORDER BY ord", (order_id,)
        ).fetchall()
        items: list[dict] = []
        claimable = 0
        for s in samples:
            blocker = _blocking_claim(conn, s["uid"])
            history_rows = conn.execute(
                "SELECT claim_no, round_id, role, status, is_current, line_no, created_at "
                "FROM wash_claims WHERE segment_uid=? ORDER BY id",
                (s["uid"],),
            ).fetchall()
            can_claim = (not bool(s["scrapped"])) and blocker is None
            if can_claim:
                claimable += 1
            items.append(
                {
                    "segment_uid": s["uid"],
                    "segment_id": s["client_id"],
                    "name": s["name"],
                    "length_cm": s["length_cm"],
                    "start_cm": s["start_cm"],
                    "end_cm": s["end_cm"],
                    "scrapped": bool(s["scrapped"]),
                    "claimable": can_claim,
                    "blocked_by": (
                        {
                            "claim_no": blocker["claim_no"],
                            "round_id": blocker["round_id"],
                            "role": blocker["role"],
                            "status": blocker["status"],
                            "wash_started_at": blocker["wash_started_at"],
                        }
                        if blocker is not None
                        else None
                    ),
                    "claim_history": [
                        {
                            "claim_no": h["claim_no"],
                            "round_id": h["round_id"],
                            "role": h["role"],
                            "status": h["status"],
                            "is_current": bool(h["is_current"]),
                            "line_no": h["line_no"],
                            "created_at": h["created_at"],
                        }
                        for h in history_rows
                    ],
                }
            )
        return {
            "order_id": order["id"],
            "order_title": order["title"],
            "order_status": order["status"],
            "sample_total": len(items),
            "claimable_count": claimable,
            "samples": items,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 领取校验与落库辅助（调用方必须持有 BEGIN IMMEDIATE 写事务）
# ---------------------------------------------------------------------------


def _get_order(conn: sqlite3.Connection, order_id: str, *, require_completed: bool) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise ApiError(404, "WASH_ORDER_NOT_FOUND", f"工单 {order_id} 不存在")
    if require_completed and row["status"] != "completed":
        raise ApiError(
            409,
            "ORDER_NOT_COMPLETED",
            f"工单 {order_id} 当前状态为 {row['status']}；试洗只能从【完工工单】领试布，"
            "请先在续绕流程按步骤报齐实绕长度使工单完工",
            {"order_id": order_id, "status": row["status"]},
        )
    return row


def _blocking_claim(conn: sqlite3.Connection, segment_uid: str) -> Optional[sqlite3.Row]:
    """返回当前阻止该试布再次被领的领样（占用中/已消耗/报损，或换单后已下水的停用号）。"""
    return conn.execute(
        "SELECT * FROM wash_claims WHERE segment_uid=? AND ("
        "status IN ('held','washing','measured','damaged') "
        "OR (status='disabled' AND wash_started_at IS NOT NULL)) "
        "ORDER BY id DESC LIMIT 1",
        (segment_uid,),
    ).fetchone()


def _resolve_sample(conn: sqlite3.Connection, order_id: str, ref: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM segments WHERE order_id=? AND kind='sample' AND (uid=? OR client_id=?)",
        (order_id, ref, ref),
    ).fetchone()


def _cloth_status_for_error(conn: sqlite3.Connection, s: sqlite3.Row) -> dict:
    blocker = _blocking_claim(conn, s["uid"])
    return {
        "segment_id": s["client_id"],
        "segment_uid": s["uid"],
        "name": s["name"],
        "scrapped": bool(s["scrapped"]),
        "blocked_by_claim_no": blocker["claim_no"] if blocker is not None else None,
        "blocker_status": blocker["status"] if blocker is not None else None,
    }


def _plan_claims(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row,
    specs: Optional[list],
) -> list[tuple[str, sqlite3.Row]]:
    """把请求的三块领样解析成 (role, segment) 列表；任何一块不可领即抛错（整轮不占样）。"""
    samples = conn.execute(
        "SELECT * FROM segments WHERE order_id=? AND kind='sample' ORDER BY ord",
        (order_row["id"],),
    ).fetchall()

    if specs is None:
        picked: list[tuple[str, sqlite3.Row]] = []
        for s in samples:
            if s["scrapped"] or _blocking_claim(conn, s["uid"]) is not None:
                continue
            picked.append((ROLES[len(picked)], s))
            if len(picked) == 3:
                break
        if len(picked) < 3:
            available = [
                _cloth_status_for_error(conn, s)
                for s in samples
                if not s["scrapped"] and _blocking_claim(conn, s["uid"]) is None
            ]
            raise ApiError(
                409,
                "NOT_ENOUGH_AVAILABLE_SAMPLES",
                f"工单 {order_row['id']} 可领的未报废试布不足 3 块（当前可领 {len(available)} 块）；"
                "本轮不创建、不占用任何样布，请换工单或先处理/释放样布",
                {"needed": 3, "available": len(available), "available_cloths": available},
            )
        return picked

    if len(specs) != 3 or {sp.role for sp in specs} != set(ROLES):
        raise ApiError(422, "CLAIMS_ROLE_MISMATCH", "claims 必须恰好包含 original/new1/new2 各一块")

    seen: set[str] = set()
    picked = []
    for sp in specs:
        if sp.segment_id in seen:
            raise ApiError(
                422,
                "DUPLICATE_CLAIM_SEGMENT",
                f"三块领样中试布 {sp.segment_id} 重复：一轮三种洗法必须各用一块不同试布",
            )
        seen.add(sp.segment_id)
        seg = _resolve_sample(conn, order_row["id"], sp.segment_id)
        if seg is None:
            raise ApiError(
                404,
                "SAMPLE_NOT_FOUND",
                f"工单 {order_row['id']} 中找不到试布段 {sp.segment_id}（须为该工单 kind=sample 的段业务 id 或 uid）",
                {"order_id": order_row["id"], "segment_id": sp.segment_id},
            )
        if seg["scrapped"]:
            raise ApiError(
                409,
                "SAMPLE_SCRAPPED",
                f"试布 {seg['client_id'] or seg['uid']} 已在续绕流程中报废，不能领取用于试洗",
                {"segment_id": sp.segment_id},
            )
        blocker = _blocking_claim(conn, seg["uid"])
        if blocker is not None:
            raise ApiError(
                409,
                "SAMPLE_ALREADY_CLAIMED",
                f"试布 {seg['client_id'] or seg['uid']} 已被领样号 {blocker['claim_no']} "
                f"（轮次 {blocker['round_id']}，状态 {STATUS_LABELS.get(blocker['status'], blocker['status'])}）"
                "占用或已消耗，不能同时领取同一块",
                {
                    "segment_id": sp.segment_id,
                    "blocking_claim_no": blocker["claim_no"],
                    "blocking_round_id": blocker["round_id"],
                    "status": blocker["status"],
                },
            )
        picked.append((sp.role, seg))
    return picked


def _insert_claim(
    conn: sqlite3.Connection,
    *,
    round_id: str,
    role: str,
    method_name: str,
    order_row: sqlite3.Row,
    seg: sqlite3.Row,
    line_no: int,
    replaces_claim_id: Optional[int],
    now: str,
) -> tuple[int, str]:
    """插入一条 held 领样，返回 (claim 自增 id, 人类可读领样号 WL-000001)。"""
    tmp_no = f"TMP-{uuid.uuid4().hex[:12]}"  # 避免同事务内 claim_no 唯一占位冲突
    cur = conn.execute(
        "INSERT INTO wash_claims (claim_no, round_id, role, method_name, order_id, segment_uid, "
        "segment_client_id, segment_name, segment_length_cm, line_no, replaces_claim_id, is_current, "
        "status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,1,'held',?,?)",
        (
            tmp_no, round_id, role, method_name, order_row["id"], seg["uid"],
            seg["client_id"], seg["name"], seg["length_cm"], line_no, replaces_claim_id, now, now,
        ),
    )
    claim_id = int(cur.lastrowid)
    claim_no = f"WL-{claim_id:06d}"
    conn.execute("UPDATE wash_claims SET claim_no=? WHERE id=?", (claim_no, claim_id))
    return claim_id, claim_no


def _tx_begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _commit_or_raise(conn: sqlite3.Connection) -> None:
    try:
        conn.commit()
    except sqlite3.IntegrityError as exc:  # 并发下唯一索引兜底
        conn.rollback()
        raise ApiError(
            409,
            "SAMPLE_ALREADY_CLAIMED",
            "并发领样冲突：同一块试布已被另一轮次抢先领取，请刷新可领布列表后重试",
            {"sqlite_error": str(exc)},
        ) from exc


# ---------------------------------------------------------------------------
# 建轮 + 原子领三块
# ---------------------------------------------------------------------------


def create_round(payload: WashRoundCreate) -> dict:
    conn = db.connect()
    rid = new_id("wr")
    try:
        _tx_begin(conn)
        try:
            order = _get_order(conn, payload.order_id, require_completed=True)
            now = now_iso()
            picks = _plan_claims(conn, order, payload.claims)

            round_no = int(
                conn.execute("SELECT COALESCE(MAX(round_no), 0) + 1 n FROM wash_rounds").fetchone()["n"]
            )
            conn.execute(
                "INSERT INTO wash_rounds (id, round_no, title, order_id, original_method, new_method_1, "
                "new_method_2, status, result_json, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?, 'active', NULL, ?,?)",
                (
                    rid, round_no, payload.title, order["id"],
                    payload.original_method, payload.new_method_1, payload.new_method_2, now, now,
                ),
            )

            claim_infos = []
            for role, seg in picks:
                _, claim_no = _insert_claim(
                    conn,
                    round_id=rid,
                    role=role,
                    method_name=getattr(payload, METHOD_COLUMN[role]),
                    order_row=order,
                    seg=seg,
                    line_no=1,
                    replaces_claim_id=None,
                    now=now,
                )
                claim_infos.append(
                    {
                        "role": role,
                        "role_label": ROLE_LABELS[role],
                        "claim_no": claim_no,
                        "segment_id": seg["client_id"] or seg["uid"],
                        "segment_name": seg["name"],
                    }
                )

            add_wash_event(
                conn,
                rid,
                "round_created",
                {
                    "round_no": round_no,
                    "order_id": order["id"],
                    "title": payload.title,
                    "methods": {
                        "original": payload.original_method,
                        "new1": payload.new_method_1,
                        "new2": payload.new_method_2,
                    },
                    "claims": claim_infos,
                    "allocation": "explicit" if payload.claims is not None else "auto",
                },
            )
            _commit_or_raise(conn)
        except ApiError:
            conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ApiError(
                409,
                "SAMPLE_ALREADY_CLAIMED",
                "领样落库时发生唯一约束冲突：同一块试布不能被两个有效领样同时占用",
                {"sqlite_error": str(exc)},
            ) from exc

        row = conn.execute("SELECT * FROM wash_rounds WHERE id=?", (rid,)).fetchone()
        return _round_dict(conn, row)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 开洗登记（幂等）
# ---------------------------------------------------------------------------


def _load_round(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM wash_rounds WHERE id=?", (round_id,)).fetchone()
    if row is None:
        raise ApiError(404, "WASH_ROUND_NOT_FOUND", f"试洗轮次 {round_id} 不存在")
    return row


def _load_claim(
    conn: sqlite3.Connection, claim_no: str, round_id: Optional[str] = None
) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM wash_claims WHERE claim_no=?", (claim_no,)).fetchone()
    if row is None:
        raise ApiError(404, "WASH_CLAIM_NOT_FOUND", f"领样号 {claim_no} 不存在")
    if round_id is not None and row["round_id"] != round_id:
        raise ApiError(
            404,
            "WASH_CLAIM_NOT_IN_ROUND",
            f"领样号 {claim_no} 不属于试洗轮次 {round_id}",
            {"claim_round_id": row["round_id"]},
        )
    return row


def start_claim(claim_no: str, body: Optional[WashStartIn] = None, round_id: Optional[str] = None) -> dict:
    operator = body.operator if body else None
    note = body.note if body else None
    conn = db.connect()
    try:
        with conn:
            claim = _load_claim(conn, claim_no, round_id)
            rid = claim["round_id"]
            rrow = _load_round(conn, rid)
            if rrow["status"] == "completed":
                raise ApiError(409, "WASH_ROUND_COMPLETED", "该轮试洗已完成并给出对比结果，不能再登记开洗")
            if claim["status"] == "damaged":
                raise ApiError(
                    409, "CLAIM_DAMAGED",
                    f"领样号 {claim_no} 已报损停用，不能开洗；请通过补样换一块或整轮换单重做",
                )
            if claim["status"] == "disabled":
                raise ApiError(
                    409, "CLAIM_DISABLED",
                    f"领样号 {claim_no} 已随整轮换单停用，不能再登记开洗；原记录仍可查询",
                )

            now = now_iso()
            duplicate = claim["status"] != "held"  # washing/measured 重复开洗登记幂等
            if claim["status"] == "held":
                conn.execute(
                    "UPDATE wash_claims SET status='washing', wash_started_at=?, updated_at=? WHERE id=?",
                    (now, now, claim["id"]),
                )
                conn.execute("UPDATE wash_rounds SET updated_at=? WHERE id=?", (now, rid))
                add_wash_event(
                    conn, rid, "wash_started",
                    {"claim_no": claim_no, "role": claim["role"],
                     "segment_id": claim["segment_client_id"], "operator": operator, "note": note},
                )
            fresh = conn.execute("SELECT * FROM wash_claims WHERE id=?", (claim["id"],)).fetchone()
            rfresh = _load_round(conn, rid)
            return {
                "duplicate": duplicate,
                "message": "开洗已登记" if not duplicate else "该领样号此前已登记开洗（幂等返回）",
                "claim": _claim_dict(conn, fresh),
                "round": _round_dict(conn, rfresh),
            }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 报洗前/洗后长度（每号一份，幂等）
# ---------------------------------------------------------------------------


def compute_comparison(conn: sqlite3.Connection, round_row: sqlite3.Row) -> Optional[dict]:
    """三角色当前有效领样均实测且样布同单时，计算缩水率差；否则 None。"""
    current = {
        r["role"]: r
        for r in conn.execute(
            "SELECT * FROM wash_claims WHERE round_id=? AND is_current=1", (round_row["id"],)
        ).fetchall()
    }
    exact_rates: dict[str, Decimal] = {}
    methods: dict[str, dict] = {}
    order_ids: set[str] = set()
    for role in ROLES:
        c = current.get(role)
        if c is None or c["status"] != "measured":
            return None
        m = conn.execute(
            "SELECT * FROM wash_measurements WHERE claim_id=?", (c["id"],)
        ).fetchone()
        if m is None:
            return None
        rate = shrinkage_pct(m["length_before_mm"], m["length_after_mm"])
        exact_rates[role] = rate
        order_ids.add(c["order_id"])
        methods[role] = {
            "role": role,
            "role_label": ROLE_LABELS[role],
            "method_name": round_row[METHOD_COLUMN[role]],
            "claim_no": c["claim_no"],
            "segment_uid": c["segment_uid"],
            "segment_id": c["segment_client_id"],
            "segment_name": c["segment_name"],
            "order_id": c["order_id"],
            "length_before_mm": m["length_before_mm"],
            "length_after_mm": m["length_after_mm"],
            "shrinkage_pct": _r4(rate),
            "shrinkage_pct_exact": str(rate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
        }
    if len(order_ids) != 1 or next(iter(order_ids)) != round_row["order_id"]:
        # 规则要求三块样布来自同一工单；跨单（异常数据）不出对比。
        return None

    def delta(new_role: str) -> dict:
        d = exact_rates[new_role] - exact_rates["original"]
        return {
            "new_role": new_role,
            "new_role_label": ROLE_LABELS[new_role],
            "new_method_name": round_row[METHOD_COLUMN[new_role]],
            "original_method_name": round_row["original_method"],
            "delta_pp": _r4(d),
            "delta_pp_exact": str(d.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
            "sign_meaning": (
                "Δpp = 新洗法缩水率 − 原洗法缩水率（百分点）；"
                "正值=新洗法缩水更多，负值=新洗法缩水更少（尺寸保持更好）"
            ),
        }

    return {
        "metric": "shrinkage_rate_difference_percentage_points",
        "formula": (
            "缩水率% = (洗前长度_mm − 洗后长度_mm) / 洗前长度_mm × 100；"
            "缩水率差(百分点) = 新洗法缩水率 − 原洗法缩水率"
        ),
        "same_order": True,
        "samples_from_same_order": True,
        "order_id": round_row["order_id"],
        "methods": methods,
        "differences_pp": {
            "new1_vs_original": delta("new1"),
            "new2_vs_original": delta("new2"),
        },
    }


def submit_measurement(
    claim_no: str, body: WashMeasurementIn, round_id: Optional[str] = None
) -> dict:
    conn = db.connect()
    try:
        with conn:
            claim = _load_claim(conn, claim_no, round_id)
            rid = claim["round_id"]
            round_row = _load_round(conn, rid)

            existing = conn.execute(
                "SELECT * FROM wash_measurements WHERE claim_id=?", (claim["id"],)
            ).fetchone()
            if existing is not None:
                rfresh = _load_round(conn, rid)
                return {
                    "duplicate": True,
                    "message": "该领样号已记录过洗前/洗后长度，每号只记一份，返回原记录",
                    "measurement": _measurement_dict(existing),
                    "claim": _claim_dict(conn, claim),
                    "round": _round_dict(conn, rfresh),
                    "comparison": _json_loads(rfresh["result_json"]),
                    "completed": rfresh["status"] == "completed",
                }

            if round_row["status"] == "completed":
                raise ApiError(409, "WASH_ROUND_COMPLETED", "该轮试洗已完成，不能再补报长度")
            if claim["status"] == "damaged":
                raise ApiError(409, "CLAIM_DAMAGED", f"领样号 {claim_no} 已报损停用，不能报长度")
            if claim["status"] == "disabled":
                raise ApiError(409, "CLAIM_DISABLED", f"领样号 {claim_no} 已随整轮换单停用，不能报长度")
            if claim["status"] != "washing":
                raise ApiError(
                    409,
                    "CLAIM_NOT_STARTED",
                    f"领样号 {claim_no} 尚未登记开洗；请先调用开洗登记，再报洗前与洗后长度（正整数毫米）",
                )

            now = now_iso()
            rate = shrinkage_pct(body.length_before_mm, body.length_after_mm)
            cur = conn.execute(
                "INSERT INTO wash_measurements "
                "(claim_id, length_before_mm, length_after_mm, shrinkage_pct, note, operator, reported_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    claim["id"], body.length_before_mm, body.length_after_mm,
                    float(rate), body.note, body.operator, now,
                ),
            )
            conn.execute(
                "UPDATE wash_claims SET status='measured', updated_at=? WHERE id=?",
                (now, claim["id"]),
            )
            add_wash_event(
                conn, rid, "measurement_reported",
                {
                    "claim_no": claim_no,
                    "role": claim["role"],
                    "segment_id": claim["segment_client_id"],
                    "length_before_mm": body.length_before_mm,
                    "length_after_mm": body.length_after_mm,
                    "shrinkage_pct": _r4(rate),
                    "note": body.note,
                    "operator": body.operator,
                    "measurement_id": int(cur.lastrowid),
                },
            )

            fresh_round = _load_round(conn, rid)
            comparison = compute_comparison(conn, fresh_round)
            completed = False
            if comparison is not None:
                conn.execute(
                    "UPDATE wash_rounds SET status='completed', result_json=?, completed_at=?, updated_at=? "
                    "WHERE id=?",
                    (_json_dumps(comparison), now, now, rid),
                )
                add_wash_event(
                    conn, rid, "round_completed",
                    {"comparison": comparison, "trigger_claim_no": claim_no},
                )
                completed = True
            else:
                conn.execute("UPDATE wash_rounds SET updated_at=? WHERE id=?", (now, rid))
                pending = [
                    r["role"]
                    for r in conn.execute(
                        "SELECT role FROM wash_claims WHERE round_id=? AND is_current=1 AND status='damaged'",
                        (rid,),
                    ).fetchall()
                ]
                add_wash_event(
                    conn, rid, "measurement_progress",
                    {"claim_no": claim_no, "measured_role": claim["role"],
                     "pending_replenish_roles": pending},
                )

            final_round = _load_round(conn, rid)
            fresh_claim = conn.execute(
                "SELECT * FROM wash_claims WHERE id=?", (claim["id"],)
            ).fetchone()
            return {
                "duplicate": False,
                "message": "实测长度已登记" + ("，本轮三法齐全且同单，已生成缩水率差对比" if completed else ""),
                "measurement": _measurement_dict(
                    conn.execute(
                        "SELECT * FROM wash_measurements WHERE claim_id=?", (claim["id"],)
                    ).fetchone()
                ),
                "claim": _claim_dict(conn, fresh_claim),
                "round": _round_dict(conn, final_round),
                "comparison": comparison,
                "completed": completed,
            }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 报损（回报长度之前；报损即停用领样号）
# ---------------------------------------------------------------------------


def report_damage(
    claim_no: str, body: Optional[WashDamageIn] = None, round_id: Optional[str] = None
) -> dict:
    reason = body.reason if body else None
    operator = body.operator if body else None
    conn = db.connect()
    try:
        with conn:
            claim = _load_claim(conn, claim_no, round_id)
            rid = claim["round_id"]
            round_row = _load_round(conn, rid)

            measurement = conn.execute(
                "SELECT id FROM wash_measurements WHERE claim_id=?", (claim["id"],)
            ).fetchone()
            if measurement is not None:
                raise ApiError(
                    409,
                    "DAMAGE_AFTER_MEASUREMENT",
                    f"领样号 {claim_no} 已报齐洗前/洗后长度（每号只记一份），不能再报损；"
                    "如对实测有异议请在事件/备注中说明",
                )
            if claim["status"] == "disabled":
                raise ApiError(409, "CLAIM_DISABLED", f"领样号 {claim_no} 已随整轮换单停用")

            now = now_iso()
            if claim["status"] == "damaged":
                duplicate = True
            else:
                if round_row["status"] == "completed":
                    raise ApiError(409, "WASH_ROUND_COMPLETED", "该轮试洗已完成")
                duplicate = False
                conn.execute(
                    "UPDATE wash_claims SET status='damaged', damage_reason=?, damaged_at=?, updated_at=? "
                    "WHERE id=?",
                    (reason, now, now, claim["id"]),
                )
                conn.execute("UPDATE wash_rounds SET updated_at=? WHERE id=?", (now, rid))
                add_wash_event(
                    conn, rid, "claim_damaged",
                    {
                        "claim_no": claim_no,
                        "role": claim["role"],
                        "segment_id": claim["segment_client_id"],
                        "reason": reason,
                        "operator": operator,
                        "next_action": "replenish_same_order_or_switch_order",
                    },
                )

            fresh = conn.execute("SELECT * FROM wash_claims WHERE id=?", (claim["id"],)).fetchone()
            rfresh = _load_round(conn, rid)
            return {
                "duplicate": duplicate,
                "message": "领样号已报损停用，该洗法标记为待补样" if not duplicate else "该领样号此前已报损（幂等返回）",
                "claim": _claim_dict(conn, fresh),
                "round": _round_dict(conn, rfresh),
            }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 补样路径一：原工单换一块，沿用其余实测
# ---------------------------------------------------------------------------


def replenish(round_id: str, body: WashReplenishIn) -> dict:
    conn = db.connect()
    try:
        _tx_begin(conn)
        try:
            rrow = _load_round(conn, round_id)
            if rrow["status"] == "completed":
                raise ApiError(409, "WASH_ROUND_COMPLETED", "轮次已完成对比，不能再补样")

            old = conn.execute(
                "SELECT * FROM wash_claims WHERE round_id=? AND role=? AND is_current=1",
                (round_id, body.role),
            ).fetchone()
            if old is None:
                raise ApiError(404, "WASH_CLAIM_NOT_FOUND", f"轮次 {round_id} 中没有角色 {body.role} 的当前领样")
            if old["status"] != "damaged":
                raise ApiError(
                    409,
                    "ROLE_NOT_PENDING_REPLACEMENT",
                    f"{ROLE_LABELS[body.role]}（{rrow[METHOD_COLUMN[body.role]]}）当前领样号 "
                    f"{old['claim_no']} 状态为「{STATUS_LABELS.get(old['status'], old['status'])}」，"
                    "只有已报损停用的领样号才需要补样",
                    {"claim_no": old["claim_no"], "status": old["status"], "role": body.role},
                )

            order = conn.execute("SELECT * FROM orders WHERE id=?", (rrow["order_id"],)).fetchone()
            if body.segment_id:
                seg = _resolve_sample(conn, rrow["order_id"], body.segment_id)
                if seg is None:
                    raise ApiError(
                        404, "SAMPLE_NOT_FOUND",
                        f"原工单 {rrow['order_id']} 中找不到试布段 {body.segment_id}",
                    )
                if seg["scrapped"]:
                    raise ApiError(409, "SAMPLE_SCRAPPED", f"试布 {body.segment_id} 已报废，不能补领")
                blocker = _blocking_claim(conn, seg["uid"])
                if blocker is not None:
                    raise ApiError(
                        409, "SAMPLE_ALREADY_CLAIMED",
                        f"补样试布 {seg['client_id'] or seg['uid']} 已被领样号 {blocker['claim_no']} 占用/消耗；"
                        "补样必须换一块未被占用的试布（不能换回已报损的同一块）",
                        {"blocking_claim_no": blocker["claim_no"], "status": blocker["status"]},
                    )
            else:
                seg = next(
                    (
                        s
                        for s in conn.execute(
                            "SELECT * FROM segments WHERE order_id=? AND kind='sample' ORDER BY ord",
                            (rrow["order_id"],),
                        ).fetchall()
                        if not s["scrapped"] and _blocking_claim(conn, s["uid"]) is None
                    ),
                    None,
                )
                if seg is None:
                    raise ApiError(
                        409,
                        "NOT_ENOUGH_AVAILABLE_SAMPLES",
                        f"原工单 {rrow['order_id']} 已没有可补领的未报废试布；请改用「整轮换单」换一张完工工单重做",
                        {"needed": 1, "available": 0},
                    )

            now = now_iso()
            conn.execute(
                "UPDATE wash_claims SET is_current=0, updated_at=? WHERE id=?", (now, old["id"])
            )
            new_id, new_no = _insert_claim(
                conn,
                round_id=round_id,
                role=body.role,
                method_name=rrow[METHOD_COLUMN[body.role]],
                order_row=order,
                seg=seg,
                line_no=old["line_no"],  # 同单补样沿用同一领取批次
                replaces_claim_id=old["id"],
                now=now,
            )
            add_wash_event(
                conn, round_id, "sample_replaced",
                {
                    "mode": "same_order_swap",
                    "role": body.role,
                    "old_claim_no": old["claim_no"],
                    "old_segment_id": old["segment_client_id"],
                    "new_claim_no": new_no,
                    "new_claim_id": new_id,
                    "new_segment_id": seg["client_id"] or seg["uid"],
                    "new_segment_name": seg["name"],
                    "reason": body.reason,
                    "operator": body.operator,
                    "kept_other_measurements": True,
                },
            )
            conn.execute("UPDATE wash_rounds SET updated_at=? WHERE id=?", (now, round_id))
            _commit_or_raise(conn)
        except ApiError:
            conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ApiError(409, "SAMPLE_ALREADY_CLAIMED", "补样并发冲突：该试布刚被其他轮次领走",
                           {"sqlite_error": str(exc)}) from exc

        fresh = conn.execute("SELECT * FROM wash_claims WHERE claim_no=?", (new_no,)).fetchone()
        rfresh = _load_round(conn, round_id)
        return {
            "replaced_claim_no": old["claim_no"],
            "replacement": _claim_dict(conn, fresh),
            "round": _round_dict(conn, rfresh),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 补样路径二：换一张完工工单，整轮重做
# ---------------------------------------------------------------------------


def switch_order(round_id: str, body: WashSwitchOrderIn) -> dict:
    conn = db.connect()
    try:
        _tx_begin(conn)
        try:
            rrow = _load_round(conn, round_id)
            if rrow["status"] == "completed":
                raise ApiError(409, "WASH_ROUND_COMPLETED", "轮次已完成对比；如需在别的工单重做请新建一轮")
            new_order = _get_order(conn, body.order_id, require_completed=True)
            if new_order["id"] == rrow["order_id"]:
                raise ApiError(
                    409,
                    "SWITCH_SAME_ORDER",
                    "整轮换单必须选择另一张完工工单；若只是某块试布报损，请用同单补样 /replenish",
                    {"order_id": new_order["id"]},
                )
            # 先在新单上把三块样布校验/锁定规划好：领不齐则旧轮原样不动。
            picks = _plan_claims(conn, new_order, body.claims)

            now = now_iso()
            old_current = conn.execute(
                "SELECT * FROM wash_claims WHERE round_id=? AND is_current=1 ORDER BY id",
                (round_id,),
            ).fetchall()
            disabled_nos: list[str] = []
            damaged_nos: list[str] = []
            released_nos: list[str] = []
            for c in old_current:
                if c["status"] == "damaged":
                    # 报损号本就停用，仅摘下“当前”标记，状态与报损记录保留。
                    conn.execute(
                        "UPDATE wash_claims SET is_current=0, updated_at=? WHERE id=?",
                        (now, c["id"]),
                    )
                    damaged_nos.append(c["claim_no"])
                    continue
                conn.execute(
                    "UPDATE wash_claims SET status='disabled', is_current=0, "
                    "disabled_reason='switched_order', disabled_at=?, updated_at=? WHERE id=?",
                    (now, now, c["id"]),
                )
                disabled_nos.append(c["claim_no"])
                if c["wash_started_at"] is None:
                    # 完好且未开洗：旧样释放，可被（本坊其他轮次或后续）再领。
                    released_nos.append(c["claim_no"])

            new_line = int(
                conn.execute(
                    "SELECT COALESCE(MAX(line_no), 0) + 1 m FROM wash_claims WHERE round_id=?",
                    (round_id,),
                ).fetchone()["m"]
            )
            new_infos = []
            for role, seg in picks:
                _, new_no = _insert_claim(
                    conn,
                    round_id=round_id,
                    role=role,
                    method_name=rrow[METHOD_COLUMN[role]],
                    order_row=new_order,
                    seg=seg,
                    line_no=new_line,
                    replaces_claim_id=None,
                    now=now,
                )
                new_infos.append(
                    {
                        "role": role,
                        "role_label": ROLE_LABELS[role],
                        "claim_no": new_no,
                        "segment_id": seg["client_id"] or seg["uid"],
                        "segment_name": seg["name"],
                    }
                )

            conn.execute(
                "UPDATE wash_rounds SET order_id=?, updated_at=? WHERE id=?",
                (new_order["id"], now, round_id),
            )
            add_wash_event(
                conn, round_id, "order_switched",
                {
                    "mode": "switch_order_full_redraw",
                    "from_order_id": rrow["order_id"],
                    "to_order_id": new_order["id"],
                    "operator": body.operator,
                    "note": body.note,
                    "disabled_claim_nos": disabled_nos,
                    "damaged_claim_nos": damaged_nos,
                    "released_unwashed_claim_nos": released_nos,
                    "new_line_no": new_line,
                    "new_claims": new_infos,
                    "old_records_retained": True,
                },
            )
            _commit_or_raise(conn)
        except ApiError:
            conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ApiError(409, "SAMPLE_ALREADY_CLAIMED", "换单领样并发冲突：新工单中同一块试布被抢先领取",
                           {"sqlite_error": str(exc)}) from exc

        rfresh = _load_round(conn, round_id)
        return {
            "switched": True,
            "from_order_id": rrow["order_id"],
            "order_id": rfresh["order_id"],
            "disabled_claim_nos": disabled_nos,
            "damaged_claim_nos": damaged_nos,
            "released_unwashed_claim_nos": released_nos,
            "new_claims": new_infos,
            "round": _round_dict(conn, rfresh),
        }
    finally:
        conn.close()
