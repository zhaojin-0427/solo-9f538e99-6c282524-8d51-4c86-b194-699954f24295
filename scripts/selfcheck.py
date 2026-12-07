#!/usr/bin/env python3
"""关键功能自检脚本（不依赖 pytest）：

  .venv/bin/python scripts/selfcheck.py

用独立临时 SQLite 库 + FastAPI TestClient 跑通：
  1. 建单生成续绕单（每筒用量、接头位置、接头合规）
  2. 报实绕 + 重复报数只记一笔
  3. 纱筒提前用尽 → 按实绕重排、旧步骤停用
  4. 断在试布内 → 拆回上一道废边再绕（拆下不回用）
  5. 断在试布内 → 报废这块再接（块数不足时给缺口）
  6. 余纱不足 → 无解缺口 + 记录保留
  7. 试洗对比：完工工单原子领三块、开洗、毫米实测、报损同单补样、
     缩水率差（百分点）、重报幂等、整轮换单释放未开洗旧样、旧记录可查
任一断言失败以非零码退出。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("WEAVING_DB", str(Path(tempfile.mkdtemp(prefix="weaving-selfcheck-")) / "selfcheck.db"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from app.planner import Segment, joint_zone_at  # noqa: E402


def payload(**over):
    p = {
        "title": "自检批次",
        "required_blocks": 2,
        "segments": [
            {"id": "w0", "kind": "waste", "name": "头道废边", "length_cm": 20},
            {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 100},
            {"id": "w1", "kind": "waste", "name": "间隔废边", "length_cm": 20},
            {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 100},
            {"id": "w2", "kind": "waste", "name": "尾废边", "length_cm": 20},
        ],
        "cones": [
            {"id": "c1", "length_cm": 160},
            {"id": "c2", "length_cm": 160},
        ],
    }
    p.update(over)
    return p


def check_sheet_legal(order: dict) -> None:
    segs = [
        Segment(uid=s["uid"], ord=i, kind=s["kind"], length_cm=s["length_cm"],
                start_cm=s["start_cm"], end_cm=s["end_cm"], scrapped=s["scrapped"])
        for i, s in enumerate(order["segments"])
    ]
    sheet = order["current_sheet"]
    assert sheet is not None
    cursor = sheet["origin_cm"]
    for st in sheet["steps"]:
        assert st["start_cm"] == cursor
        assert st["planned_cm"] == st["end_cm"] - st["start_cm"]
        if st["joint"]:
            assert joint_zone_at(st["joint"]["position_cm"], segs), "接头落入禁区"
        cursor = st["end_cm"]
    assert cursor == order["total_cm"]


def print_sheet(order: dict) -> None:
    s = order["current_sheet"]
    print(f"\n=== 续绕单 工单 {order['id']} 第 {s['rev']} 版（{s['reason']}）"
          f" 全长 {order['total_cm']}cm 最低交样 {order['required_blocks']} 块"
          f" 可交 {order['deliverable_blocks']} 块 ===")
    if s["origin_joint"]:
        oj = s["origin_joint"]
        print(f"  起点接头 @{oj['position_cm']}cm -> {oj['segment_name'] or oj['segment_kind']}")
    for st in s["steps"]:
        j = f"  接头@{st['joint']['position_cm']}cm（{st['joint']['segment_name'] or st['joint']['segment_kind']}）" if st["joint"] else "  到经纱末端"
        print(f"  步骤{st['step_no']} 筒序{st['cone_ord']}({st['cone_id']}) "
              f"[{st['start_cm']}->{st['end_cm']}] 用量 {st['planned_cm']}cm 状态={st['status']}{j}")
    print("  每筒计划用量:", {u["cone_id"]: u["planned_usage_cm"] for u in s["cone_usage"]})


def main() -> int:
    client = TestClient(create_app())
    passed = 0

    def ok(name: str, cond: bool, detail: str = "") -> None:
        nonlocal passed
        if not cond:
            print(f"[FAIL] {name} {detail}")
            raise SystemExit(1)
        passed += 1
        print(f"[PASS] {name}")

    # 1. 建单
    r = client.post("/api/orders", json=payload())
    assert r.status_code == 201, r.text
    order = r.json()
    oid = order["id"]
    print_sheet(order)
    check_sheet_legal(order)
    ok("首版续绕单生成且接头全部合规", order["status"] == "in_progress" and len(order["current_sheet"]["steps"]) == 2)

    # 2. 报数幂等
    r1 = client.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
    ok("步骤1实绕140入账", r1["duplicate"] is False)
    r2 = client.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
    ok("重报只记一笔(duplicate)", r2["duplicate"] is True and len(r2["order"]["reports"]) == 1)
    r3 = client.post(f"/api/orders/{oid}/reports", json={"step_no": 2, "actual_cm": 120}).json()
    ok("步骤2报足后工单完成", r3["order"]["status"] == "completed")

    # 3. 提前用尽重排（新单）
    r = client.post("/api/orders", json=payload())
    oid2 = r.json()["id"]
    body = client.post(f"/api/orders/{oid2}/reports", json={"step_no": 1, "actual_cm": 125}).json()
    ok("短报125触发重排", body["replan"] and body["replan"]["ok"] and body["replan"]["rev"] == 2)
    o2 = body["order"]
    print_sheet(o2)
    check_sheet_legal(o2)
    rev1 = next(v for v in o2["revisions"] if v["rev"] == 1)
    statuses = {s["step_no"]: s["status"] for s in rev1["sheet"]["steps"]}
    ok("旧版未做步骤停用", statuses == {1: "done", 2: "disabled"}, str(statuses))
    body = client.post(f"/api/orders/{oid2}/reports", json={"step_no": 1, "actual_cm": 135}).json()
    ok("重排后报足完工", body["order"]["status"] == "completed")

    # 4. 断纱拆回
    r = client.post("/api/orders", json=payload()).json()
    oid3 = r["id"]
    br = client.post(f"/api/orders/{oid3}/breaks", json={"step_no": 1, "wound_cm": 60}).json()
    inc = br["incident"]["id"]
    rw = client.post(f"/api/orders/{oid3}/breaks/{inc}/rewind", json={}).json()
    ok("拆回废边40cm", rw["outcome"] == "replanned" and rw["rewind"]["removed_cm"] == 40)
    print_sheet(rw["order"])
    check_sheet_legal(rw["order"])
    client.post(f"/api/orders/{oid3}/reports", json={"step_no": 1, "actual_cm": 100})
    done = client.post(f"/api/orders/{oid3}/reports", json={"step_no": 2, "actual_cm": 140}).json()
    gross = sum(w["length_cm"] for w in done["order"]["windings"])
    ok("拆回流程完工且拆下纱不回用(毛耗300)", done["order"]["status"] == "completed" and gross == 300, f"gross={gross}")

    # 5. 断纱报废再接（块数够）
    r = client.post("/api/orders", json=payload(required_blocks=1,
                    cones=[{"id": "c1", "length_cm": 150}, {"id": "c2", "length_cm": 150}])).json()
    oid4 = r["id"]
    inc4 = client.post(f"/api/orders/{oid4}/breaks", json={"step_no": 1, "wound_cm": 60}).json()["incident"]["id"]
    sc = client.post(f"/api/orders/{oid4}/breaks/{inc4}/scrap").json()
    ok("报废S1后重排成功", sc["outcome"] == "replanned" and sc["order"]["segments"][1]["scrapped"])
    print_sheet(sc["order"])
    check_sheet_legal(sc["order"])
    client.post(f"/api/orders/{oid4}/reports", json={"step_no": 1, "actual_cm": 80})
    done4 = client.post(f"/api/orders/{oid4}/reports", json={"step_no": 2, "actual_cm": 120}).json()
    ok("报废流程完工且交样块数达标", done4["order"]["status"] == "completed"
       and done4["order"]["deliverable_blocks"] >= 1)

    # 6. 无解缺口
    r = client.post("/api/orders", json=payload(cones=[{"id": "c1", "length_cm": 100}])).json()
    ok("余纱不足给出YARN_SHORT缺口(160cm)",
       r["status"] == "no_solution" and r["gap"]["code"] == "YARN_SHORT"
       and r["gap"]["details"]["gap_cm"] == 160)
    got = client.get(f"/api/orders/{r['id']}").json()
    ok("无解工单记录保留可查", any(e["type"] == "plan_failed" for e in got["events"]))

    # 7. 试洗对比：正常三法 + 报损同单补样 + 缩水率差
    wash_order = {
        "title": "自检-试洗对照批次",
        "required_blocks": 3,
        "segments": [
            {"id": "w0", "kind": "waste", "length_cm": 30},
            {"id": "c1", "kind": "sample", "name": "试布一", "length_cm": 100},
            {"id": "w1", "kind": "waste", "length_cm": 30},
            {"id": "c2", "kind": "sample", "name": "试布二", "length_cm": 100},
            {"id": "w2", "kind": "waste", "length_cm": 30},
            {"id": "c3", "kind": "sample", "name": "试布三", "length_cm": 100},
            {"id": "w3", "kind": "waste", "length_cm": 30},
            {"id": "c4", "kind": "sample", "name": "试布四", "length_cm": 100},
            {"id": "w4", "kind": "waste", "length_cm": 30},
            {"id": "c5", "kind": "sample", "name": "试布五", "length_cm": 100},
            {"id": "w5", "kind": "waste", "length_cm": 30},
        ],
        "cones": [
            {"id": "k1", "length_cm": 160},
            {"id": "k2", "length_cm": 130},
            {"id": "k3", "length_cm": 130},
            {"id": "k4", "length_cm": 130},
            {"id": "k5", "length_cm": 130},
        ],
    }

    def complete_wash_order(body: dict) -> str:
        o = client.post("/api/orders", json=body).json()
        assert o["status"] == "in_progress", o.get("gap")
        for st in o["current_sheet"]["steps"]:
            rr = client.post(f"/api/orders/{o['id']}/reports",
                             json={"step_no": st["step_no"], "actual_cm": st["planned_cm"]})
            assert rr.status_code == 200, rr.text
        final = client.get(f"/api/orders/{o['id']}").json()
        assert final["status"] == "completed", final.get("gap")
        return final["id"]

    woid = complete_wash_order(wash_order)
    ok("试洗来源工单已完工且有5块未报废试布",
       client.get(f"/api/wash/orders/{woid}/cloths").json()["claimable_count"] == 5)

    # 领不齐整轮不占样：第 1 步标准单 oid 只有 s1/s2 两块试布（已完工）
    short = client.post("/api/wash/rounds", json={
        "original_method": "O", "new_method_1": "N1", "new_method_2": "N2", "order_id": oid})
    ok("可领试布不足3块时整轮拒绝(NOT_ENOUGH_AVAILABLE_SAMPLES)",
       short.status_code == 409 and short.json()["error"]["code"] == "NOT_ENOUGH_AVAILABLE_SAMPLES")

    wr = client.post("/api/wash/rounds", json={
        "title": "自检试洗轮",
        "original_method": "常规水洗40℃",
        "new_method_1": "酵素洗35℃",
        "new_method_2": "低温轻柔25℃",
        "order_id": woid,
        "claims": [
            {"role": "original", "segment_id": "c1"},
            {"role": "new1", "segment_id": "c2"},
            {"role": "new2", "segment_id": "c3"},
        ],
    })
    ok("建轮原子领三块并发出WL领样号", wr.status_code == 201
       and len(wr.json()["claims"]) == 3
       and all(c["claim_no"].startswith("WL-") for c in wr.json()["claims"]))
    wrd = wr.json()
    wrid = wrd["id"]
    nos = {item["role"]: item["claim_no"] for item in wrd["roles"]}

    # 未开洗先报长度被拒
    early = client.post(f"/api/wash/claims/{nos['original']}/measurements",
                        json={"length_before_mm": 1000, "length_after_mm": 970})
    ok("未登记开洗不能报长度(CLAIM_NOT_STARTED)",
       early.status_code == 409 and early.json()["error"]["code"] == "CLAIM_NOT_STARTED")

    def wash_report(role: str, before: int, after: int):
        st = client.post(f"/api/wash/claims/{nos[role]}/start", json={"operator": "自检洗工"})
        assert st.status_code == 200, st.text
        mr = client.post(f"/api/wash/claims/{nos[role]}/measurements",
                         json={"length_before_mm": before, "length_after_mm": after})
        assert mr.status_code == 200, mr.text
        return mr.json()

    m0 = wash_report("original", 1000, 970)   # 缩水 3.0%
    m1 = wash_report("new1", 1000, 980)       # 缩水 2.0% → Δ -1.0pp
    ok("原洗法/新1实测入账且未提前完工", m0["completed"] is False and m1["completed"] is False)

    # 新2 报损 → 待补；其余号记录不受影响
    dm = client.post(f"/api/wash/claims/{nos['new2']}/damage",
                     json={"reason": "自检报损-边角破洞"})
    ok("报损即停用领样号且角色标待补",
       dm.status_code == 200 and dm.json()["claim"]["status"] == "damaged"
       and dm.json()["round"]["pending_roles"] == ["new2"])
    dm_dup = client.post(f"/api/wash/claims/{nos['new2']}/damage", json={})
    ok("重复报损幂等", dm_dup.json()["duplicate"] is True)

    # 同单换 c4 补样，沿用其余实测
    rp = client.post(f"/api/wash/rounds/{wrid}/replenish",
                     json={"role": "new2", "segment_id": "c4", "reason": "自检补样"})
    ok("原工单换一块补样成功(201)", rp.status_code == 201 and rp.json()["replacement"]["segment_id"] == "c4")
    new_no = rp.json()["replacement"]["claim_no"]
    ok("补样承接同角色且链接旧报损号",
       rp.json()["replacement"]["replaces_claim_no"] == nos["new2"])

    st = client.post(f"/api/wash/claims/{new_no}/start", json={"operator": "自检洗工"})
    assert st.status_code == 200, st.text
    m2r = client.post(f"/api/wash/claims/{new_no}/measurements",
                      json={"length_before_mm": 1000, "length_after_mm": 960}).json()  # 4.0% → Δ +1.0pp
    ok("补样实测后三法齐全同单 → 出缩水率差",
       m2r["completed"] is True
       and m2r["comparison"]["differences_pp"]["new1_vs_original"]["delta_pp"] == -1.0
       and m2r["comparison"]["differences_pp"]["new2_vs_original"]["delta_pp"] == 1.0)

    # 重报幂等：每号一份
    dup = client.post(f"/api/wash/claims/{nos['original']}/measurements",
                      json={"length_before_mm": 1, "length_after_mm": 1}).json()
    ok("实测重报幂等且原记录不覆盖",
       dup["duplicate"] is True and dup["measurement"]["length_after_mm"] == 970)

    # 旧报损号与原领用仍可查
    oldc = client.get(f"/api/wash/claims/{nos['new2']}").json()
    ok("旧报损领样号与领用记录仍可查",
       oldc["claim"]["status"] == "damaged" and oldc["claim"]["segment_id"] == "c3")

    # 整轮换单：在第二张完工工单上建轮，旧 held 未开洗号释放，已开洗/实测号停用占位；
    # 换入第三张完工工单整轮重领。
    woid_b = complete_wash_order({**wash_order, "title": "自检-换单旧工单B"})
    woid_c = complete_wash_order({**wash_order, "title": "自检-换单新工单C"})
    wr2 = client.post("/api/wash/rounds", json={
        "original_method": "O", "new_method_1": "N1", "new_method_2": "N2", "order_id": woid_b,
        "claims": [{"role": r, "segment_id": s}
                   for r, s in zip(("original", "new1", "new2"), ("c1", "c2", "c3"))],
    }).json()
    rid2 = wr2["id"]
    n2 = {item["role"]: item["claim_no"] for item in wr2["roles"]}
    client.post(f"/api/wash/claims/{n2['original']}/start", json={})          # 已开洗
    client.post(f"/api/wash/claims/{n2['new1']}/start", json={})
    client.post(f"/api/wash/claims/{n2['new1']}/measurements",
                json={"length_before_mm": 1000, "length_after_mm": 990})     # 已实测
    # new2 保持 held 未开洗 → 换单后释放
    sw = client.post(f"/api/wash/rounds/{rid2}/switch-order", json={"order_id": woid_c})
    ok("整轮换单到另一完工工单成功", sw.status_code == 200 and sw.json()["order_id"] == woid_c)
    swb = sw.json()
    ok("换单停用全部旧号且仅未开洗号释放",
       set(swb["disabled_claim_nos"]) == set(n2.values())
       and swb["released_unwashed_claim_nos"] == [n2["new2"]])
    cloths_b = {s["segment_id"]: s for s in client.get(f"/api/wash/orders/{woid_b}/cloths").json()["samples"]}
    ok("已开洗/实测布不可再领、完好未开洗旧样可再领",
       cloths_b["c1"]["claimable"] is False and cloths_b["c2"]["claimable"] is False
       and cloths_b["c3"]["claimable"] is True)
    old_meas = client.get(f"/api/wash/claims/{n2['new1']}").json()
    ok("换单后旧实测仍可查",
       old_meas["claim"]["status"] == "disabled"
       and old_meas["claim"]["measurement"]["length_after_mm"] == 990)

    print(f"\nSELFCHECK OK — {passed} 项关键断言全部通过。DB={os.environ['WEAVING_DB']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
