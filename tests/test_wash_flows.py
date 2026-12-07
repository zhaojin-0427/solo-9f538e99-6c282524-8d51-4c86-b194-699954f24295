"""试洗对比 API 端到端测试：

覆盖：
* 建轮原子领三块（显式指定 / 自动分配）、工单必须完工、领不齐整轮不占样；
* 并发领样同一块只可能一个成功（线程 + 真实 SQLite 写事务 + 唯一索引）；
* 凭领样号开洗 → 报毫米长度（每号一份、重报幂等、未开洗拒报、入参严格校验）；
* 报损即停用、待补标记、其余号照常回报；
* 同单换块补样并沿用其余实测，旧报损号与记录可查；
* 整轮换单停用旧号、完好未开洗旧样释放可再领、已开洗/实测/报损布不可再领；
* 三法齐全同单时缩水率差（百分点）精确结果；
* 新 app 实例（模拟重启）读到试洗数据；OpenAPI / docs 契约。
"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app import wash
from app.main import create_app
from app.schemas import WashClaimSpec, WashRoundCreate
from app.service import ApiError

from .conftest import base_payload

ROLES = ("original", "new1", "new2")

# 5 块试布 + 6 条 30cm 废边；筒长按废边端点配平，首版排程恰为 5 个干净步骤，
# 逐步骤报计划量即可让工单 completed（见 scripts/smoke_live.py 同一布局）。
WASH_ORDER_PAYLOAD = {
    "title": "试洗对照完工批次",
    "required_blocks": 3,
    "segments": [
        {"id": "w0", "kind": "waste", "name": "废边0", "length_cm": 30},
        {"id": "c1", "kind": "sample", "name": "试布一", "length_cm": 100},
        {"id": "w1", "kind": "waste", "name": "废边1", "length_cm": 30},
        {"id": "c2", "kind": "sample", "name": "试布二", "length_cm": 100},
        {"id": "w2", "kind": "waste", "name": "废边2", "length_cm": 30},
        {"id": "c3", "kind": "sample", "name": "试布三", "length_cm": 100},
        {"id": "w3", "kind": "waste", "name": "废边3", "length_cm": 30},
        {"id": "c4", "kind": "sample", "name": "试布四", "length_cm": 100},
        {"id": "w4", "kind": "waste", "name": "废边4", "length_cm": 30},
        {"id": "c5", "kind": "sample", "name": "试布五", "length_cm": 100},
        {"id": "w5", "kind": "waste", "name": "废边5", "length_cm": 30},
    ],
    "cones": [
        {"id": "k1", "length_cm": 160},
        {"id": "k2", "length_cm": 130},
        {"id": "k3", "length_cm": 130},
        {"id": "k4", "length_cm": 130},
        {"id": "k5", "length_cm": 130},
    ],
}


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def complete_wash_order(client: TestClient, payload: dict | None = None) -> dict:
    """建一张含 5 块试布的工单并按当前续绕单逐步骤报足，返回 completed 工单详情。"""
    body = deepcopy(payload or WASH_ORDER_PAYLOAD)
    r = client.post("/api/orders", json=body)
    assert r.status_code == 201, r.text
    order = r.json()
    assert order["status"] == "in_progress", f"夹具工单首版应可排程: {order.get('gap')}"
    for st in order["current_sheet"]["steps"]:
        rr = client.post(
            f"/api/orders/{order['id']}/reports",
            json={"step_no": st["step_no"], "actual_cm": st["planned_cm"]},
        )
        assert rr.status_code == 200, rr.text
    final = client.get(f"/api/orders/{order['id']}").json()
    assert final["status"] == "completed", f"夹具工单应完工: {final.get('gap')}"
    return final


def make_round(
    client: TestClient,
    order_id: str,
    *,
    segments: tuple[str, ...] = ("c1", "c2", "c3"),
    methods: tuple[str, str, str] = ("常规水洗40℃", "酵素洗35℃", "低温轻柔25℃"),
    claims: list[dict] | None = None,
    title: str = "试洗对比轮",
) -> "httpx.Response":  # noqa: F821
    body = {
        "title": title,
        "original_method": methods[0],
        "new_method_1": methods[1],
        "new_method_2": methods[2],
        "order_id": order_id,
        "claims": claims
        if claims is not None
        else [{"role": role, "segment_id": seg} for role, seg in zip(ROLES, segments)],
    }
    return client.post("/api/wash/rounds", json=body)


def claim_nos_by_role(round_detail: dict) -> dict[str, str]:
    return {role: item["claim_no"] for role, item in zip(ROLES, round_detail["roles"])}


def start_and_measure(
    client: TestClient,
    claim_no: str,
    before_mm: int,
    after_mm: int,
    *,
    start_body: dict | None = None,
    measure_body: dict | None = None,
) -> dict:
    rs = client.post(f"/api/wash/claims/{claim_no}/start", json=start_body or {"operator": "洗工"})
    assert rs.status_code == 200, rs.text
    rm = client.post(
        f"/api/wash/claims/{claim_no}/measurements",
        json={"length_before_mm": before_mm, "length_after_mm": after_mm, **(measure_body or {})},
    )
    assert rm.status_code == 200, rm.text
    return rm.json()


def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(dbmod.DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# 文档与契约
# ---------------------------------------------------------------------------


def test_wash_routes_in_openapi_and_docs(client: TestClient):
    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"])
    for p in [
        "/api/wash/rounds",
        "/api/wash/rounds/{round_id}",
        "/api/wash/rounds/{round_id}/replenish",
        "/api/wash/rounds/{round_id}/switch-order",
        "/api/wash/orders/{order_id}/cloths",
        "/api/wash/claims/{claim_no}",
        "/api/wash/claims/{claim_no}/start",
        "/api/wash/claims/{claim_no}/measurements",
        "/api/wash/claims/{claim_no}/damage",
    ]:
        assert p in paths, f"缺少试洗路由 {p}"
    tag_names = {t["name"] for t in spec["tags"]}
    assert "试洗对比" in tag_names
    docs = client.get("/docs")
    assert docs.status_code == 200 and "swagger" in docs.text.lower()
    root = client.get("/")
    assert root.status_code == 200 and "试洗对比" in root.text


# ---------------------------------------------------------------------------
# 建轮：完工工单、原子性、自动分配、校验
# ---------------------------------------------------------------------------


def test_round_requires_completed_order_and_existing_order(client: TestClient):
    r = make_round(client, "ord_not_exist")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "WASH_ORDER_NOT_FOUND"

    # 未完工工单（标准 2 试布排列，只建单不报数）
    draft = client.post("/api/orders", json=base_payload())
    assert draft.status_code == 201
    r2 = make_round(client, draft.json()["id"])
    assert r2.status_code == 409
    err = r2.json()["error"]
    assert err["code"] == "ORDER_NOT_COMPLETED" and err["details"]["status"] == "in_progress"


def test_auto_allocation_picks_first_three_available_samples(client: TestClient):
    order = complete_wash_order(client, WASH_ORDER_PAYLOAD)
    r = client.post(
        "/api/wash/rounds",
        json={"original_method": "O", "new_method_1": "N1", "new_method_2": "N2",
              "order_id": order["id"]},
    )
    assert r.status_code == 201, r.text
    rd = r.json()
    assert [c["segment_id"] for c in rd["claims"]] == ["c1", "c2", "c3"]
    assert [c["role"] for c in rd["claims"]] == ["original", "new1", "new2"]
    assert all(c["status"] == "held" for c in rd["claims"])
    assert rd["phase"] == "in_progress" and rd["comparison_ready"] is False


def test_shortage_is_atomic_and_occupies_nothing(client: TestClient):
    # 标准排列只有 s1/s2 两块未报废试布，且工单已完工
    order = complete_wash_order(client, base_payload())
    r = client.post(
        "/api/wash/rounds",
        json={"original_method": "O", "new_method_1": "N1", "new_method_2": "N2",
              "order_id": order["id"]},
    )
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "NOT_ENOUGH_AVAILABLE_SAMPLES"
    assert err["details"]["needed"] == 3 and err["details"]["available"] == 2

    # 整轮不占样：该工单下没有任何试洗轮次/领样，布表仍显示 2 块可领
    with db_conn() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM wash_rounds WHERE order_id=?", (order["id"],)).fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM wash_claims WHERE order_id=?", (order["id"],)).fetchone()["c"] == 0
    cloths = client.get(f"/api/wash/orders/{order['id']}/cloths").json()
    assert cloths["claimable_count"] == 2 and all(s["claimable"] for s in cloths["samples"])

    # 显式领到一块已在续绕中报废的试布 → 409，同样不落任何轮次
    scrapped_payload = deepcopy(WASH_ORDER_PAYLOAD)
    for seg in scrapped_payload["segments"]:
        if seg["id"] == "c3":
            seg["scrapped"] = True
    order2 = complete_wash_order(client, scrapped_payload)
    r2 = make_round(client, order2["id"], segments=("c1", "c2", "c3"))
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "SAMPLE_SCRAPPED"
    with db_conn() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM wash_rounds WHERE order_id=?", (order2["id"],)).fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM wash_claims WHERE order_id=?", (order2["id"],)).fetchone()["c"] == 0


def test_failed_partial_explicit_claim_leaves_no_round(client: TestClient):
    order = complete_wash_order(client, WASH_ORDER_PAYLOAD)
    r1 = make_round(client, order["id"], segments=("c1", "c2", "c3"))
    assert r1.status_code == 201
    # 第二轮显式抢 c1（已被 WL 号占用），即使 c4/c5 空闲也整轮失败
    r2 = make_round(client, order["id"], segments=("c1", "c4", "c5"))
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "SAMPLE_ALREADY_CLAIMED"
    assert r2.json()["error"]["details"]["blocking_claim_no"] == r1.json()["claims"][0]["claim_no"]
    with db_conn() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM wash_rounds WHERE order_id=?", (order["id"],)).fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM wash_claims WHERE order_id=?", (order["id"],)).fetchone()["c"] == 3


def test_request_validation_for_wash_round(client: TestClient):
    order = complete_wash_order(client, WASH_ORDER_PAYLOAD)
    base = {
        "original_method": "O", "new_method_1": "N1", "new_method_2": "N2", "order_id": order["id"],
    }
    # 空白洗法名
    r = client.post("/api/wash/rounds", json={**base, "original_method": "   "})
    assert r.status_code == 422
    # 角色不对 / 缺角色
    r = client.post(
        "/api/wash/rounds",
        json={**base, "claims": [
            {"role": "original", "segment_id": "c1"},
            {"role": "original", "segment_id": "c2"},
            {"role": "new1", "segment_id": "c3"},
        ]},
    )
    assert r.status_code == 422
    # 同块重复
    r = client.post(
        "/api/wash/rounds",
        json={**base, "claims": [
            {"role": "original", "segment_id": "c1"},
            {"role": "new1", "segment_id": "c1"},
            {"role": "new2", "segment_id": "c3"},
        ]},
    )
    assert r.status_code == 422
    # 毫米长度必须正整数
    rd = make_round(client, order["id"]).json()
    no = claim_nos_by_role(rd)["original"]
    assert client.post(f"/api/wash/claims/{no}/start", json={}).status_code == 200
    assert client.post(f"/api/wash/claims/{no}/measurements",
                       json={"length_before_mm": 0, "length_after_mm": 900}).status_code == 422
    assert client.post(f"/api/wash/claims/{no}/measurements",
                       json={"length_before_mm": 1000.5, "length_after_mm": 900}).status_code == 422
    assert client.post(f"/api/wash/claims/{no}/measurements",
                       json={"length_before_mm": "1000", "length_after_mm": 900}).status_code == 422


def test_concurrent_claims_same_cloths_only_one_wins(client: TestClient):
    order = complete_wash_order(client, {**WASH_ORDER_PAYLOAD, "title": "并发领样工单"})
    oid = order["id"]
    barrier = threading.Barrier(2)

    def attempt() -> tuple:
        barrier.wait(timeout=10)
        payload = WashRoundCreate(
            title="并发轮",
            original_method="O", new_method_1="N1", new_method_2="N2", order_id=oid,
            claims=[WashClaimSpec(role=role, segment_id=seg)
                    for role, seg in zip(ROLES, ("c1", "c2", "c3"))],
        )
        try:
            rd = wash.create_round(payload)
            return ("ok", rd["id"])
        except ApiError as exc:
            return ("err", exc.status, exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))

    oks = [x for x in results if x[0] == "ok"]
    errs = [x for x in results if x[0] == "err"]
    assert len(oks) == 1, results
    assert len(errs) == 1 and errs[0][1] == 409, results

    # 数据库硬保证：c1/c2/c3 各只有一个当前有效领样，且该工单共 3 条领样
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT segment_client_id, COUNT(*) c FROM wash_claims "
            "WHERE order_id=? AND is_current=1 GROUP BY segment_client_id",
            (oid,),
        ).fetchall()
        assert {r["segment_client_id"]: r["c"] for r in rows} == {"c1": 1, "c2": 1, "c3": 1}
        assert conn.execute("SELECT COUNT(*) c FROM wash_claims WHERE order_id=?", (oid,)).fetchone()["c"] == 3
        assert conn.execute("SELECT COUNT(*) c FROM wash_rounds WHERE order_id=?", (oid,)).fetchone()["c"] == 1


# ---------------------------------------------------------------------------
# 正常试洗 + 对比结果 + 幂等 + 状态守卫
# ---------------------------------------------------------------------------


def test_normal_wash_flow_produces_shrinkage_diffs(client: TestClient):
    order = complete_wash_order(client, {**WASH_ORDER_PAYLOAD, "title": "正常试洗工单"})
    r = make_round(client, order["id"])
    assert r.status_code == 201, r.text
    rd = r.json()
    rid = rd["id"]
    nos = claim_nos_by_role(rd)

    # 未开洗直接报长度 → 409
    bad = client.post(f"/api/wash/claims/{nos['original']}/measurements",
                      json={"length_before_mm": 1000, "length_after_mm": 970})
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "CLAIM_NOT_STARTED"

    # 开洗幂等：第二次 start 返回 duplicate=True
    s1 = client.post(f"/api/wash/claims/{nos['original']}/start", json={"operator": "阿珍"})
    assert s1.status_code == 200 and s1.json()["duplicate"] is False
    s1b = client.post(f"/api/wash/claims/{nos['original']}/start", json={})
    assert s1b.status_code == 200 and s1b.json()["duplicate"] is True

    # 三种洗法：原 3.0%；新1 2.0%（Δ=-1.0pp）；新2 4.5%（Δ=+1.5pp）
    m_orig = start_and_measure(client, nos["original"], 1000, 970,
                               measure_body={"operator": "阿强", "note": "平摊测量"})
    assert m_orig["duplicate"] is False and m_orig["completed"] is False
    assert m_orig["measurement"]["shrinkage_pct"] == pytest.approx(3.0, abs=1e-6)

    m_n1 = start_and_measure(client, nos["new1"], 1000, 980)
    assert m_n1["round"]["measured_roles"] == 2 and m_n1["completed"] is False

    m_n2 = start_and_measure(client, nos["new2"], 1000, 955)
    assert m_n2["completed"] is True
    cmp = m_n2["comparison"]
    assert cmp["same_order"] is True and cmp["order_id"] == order["id"]
    assert cmp["methods"]["original"]["shrinkage_pct"] == pytest.approx(3.0)
    assert cmp["methods"]["new1"]["shrinkage_pct"] == pytest.approx(2.0)
    assert cmp["methods"]["new2"]["shrinkage_pct"] == pytest.approx(4.5)
    d1 = cmp["differences_pp"]["new1_vs_original"]
    d2 = cmp["differences_pp"]["new2_vs_original"]
    assert d1["delta_pp"] == pytest.approx(-1.0, abs=1e-9)
    assert d1["delta_pp_exact"] == "-1.000000"
    assert d2["delta_pp"] == pytest.approx(1.5, abs=1e-9)
    assert d2["delta_pp_exact"] == "1.500000"

    # 每号只记一份：重复报数幂等返回原记录，库内 measurement 仍 3 行
    dup = client.post(f"/api/wash/claims/{nos['original']}/measurements",
                      json={"length_before_mm": 1, "length_after_mm": 1})
    assert dup.status_code == 200 and dup.json()["duplicate"] is True
    assert dup.json()["measurement"]["length_after_mm"] == 970  # 原记录未被覆盖
    with db_conn() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM wash_measurements").fetchone()["c"] >= 3
        assert conn.execute(
            "SELECT COUNT(*) c FROM wash_measurements m JOIN wash_claims c ON c.id=m.claim_id "
            "WHERE c.round_id=?", (rid,),
        ).fetchone()["c"] == 3

    # 轮次详情与列表
    got = client.get(f"/api/wash/rounds/{rid}").json()
    assert got["status"] == "completed" and got["phase"] == "completed"
    assert got["comparison_ready"] is True and got["pending_roles"] == []
    assert any(e["type"] == "round_completed" for e in got["events"])
    listing = client.get("/api/wash/rounds").json()
    assert any(x["id"] == rid and x["status"] == "completed" and x["comparison_ready"]
               for x in listing)

    # 完工后轮次锁定：开洗/报损/补样/换单均被拒
    assert client.post(f"/api/wash/claims/{nos['new1']}/damage", json={}).status_code == 409
    assert client.post(f"/api/wash/rounds/{rid}/replenish",
                      json={"role": "new1"}).status_code == 409
    assert client.post(f"/api/wash/rounds/{rid}/switch-order",
                       json={"order_id": order["id"]}).status_code == 409

    # 顶级领样号查询
    claim_get = client.get(f"/api/wash/claims/{nos['original']}").json()
    assert claim_get["claim"]["claim_no"] == nos["original"]
    assert claim_get["claim"]["measurement"]["length_before_mm"] == 1000
    assert claim_get["round"]["id"] == rid

    # 不存在的领样号 / 错误轮次作用域
    assert client.get("/api/wash/claims/WL-999999").status_code == 404
    mismatch = client.post(f"/api/wash/rounds/wr_not_exist/claims/{nos['original']}/start", json={})
    assert mismatch.status_code == 404


# ---------------------------------------------------------------------------
# 报损 + 同单补样（沿用其余实测）
# ---------------------------------------------------------------------------


def test_damage_then_same_order_replenish_keeps_other_measurements(client: TestClient):
    order = complete_wash_order(client, {**WASH_ORDER_PAYLOAD, "title": "报损补样工单"})
    rd = make_round(client, order["id"]).json()
    rid = rd["id"]
    nos = claim_nos_by_role(rd)

    # 三个号先都开洗；原洗法与新1 先报实测（补样后必须原样沿用）
    for role in ROLES:
        assert client.post(f"/api/wash/claims/{nos[role]}/start", json={}).status_code == 200
    m_orig = client.post(f"/api/wash/claims/{nos['original']}/measurements",
                         json={"length_before_mm": 1000, "length_after_mm": 970}).json()
    m_n1 = client.post(f"/api/wash/claims/{nos['new1']}/measurements",
                       json={"length_before_mm": 1000, "length_after_mm": 980}).json()
    assert m_orig["completed"] is False and m_n1["completed"] is False

    # 新2 回报前报损 → 立即停用，角色待补；其他号不受影响（已报实测仍在）
    dmg = client.post(f"/api/wash/claims/{nos['new2']}/damage",
                      json={"reason": "洗前发现边角脱线", "operator": "阿珍"})
    assert dmg.status_code == 200
    dbody = dmg.json()
    assert dbody["claim"]["status"] == "damaged"
    assert dbody["claim"]["damage_reason"] == "洗前发现边角脱线"
    assert dbody["round"]["phase"] == "pending_replenish"
    assert dbody["round"]["pending_roles"] == ["new2"]

    # 重复报损幂等
    dmg2 = client.post(f"/api/wash/claims/{nos['new2']}/damage", json={})
    assert dmg2.status_code == 200 and dmg2.json()["duplicate"] is True

    # 已实测号不能报损
    d_after = client.post(f"/api/wash/claims/{nos['original']}/damage", json={})
    assert d_after.status_code == 409
    assert d_after.json()["error"]["code"] == "DAMAGE_AFTER_MEASUREMENT"

    # 未报损角色不能补样
    rp_bad = client.post(f"/api/wash/rounds/{rid}/replenish", json={"role": "original"})
    assert rp_bad.status_code == 409
    assert rp_bad.json()["error"]["code"] == "ROLE_NOT_PENDING_REPLACEMENT"

    # 不能把已报损的同一块 c3 再补回来
    rp_same = client.post(f"/api/wash/rounds/{rid}/replenish",
                          json={"role": "new2", "segment_id": "c3"})
    assert rp_same.status_code == 409
    assert rp_same.json()["error"]["code"] == "SAMPLE_ALREADY_CLAIMED"

    # 从原工单换 c4 补样（显式指定）
    rp = client.post(f"/api/wash/rounds/{rid}/replenish",
                     json={"role": "new2", "segment_id": "c4", "reason": "换同批一块",
                           "operator": "主管"})
    assert rp.status_code == 201, rp.text
    rpbody = rp.json()
    new_no = rpbody["replacement"]["claim_no"]
    assert new_no != nos["new2"] and rpbody["replaced_claim_no"] == nos["new2"]
    assert rpbody["replacement"]["segment_id"] == "c4"
    assert rpbody["replacement"]["status"] == "held"
    assert rpbody["replacement"]["replaces_claim_no"] == nos["new2"]
    rnow = rpbody["round"]
    assert rnow["phase"] == "in_progress" and rnow["pending_roles"] == []
    cur_new2 = next(c for c in rnow["claims"] if c["is_current"] and c["role"] == "new2")
    assert cur_new2["claim_no"] == new_no

    # 旧报损号原领用与报损记录仍可查
    old = client.get(f"/api/wash/claims/{nos['new2']}").json()
    assert old["claim"]["status"] == "damaged"
    assert old["claim"]["segment_id"] == "c3"
    assert old["claim"]["measurement"] is None
    assert any(e["type"] == "claim_damaged" for e in old["round"]["events"])
    assert any(e["type"] == "sample_replaced" and e["payload"]["new_claim_no"] == new_no
              for e in old["round"]["events"])

    # 其余两块实测沿用：原/新1 的测量值与记录不变
    rdetail = client.get(f"/api/wash/rounds/{rid}").json()
    cur = {c["role"]: c for c in rdetail["claims"] if c["is_current"]}
    assert cur["original"]["measurement"]["length_after_mm"] == 970
    assert cur["new1"]["measurement"]["length_after_mm"] == 980
    assert cur["original"]["claim_no"] == nos["original"]
    assert cur["new1"]["claim_no"] == nos["new1"]

    # 补样号开洗 + 报测 1000→960（4.0%）→ 轮次完成
    sm = start_and_measure(client, new_no, 1000, 960)
    assert sm["completed"] is True
    cmp = sm["comparison"]
    assert cmp["differences_pp"]["new1_vs_original"]["delta_pp"] == pytest.approx(-1.0)
    assert cmp["differences_pp"]["new2_vs_original"]["delta_pp"] == pytest.approx(1.0)
    # 三块有效实测来自同一工单（补样也是原工单）
    assert all(m["order_id"] == order["id"] for m in cmp["methods"].values())

    # 布表占用终态：c1/c2/c4 实测占用、c3 报损占用、c5 仍可领
    cloths = {s["segment_id"]: s for s in
              client.get(f"/api/wash/orders/{order['id']}/cloths").json()["samples"]}
    assert cloths["c1"]["claimable"] is False and cloths["c1"]["blocked_by"]["status"] == "measured"
    assert cloths["c2"]["claimable"] is False
    assert cloths["c3"]["claimable"] is False and cloths["c3"]["blocked_by"]["status"] == "damaged"
    assert cloths["c4"]["claimable"] is False and cloths["c4"]["blocked_by"]["claim_no"] == new_no
    assert cloths["c5"]["claimable"] is True


def test_damage_blocks_claim_but_other_claims_can_still_report(client: TestClient):
    """缺样标待补期间，其他领样号照常回报（时序交错）。"""
    order = complete_wash_order(client, {**WASH_ORDER_PAYLOAD, "title": "交错回报工单"})
    rd = make_round(client, order["id"]).json()
    nos = claim_nos_by_role(rd)
    client.post(f"/api/wash/claims/{nos['original']}/start", json={})
    client.post(f"/api/wash/claims/{nos['new1']}/start", json={})
    client.post(f"/api/wash/claims/{nos['new2']}/start", json={})
    client.post(f"/api/wash/claims/{nos['new2']}/damage", json={"reason": "破损"})
    # 待补状态下原洗法、新1 照常报齐
    assert client.post(f"/api/wash/claims/{nos['original']}/measurements",
                        json={"length_before_mm": 500, "length_after_mm": 485}).status_code == 200
    r_n1 = client.post(f"/api/wash/claims/{nos['new1']}/measurements",
                       json={"length_before_mm": 500, "length_after_mm": 490})
    assert r_n1.status_code == 200 and r_n1.json()["completed"] is False
    detail = client.get(f"/api/wash/rounds/{rd['id']}").json()
    assert detail["phase"] == "pending_replenish" and detail["pending_roles"] == ["new2"]
    assert detail["measured_roles"] == 2


# ---------------------------------------------------------------------------
# 整轮换单：停用旧号、释放未开洗旧样、旧记录可查、新单重做
# ---------------------------------------------------------------------------


def test_switch_order_disables_old_and_releases_unwashed_sample(client: TestClient):
    order_a = complete_wash_order(client, {**WASH_ORDER_PAYLOAD, "title": "换单-旧工单A"})
    order_b = complete_wash_order(client, {**WASH_ORDER_PAYLOAD, "title": "换单-新工单B"})
    draft = client.post("/api/orders", json=base_payload())
    draft_oid = draft.json()["id"]

    rd = make_round(client, order_a["id"]).json()
    rid = rd["id"]
    nos = claim_nos_by_role(rd)

    # original 已开洗未测（下水 → 不可再领）；new1 已实测（记录保留）；new2 完好未开洗（释放）
    assert client.post(f"/api/wash/claims/{nos['original']}/start", json={}).status_code == 200
    start_and_measure(client, nos["new1"], 1000, 990)

    # 守卫：换到未完工工单 / 同一张工单
    sw_draft = client.post(f"/api/wash/rounds/{rid}/switch-order", json={"order_id": draft_oid})
    assert sw_draft.status_code == 409 and sw_draft.json()["error"]["code"] == "ORDER_NOT_COMPLETED"
    sw_same = client.post(f"/api/wash/rounds/{rid}/switch-order", json={"order_id": order_a["id"]})
    assert sw_same.status_code == 409 and sw_same.json()["error"]["code"] == "SWITCH_SAME_ORDER"

    # 正式换单到 B，显式领 B 的 c1/c2/c3
    sw = client.post(
        f"/api/wash/rounds/{rid}/switch-order",
        json={
            "order_id": order_b["id"],
            "operator": "主管",
            "note": "整轮重做",
            "claims": [{"role": r, "segment_id": s} for r, s in zip(ROLES, ("c1", "c2", "c3"))],
        },
    )
    assert sw.status_code == 200, sw.text
    body = sw.json()
    assert body["from_order_id"] == order_a["id"] and body["order_id"] == order_b["id"]
    assert set(body["disabled_claim_nos"]) == {nos["original"], nos["new1"], nos["new2"]}
    assert set(body["released_unwashed_claim_nos"]) == {nos["new2"]}
    new_nos = [c["claim_no"] for c in body["new_claims"]]
    assert len(new_nos) == 3 and set(new_nos).isdisjoint(set(nos.values()))

    # 轮次当前领样已全部指向 B 单新号，line_no=2
    rnow = client.get(f"/api/wash/rounds/{rid}").json()
    assert rnow["order_id"] == order_b["id"] and rnow["status"] == "active"
    current = {c["role"]: c for c in rnow["claims"] if c["is_current"]}
    assert {current[r]["claim_no"] for r in ROLES} == set(new_nos)
    assert all(c["line_no"] == 2 for c in current.values())
    assert any(e["type"] == "order_switched" for e in rnow["events"])

    # 旧号状态与实测仍可查
    old_n1 = client.get(f"/api/wash/claims/{nos['new1']}").json()
    assert old_n1["claim"]["status"] == "disabled"
    assert old_n1["claim"]["disabled_reason"] == "switched_order"
    assert old_n1["claim"]["measurement"]["length_after_mm"] == 990
    old_o = client.get(f"/api/wash/claims/{nos['original']}").json()
    assert old_o["claim"]["status"] == "disabled" and old_o["claim"]["wash_started_at"] is not None

    # A 单布位状态：c1(已开洗)/c2(已实测) 仍占；c3(未开洗停用) 释放可领
    cloths_a = {s["segment_id"]: s for s in
                client.get(f"/api/wash/orders/{order_a['id']}/cloths").json()["samples"]}
    assert cloths_a["c1"]["claimable"] is False
    assert cloths_a["c1"]["blocked_by"]["claim_no"] == nos["original"]
    assert cloths_a["c2"]["claimable"] is False
    assert cloths_a["c2"]["blocked_by"]["claim_no"] == nos["new1"]
    assert cloths_a["c3"]["claimable"] is True and cloths_a["c3"]["blocked_by"] is None
    assert any(h["claim_no"] == nos["new2"] and h["status"] == "disabled"
               for h in cloths_a["c3"]["claim_history"])

    # 释放的完好旧样 c3 可被新轮次再领（A 单 c3/c4/c5 恰好三块可领 → 自动分配）
    r_reclaim = client.post(
        "/api/wash/rounds",
        json={"title": "旧样再领轮", "original_method": "X", "new_method_1": "Y",
              "new_method_2": "Z", "order_id": order_a["id"]},
    )
    assert r_reclaim.status_code == 201, r_reclaim.text
    assert [c["segment_id"] for c in r_reclaim.json()["claims"]] == ["c3", "c4", "c5"]

    # 换单后的轮次在 B 单上正常走完三法并出对比
    for role, before, after in [("original", 1000, 980), ("new1", 1000, 970), ("new2", 1000, 960)]:
        start_and_measure(client, current[role]["claim_no"], before, after)
    done = client.get(f"/api/wash/rounds/{rid}").json()
    assert done["status"] == "completed" and done["order_id"] == order_b["id"]
    assert done["comparison"]["samples_from_same_order"] is True
    # 原 2.0%（1000→980）；新1 3.0%（→970）Δ=+1.0pp；新2 4.0%（→960）Δ=+2.0pp
    assert done["comparison"]["differences_pp"]["new1_vs_original"]["delta_pp"] == pytest.approx(1.0)
    assert done["comparison"]["differences_pp"]["new2_vs_original"]["delta_pp"] == pytest.approx(2.0)


def test_switch_order_failure_keeps_old_round_intact(client: TestClient):
    """换到一张样布不够的工单时整轮切换失败，旧领样全部保持。"""
    order_a = complete_wash_order(client, WASH_ORDER_PAYLOAD)
    # 标准 2 试布工单完工
    order_small = complete_wash_order(client, base_payload())
    rd = make_round(client, order_a["id"]).json()
    rid = rd["id"]
    nos = claim_nos_by_role(rd)

    sw = client.post(f"/api/wash/rounds/{rid}/switch-order",
                     json={"order_id": order_small["id"]})
    assert sw.status_code == 409
    assert sw.json()["error"]["code"] == "NOT_ENOUGH_AVAILABLE_SAMPLES"

    rnow = client.get(f"/api/wash/rounds/{rid}").json()
    assert rnow["order_id"] == order_a["id"] and rnow["status"] == "active"
    assert claim_nos_by_role(rnow) == nos
    assert all(c["status"] == "held" for c in rnow["claims"])


# ---------------------------------------------------------------------------
# 持久化（模拟重启）
# ---------------------------------------------------------------------------


def test_wash_data_persists_and_new_app_instance_reads(client: TestClient, db_path: str):
    order = complete_wash_order(client, {**WASH_ORDER_PAYLOAD, "title": "持久化试洗工单"})
    rd = make_round(client, order["id"]).json()
    rid = rd["id"]
    nos = claim_nos_by_role(rd)
    start_and_measure(client, nos["original"], 1000, 970)
    start_and_measure(client, nos["new1"], 1000, 980)
    dmg = client.post(f"/api/wash/claims/{nos['new2']}/damage", json={"reason": "损坏"})
    assert dmg.status_code == 200
    rp = client.post(f"/api/wash/rounds/{rid}/replenish",
                     json={"role": "new2", "segment_id": "c4"})
    new_no = rp.json()["replacement"]["claim_no"]
    start_and_measure(client, new_no, 1000, 950)

    # 直接核对 SQLite 行数
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) c FROM wash_rounds WHERE id=?", (rid,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) c FROM wash_claims WHERE round_id=?", (rid,)).fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) c FROM wash_measurements").fetchone()[0] >= 3
        assert conn.execute("SELECT COUNT(*) c FROM wash_events WHERE round_id=?", (rid,)).fetchone()[0] >= 5

    # 模拟服务重启：新 app 实例读同一库
    app2 = create_app()
    c2 = TestClient(app2)
    got = c2.get(f"/api/wash/rounds/{rid}")
    assert got.status_code == 200
    body = got.json()
    assert body["status"] == "completed"
    # 原洗法 3.0%（1000→970）；补样新2 5.0%（1000→950）→ Δ=+2.0pp
    assert body["comparison"]["differences_pp"]["new2_vs_original"]["delta_pp"] == pytest.approx(2.0)
    assert c2.get(f"/api/wash/claims/{nos['new2']}").status_code == 200
