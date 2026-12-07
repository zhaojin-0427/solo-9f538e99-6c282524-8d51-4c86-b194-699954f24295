#!/usr/bin/env python3
"""对已启动的服务做 HTTP 冒烟（默认 http://127.0.0.1:8000）。

用法：
  .venv/bin/python scripts/smoke_live.py --base-url http://127.0.0.1:8011
  docker compose up --build 后：
  .venv/bin/python scripts/smoke_live.py
"""

from __future__ import annotations

import argparse
import sys

import httpx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    with httpx.Client(base_url=base, timeout=10) as cli:
        h = cli.get("/healthz").raise_for_status().json()
        assert h["status"] == "ok", h
        print("[ok] /healthz", h)

        payload = {
            "title": "HTTP冒烟批次",
            "required_blocks": 2,
            "segments": [
                {"id": "w0", "kind": "waste", "length_cm": 20},
                {"id": "s1", "kind": "sample", "name": "试布A", "length_cm": 100},
                {"id": "w1", "kind": "waste", "length_cm": 20},
                {"id": "s2", "kind": "sample", "name": "试布B", "length_cm": 100},
                {"id": "w2", "kind": "waste", "length_cm": 20},
            ],
            "cones": [{"id": "c1", "length_cm": 160}, {"id": "c2", "length_cm": 160}],
        }
        o = cli.post("/api/orders", json=payload).raise_for_status().json()
        oid = o["id"]
        sheet = o["current_sheet"]
        print(f"[ok] 建单 {oid} 首版步骤: "
              + ", ".join(f"#{s['step_no']} {s['cone_id']} {s['planned_cm']}cm"
                          f"@{s['joint']['position_cm'] if s['joint'] else 'END'}"
                          for s in sheet["steps"]))
        assert sheet["steps"][0]["planned_cm"] == 140
        assert sheet["joints"][0]["position_cm"] == 140

        r1 = cli.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
        assert r1["duplicate"] is False
        r1b = cli.post(f"/api/orders/{oid}/reports", json={"step_no": 1, "actual_cm": 140}).json()
        assert r1b["duplicate"] is True and len(r1b["order"]["reports"]) == 1
        print("[ok] 报数 + 重报幂等")

        done = cli.post(f"/api/orders/{oid}/reports", json={"step_no": 2, "actual_cm": 120}).json()
        assert done["order"]["status"] == "completed"
        print("[ok] 正常完工")

        # 提前用尽重排
        o2 = cli.post("/api/orders", json=payload).raise_for_status().json()
        b = cli.post(f"/api/orders/{o2['id']}/reports", json={"step_no": 1, "actual_cm": 125}).json()
        assert b["replan"]["ok"] and b["replan"]["rev"] == 2
        print(f"[ok] 提前用尽重排 rev2: 新步骤 "
              f"{b['replan']['sheet']['steps'][0]['planned_cm']}cm 起点接头@125")
        fin = cli.post(f"/api/orders/{o2['id']}/reports",
                       json={"step_no": 1, "actual_cm": 135}).json()
        assert fin["order"]["status"] == "completed"
        print("[ok] 重排后完工")

        # 断纱拆回
        o3 = cli.post("/api/orders", json=payload).raise_for_status().json()
        br = cli.post(f"/api/orders/{o3['id']}/breaks",
                      json={"step_no": 1, "wound_cm": 60}).raise_for_status().json()
        rw = cli.post(f"/api/orders/{o3['id']}/breaks/{br['incident']['id']}/rewind",
                      json={}).raise_for_status().json()
        assert rw["outcome"] == "replanned" and rw["rewind"]["removed_cm"] == 40
        print(f"[ok] 断纱拆回: 回退到 {rw['rewind']['to_cm']}cm, 拆下 {rw['rewind']['removed_cm']}cm 不回用")

        # ------------------------------------------------------------------
        # 试洗对比：正常三法 + 报损同单补样 + 缩水率差 + 整轮换单释放旧样
        # ------------------------------------------------------------------
        wash_payload = {
            "title": "HTTP冒烟-试洗对照批次",
            "required_blocks": 3,
            "segments": [
                {"id": "w0", "kind": "waste", "length_cm": 30},
                {"id": "c1", "kind": "sample", "name": "试布一", "length_cm": 100},
                {"id": "w1", "kind": "waste", "length_cm": 30},
                {"id": "c2", "kind": "sample", "name": "试布二", "length_cm": 100},
                {"id": "w2", "kind": "waste", "length_cm": 30},
                {"id": "c3", "kind": "sample", "name": "试布三", "length_cm": 100},
                {"id": "w3", "kind": "waste", "length_cm": 30},
                {"id": "c4", "kind": "sample", "name": "试布四(补样)", "length_cm": 100},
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

        def complete_wash_order(title: str) -> str:
            p = dict(wash_payload, title=title)
            o = cli.post("/api/orders", json=p).raise_for_status().json()
            assert o["status"] == "in_progress", o.get("gap")
            for st in o["current_sheet"]["steps"]:
                rr = cli.post(
                    f"/api/orders/{o['id']}/reports",
                    json={"step_no": st["step_no"], "actual_cm": st["planned_cm"]},
                )
                assert rr.status_code == 200, rr.text
            final = cli.get(f"/api/orders/{o['id']}").raise_for_status().json()
            assert final["status"] == "completed", final.get("gap")
            return final["id"]

        woid = complete_wash_order("HTTP冒烟-试洗工单A")
        cloths = cli.get(f"/api/wash/orders/{woid}/cloths").raise_for_status().json()
        assert cloths["claimable_count"] == 5, cloths
        print(f"[ok] 试洗来源工单完工，可领试布 {cloths['claimable_count']} 块")

        # 领不齐整轮不占样：对只有 2 块试布的标准冒烟工单 oid 自动领三块 → 409
        short = cli.post("/api/wash/rounds", json={
            "original_method": "O", "new_method_1": "N1", "new_method_2": "N2",
            "order_id": oid,
        })
        assert short.status_code == 409 and short.json()["error"]["code"] == "NOT_ENOUGH_AVAILABLE_SAMPLES"
        print("[ok] 可领试布不足3块时整轮拒绝且不占样")

        wr = cli.post("/api/wash/rounds", json={
            "title": "HTTP冒烟-两种新洗法对比",
            "original_method": "常规水洗40℃",
            "new_method_1": "酵素洗35℃",
            "new_method_2": "低温轻柔25℃",
            "order_id": woid,
            "claims": [
                {"role": "original", "segment_id": "c1"},
                {"role": "new1", "segment_id": "c2"},
                {"role": "new2", "segment_id": "c3"},
            ],
        }).raise_for_status().json()
        wrid = wr["id"]
        nos = {item["role"]: item["claim_no"] for item in wr["roles"]}
        print(f"[ok] 建轮 {wrid} 原子领样: "
              + ", ".join(f"{r}={nos[r]}@c{i+1}" for i, r in enumerate(("original", "new1", "new2"))))

        def wash_measure(role: str, before: int, after: int) -> dict:
            s = cli.post(f"/api/wash/claims/{nos[role]}/start", json={"operator": "冒烟洗工"})
            assert s.status_code == 200, s.text
            m = cli.post(f"/api/wash/claims/{nos[role]}/measurements",
                         json={"length_before_mm": before, "length_after_mm": after})
            assert m.status_code == 200, m.text
            return m.json()

        m0 = wash_measure("original", 1000, 970)  # 3.0%
        m1 = wash_measure("new1", 1000, 980)     # 2.0% → Δ -1.0pp
        assert m0["completed"] is False and m1["completed"] is False
        print("[ok] 开洗登记 + 原洗法/新1 毫米实测入账（每号一份）")

        # 新2 报损 → 待补
        dm = cli.post(f"/api/wash/claims/{nos['new2']}/damage",
                      json={"reason": "冒烟报损：布边破损"}).raise_for_status().json()
        assert dm["claim"]["status"] == "damaged" and dm["round"]["pending_roles"] == ["new2"]
        print(f"[ok] 领样号 {nos['new2']} 报损停用，new2 标记待补；其他号实测不受影响")

        # 同单换 c4 补样
        rp = cli.post(f"/api/wash/rounds/{wrid}/replenish",
                      json={"role": "new2", "segment_id": "c4", "reason": "冒烟补样"}).raise_for_status().json()
        new_no = rp["replacement"]["claim_no"]
        assert rp["replacement"]["segment_id"] == "c4"
        assert rp["replacement"]["replaces_claim_no"] == nos["new2"]
        print(f"[ok] 原工单换块补样: {nos['new2']}@c3(报损) -> {new_no}@c4，其余实测沿用")

        st = cli.post(f"/api/wash/claims/{new_no}/start", json={})
        assert st.status_code == 200, st.text
        m2 = cli.post(f"/api/wash/claims/{new_no}/measurements",
                      json={"length_before_mm": 1000, "length_after_mm": 960}).json()  # 4.0% → Δ +1.0pp
        assert m2["completed"] is True, m2
        diffs = m2["comparison"]["differences_pp"]
        assert diffs["new1_vs_original"]["delta_pp"] == -1.0, diffs
        assert diffs["new2_vs_original"]["delta_pp"] == 1.0, diffs
        print(f"[ok] 补样实测齐全且同单 → 缩水率差: 新1-原={diffs['new1_vs_original']['delta_pp']}pp, "
              f"新2-原={diffs['new2_vs_original']['delta_pp']}pp")

        # 重报幂等
        dup = cli.post(f"/api/wash/claims/{nos['original']}/measurements",
                       json={"length_before_mm": 1, "length_after_mm": 1}).json()
        assert dup["duplicate"] is True and dup["measurement"]["length_after_mm"] == 970
        print("[ok] 实测重报幂等，每号只记一份")

        # 整轮换单路径（第二张工单建轮 → 换入第三张完工工单），验证旧未开洗样释放
        woid_b = complete_wash_order("HTTP冒烟-试洗工单B")
        woid_c = complete_wash_order("HTTP冒烟-试洗工单C")
        wr2 = cli.post("/api/wash/rounds", json={
            "original_method": "O", "new_method_1": "N1", "new_method_2": "N2",
            "order_id": woid_b,
            "claims": [{"role": r, "segment_id": s}
                       for r, s in zip(("original", "new1", "new2"), ("c1", "c2", "c3"))],
        }).raise_for_status().json()
        n2 = {item["role"]: item["claim_no"] for item in wr2["roles"]}
        cli.post(f"/api/wash/claims/{n2['original']}/start", json={})
        cli.post(f"/api/wash/claims/{n2['new1']}/start", json={})
        cli.post(f"/api/wash/claims/{n2['new1']}/measurements",
                 json={"length_before_mm": 1000, "length_after_mm": 990})
        sw = cli.post(f"/api/wash/rounds/{wr2['id']}/switch-order",
                      json={"order_id": woid_c}).raise_for_status().json()
        assert sw["released_unwashed_claim_nos"] == [n2["new2"]], sw
        cb = {s["segment_id"]: s for s in
              cli.get(f"/api/wash/orders/{woid_b}/cloths").json()["samples"]}
        assert cb["c1"]["claimable"] is False and cb["c2"]["claimable"] is False
        assert cb["c3"]["claimable"] is True  # 完好未开洗旧样释放，可再领
        old = cli.get(f"/api/wash/claims/{n2['new1']}").json()
        assert old["claim"]["status"] == "disabled" and old["claim"]["measurement"] is not None
        print(f"[ok] 整轮换单: 旧号停用、未开洗 {n2['new2']}@c3 释放可再领；已开洗/实测布不可再领，旧实测可查")

    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
