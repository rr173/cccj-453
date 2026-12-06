#!/usr/bin/env python3
"""可运行的本地样例：救援派工全流程（本地数据模拟，不连接现场设备）。

运行（在 /workspace 下）：

    python3 sample_rescue.py                  # 默认重建 ./data/sample_rescue.db
    python3 sample_rescue.py --db /tmp/r.db   # 自定义数据库

脚本在后台线程启动 ClimbGym HTTP 服务，按剧情走完：

  1. 登记 1 面墙、5 个关键落脚台（A 入口 / B 左候选 / C、F 中转 / D 出口）
     与 8 个孔位、8 件已检岩点；建一条带冗余分支的救援红线 R1。
  2. 馆方登记两支救援队 RT-01 山鹰、RT-02 雪峰，以及 4 件按件编号的便携装备
     EQ-001..EQ-004；每件装备登记若干「落脚台 -> 出口」覆盖组合
     （独立于普通线路过渡）。
  3. 三位选手小林/小夏/阿哲各开一张 R1 训练单并请领同一步 t1（A->B），
     随后登记 B->D 过渡所用 H2 岩点缺陷 -> 三张单同时进入 /api/assistance。
  4. 值班员为小林的 O1 派工 DSP-0001（RT-01）：A 候选配 EQ-001 覆盖 A->D，
     B 候选配 EQ-002 覆盖 B->D；同号重送取回同一派工号，同号异参被拒；
     重复派单/队忙/装备忙分别被 409 挡住。
  5. 为阿哲的 O3 派工 DSP-0002（RT-02，EQ-003/EQ-004）后，值班员在接管前
     撤回；资源立即释放，阿哲的原指令照常回报 stayed，t1 对该单永久禁用，
     经冗余分支 t3->t4 正常走到出口结单。
  6. RT-02 试图接管 DSP-0001 被 403 拒绝（只有被派出的队能接管）；
     RT-01 接管并确认人在 A、核实 t1 没走成 -> 派工 active，
     只保留 A 方案的 EQ-001，备选 EQ-002 在接管瞬间释放。
  7. 【重点】原训练回报 stayed 晚于救援接管到达：与接管记录相符，
     仍作为 INS-0001 的原回报留存（可查询），但不改动订单训练位置；
     冲突的 arrived 回报被拒绝。
  8. 【重点】把刚释放的 EQ-002 配给小夏的 O2 派工 DSP-0003（RT-02，
     A 备选 EQ-003、B 备选 EQ-002）——备选装备继续派给另一张单；
     /api/rescue/resources 可查全部队/单/装备占用。
  9. 接管后撤回被拒（只能现场交回）；RT-01 把小林在接管确认台 A 原地交还
     训练员 -> DSP-0001 closed，RT-01/EQ-001 归还；重送交回请求取回原结果。
 10. 小林恢复普通训练：再试 t1 被 transition_failed_for_order 拒绝，
     经 t3(A->C)->t4(C->D) 到达出口结单。
 11. RT-02 接管 DSP-0003 时确认人在 B、核实 t1 走成，选中 EQ-002 的 B->D
     方案（EQ-003 释放）；交回报“已交到方案指定出口 D” -> O2 结单、
     DSP-0003 closed、EQ-002 归还。装备履历可查 EQ-002 先作为 DSP-0001
     未选中备选释放、再由 DSP-0003 选中并归还。
 12. 重启服务（同一 SQLite 文件）：三张派工、请求号台账、晚到回报、
     装备归还轨迹与 op_log 全序全部保留，重放交回请求仍取回原结果。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from climbgym.server import make_server  # noqa: E402


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read()
            status = e.code
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {"_raw": raw.decode("utf-8", "replace")}
        return status, payload

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body or {})

    def must(self, method, path, body=None, expected=200):
        st, data = self.call(method, path, body)
        if st != expected:
            raise AssertionError(
                f"{method} {path} 期望 {expected}，实际 {st}\n"
                f"响应: {json.dumps(data, ensure_ascii=False, indent=2)[:2500]}")
        return data


def banner(title: str) -> None:
    print("\n" + "█" * 88)
    print(f"  {title}")
    print("█" * 88)


def step(msg: str) -> None:
    print(f"\n▶ {msg}")


def bullet(msg: str) -> None:
    print(f"    • {msg}")


def show(obj, limit: int = 1400) -> None:
    s = json.dumps(obj, ensure_ascii=False, indent=2, default=str)
    print("    " + (s if len(s) <= limit else s[:limit] + f"\n    …（截断，共 {len(s)} 字符）")
          .replace("\n", "\n    "))


def expect_error(c: Client, method: str, path: str, body, code: str) -> dict:
    st, d = c.call(method, path, body)
    assert st in (400, 403, 404, 409), (st, d)
    assert d.get("error", {}).get("code") == code, \
        f"期望错误码 {code}，实际 {st} {d.get('error', {}).get('code')}: {d}"
    print(f"    ✗ 按规则拒绝 [{code}] {d['error'].get('message', '')}")
    return d


def run(db_path: Path) -> int:
    if db_path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                p.unlink()

    httpd = make_server(str(db_path), host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever,
                                     kwargs={"poll_interval": 0.1}, daemon=True)
    server_thread.start()
    c = Client(f"http://127.0.0.1:{port}")
    print(f"ClimbGym 救援样例服务已启动: http://127.0.0.1:{port}  数据库: {db_path}")

    try:
        assert c.must("GET", "/api/health")["status"] == "ok"

        # ---- 1. 场景：墙 / 台 / 孔 / 岩点 / 冗余线路 ---------------------
        banner("1. 登记攀岩馆场景：落脚台、孔位、已检岩点与救援红线")
        wid = c.must("POST", "/api/walls",
                     {"code": "W-RESCUE", "name": "救援演示馆"}, 201)["id"]
        P = {}
        for code, name in [("A", "入口台"), ("B", "左候选台"), ("C", "中转台C"),
                           ("F", "中转台F"), ("D", "出口台D")]:
            P[code] = c.must("POST", f"/api/walls/{wid}/platforms",
                             {"code": code, "name": name}, 201)["id"]
        H = {}
        for i in range(1, 9):
            H[f"H{i}"] = c.must("POST", f"/api/walls/{wid}/holes",
                                {"code": f"H{i}"}, 201)["id"]
        I = {}
        for i in range(1, 9):
            row = c.must("POST", f"/api/holes/{H[f'H{i}']}/install",
                         {"hold_code": f"HOLD-{i:02d}"}, 201)
            I[i] = row["id"]
            c.must("POST", f"/api/installations/{row['id']}/inspections",
                   {"result": "pass", "inspector": "林检"}, 201)
        route = c.must("POST", "/api/routes", {
            "code": "R1-RESCUE", "name": "救援红线", "wall_id": wid,
            "entry_platform_id": P["A"], "exit_platform_ids": [P["D"]],
            "transitions": [
                {"code": "t1 A→B", "from_platform_id": P["A"],
                 "to_platform_id": P["B"], "hole_ids": [H["H1"]]},
                {"code": "t2 B→D", "from_platform_id": P["B"],
                 "to_platform_id": P["D"], "hole_ids": [H["H2"]]},
                {"code": "t3 A→C", "from_platform_id": P["A"],
                 "to_platform_id": P["C"], "hole_ids": [H["H3"]]},
                {"code": "t4 C→D", "from_platform_id": P["C"],
                 "to_platform_id": P["D"], "hole_ids": [H["H4"]]},
                {"code": "t5 A→F", "from_platform_id": P["A"],
                 "to_platform_id": P["F"], "hole_ids": [H["H5"]]},
                {"code": "t6 F→D", "from_platform_id": P["F"],
                 "to_platform_id": P["D"], "hole_ids": [H["H6"]]},
                {"code": "t7 C→F", "from_platform_id": P["C"],
                 "to_platform_id": P["F"], "hole_ids": [H["H7"]]},
                {"code": "t8 F→C", "from_platform_id": P["F"],
                 "to_platform_id": P["C"], "hole_ids": [H["H8"]]},
            ]}, 201)
        tid = {t["code"]: t["transition_id"]
               for v in route["versions"] for t in v["transitions"]}
        t1, t3, t4 = tid["t1 A→B"], tid["t3 A→C"], tid["t4 C→D"]
        bullet("线路图含 A→B→D（故障候选支）与 A→C→D、A→F→D 两条冗余分支，"
               "保证请领双结果闸门与恢复训练后的续走")

        # ---- 2. 救援队与按件装备 + 独立覆盖范围 --------------------------
        banner("2. 馆方登记救援队与按件编号便携装备（覆盖范围独立于线路过渡）")
        rt1 = c.must("POST", "/api/rescue/teams", {
            "team_no": "RT-01", "name": "山鹰救援队", "leader": "高峰",
            "members": ["高峰", "林溪", "阿力"], "contact": "138-0000-0001"},
            201)
        rt2 = c.must("POST", "/api/rescue/teams", {
            "team_no": "RT-02", "name": "雪峰救援队", "leader": "沈冰",
            "members": ["沈冰", "石磊"]}, 201)
        eq1 = c.must("POST", "/api/rescue/equipment", {
            "equip_no": "EQ-001", "name": "主救援绳组", "kind": "rope",
            "covers": [{"platform_id": P["A"], "exit_platform_id": P["D"],
                        "note": "A 台直接绳降至 D 出口"}]}, 201)
        eq2 = c.must("POST", "/api/rescue/equipment", {
            "equip_no": "EQ-002", "name": "折叠担架", "kind": "stretcher",
            "covers": [{"platform_id": P["B"], "exit_platform_id": P["D"],
                        "note": "B 台担架转运至 D 出口"}]}, 201)
        eq3 = c.must("POST", "/api/rescue/equipment", {
            "equip_no": "EQ-003", "name": "备用绳组", "kind": "rope",
            "covers": [{"platform_id": P["A"], "exit_platform_id": P["D"]}]},
            201)
        eq4 = c.must("POST", "/api/rescue/equipment", {
            "equip_no": "EQ-004", "name": "备用担架", "kind": "stretcher",
            "covers": [{"platform_id": P["B"], "exit_platform_id": P["D"]}]},
            201)
        bullet("登记：RT-01 山鹰（高峰/林溪/阿力）、RT-02 雪峰（沈冰/石磊）")
        bullet("装备覆盖组合只认「落脚台→出口」，与 routes/transitions 无关：")
        for e in (eq1, eq2, eq3, eq4):
            detail = c.must("GET", f"/api/rescue/equipment/{e['id']}")
            cov = ", ".join(f"{x['platform']['code']}→{x['exit_platform']['code']}"
                            for x in detail["covers"])
            bullet(f"  {e['equip_no']} {e['name']} 可覆盖 {cov}")

        # ---- 3. 三张训练单 + 同一步请领，随后 H2 故障 -> 全部需协助 ------
        banner("3. 三位选手开单并请领 t1；H2 岩点缺陷让三张单进入协助名单")
        orders = {}
        instructions = {}
        for key, climber, trainer in [("o1", "小林", "教练 周野"),
                                      ("o2", "小夏", "教练 陈安"),
                                      ("o3", "阿哲", "教练 周野")]:
            o = c.must("POST", "/api/orders",
                       {"route_id": route["id"], "climber_code": climber,
                        "trainer": trainer}, 201)
            cl = c.must("POST", f"/api/orders/{o['order_id']}/claims",
                        {"transition_id": t1}, 201)
            orders[key] = o
            instructions[key] = cl["instruction"]["instruction_id"]
            bullet(f"{o['order_no']} {climber} 请领 t1 -> "
                   f"{cl['instruction']['instr_no']}（未回报，可能在 A 或 B）")
        fault = c.must("POST", "/api/faults",
                       {"installation_id": I[2], "reporter": "现场保护员 阿海",
                        "note": "B→D 过渡所用 H2 岩点松动"}, 201)
        bullet(f"故障登记 F-{fault['fault']['id']}：H2 当前安装 I-{I[2]:04d} "
               "有活跃缺陷，B 台经 t2 到 D 的路径失效")
        assist = c.must("GET", "/api/assistance")
        bullet(f"/api/assistance 当前 count={assist['count']}：")
        for ao in assist["orders"]:
            reasons = "；".join(r["code"] for r in ao["assistance_reasons"])
            bullet(f"  {ao['order_no']} {ao['climber_code']}（{ao['trainer']}）"
                   f" 可能位置 "
                   f"{[p['code'] + ('✓' if p['has_exit_path'] else '✗') for p in ao['possible_positions']]} "
                   f" 原因={reasons}")

        # ---- 4. 为 O1 派工 DSP-0001：逐可能台备选 + 请求号幂等 -----------
        banner("4. 值班员为小林的未结单派救援工：每个可能台一个备选，全部可兑现才发号")
        d1_body = {
            "request_no": "REQ-DSP-01",
            "order_id": orders["o1"]["order_id"],
            "team_id": rt1["id"],
            "requested_by": "值班员 小周",
            "note": "H2 故障，B 台可能被困；A/B 两候选都备好",
            "options": [
                {"platform_id": P["A"], "exit_platform_id": P["D"],
                 "equipment_id": eq1["id"]},
                {"platform_id": P["B"], "exit_platform_id": P["D"],
                 "equipment_id": eq2["id"]},
            ],
        }
        d1 = c.must("POST", "/api/rescue/dispatches", d1_body, 201)["dispatch"]
        did1 = d1["dispatch_id"]
        bullet(f"派工号 {d1['dispatch_no']} 状态={d1['status']}："
               f"RT-01 山鹰 + O1 {orders['o1']['order_no']}；"
               f"备选 A→D/{eq1['equip_no']}、B→D/{eq2['equip_no']} 全部校验通过")
        replay = c.must("POST", "/api/rescue/dispatches", d1_body, 200)
        assert replay["duplicated"] and \
            replay["dispatch"]["dispatch_no"] == d1["dispatch_no"]
        bullet(f"同请求号 {d1_body['request_no']} 原样重送 -> 200 duplicated=true，"
               f"取回同一 {d1['dispatch_no']}（不重复派工）")
        bad = dict(d1_body)
        bad["team_id"] = rt2["id"]
        expect_error(c, "POST", "/api/rescue/dispatches", bad,
                     "rescue_request_conflict")

        step("资源独占校验：同单 / 同队 / 同装备不能参加第二张在用派工")
        expect_error(c, "POST", "/api/rescue/dispatches",
                     {**d1_body, "request_no": "REQ-DSP-DUP-ORDER",
                      "team_id": rt2["id"]}, "order_already_dispatched")
        expect_error(c, "POST", "/api/rescue/dispatches",
                     {"request_no": "REQ-DSP-DUP-TEAM",
                      "order_id": orders["o2"]["order_id"], "team_id": rt1["id"],
                      "options": d1_body["options"]}, "team_already_busy")
        expect_error(c, "POST", "/api/rescue/dispatches",
                     {"request_no": "REQ-DSP-DUP-EQ",
                      "order_id": orders["o2"]["order_id"], "team_id": rt2["id"],
                      "options": [
                          {"platform_id": P["A"], "exit_platform_id": P["D"],
                           "equipment_id": eq1["id"]},
                          {"platform_id": P["B"], "exit_platform_id": P["D"],
                           "equipment_id": eq4["id"]}]},
                     "equipment_already_busy")
        res = c.must("GET", "/api/rescue/resources")
        bullet("当前资源占用总览：" + json.dumps(res["summary"], ensure_ascii=False))

        # ---- 5. O3 派工后接管前撤回 -> 原训练规则继续，O3 正常结单 -------
        banner("5. 阿哲的派工 DSP-0002 接管前撤回：资源释放，训练单按原规则继续")
        d3_body = {
            "request_no": "REQ-DSP-02",
            "order_id": orders["o3"]["order_id"],
            "team_id": rt2["id"],
            "requested_by": "值班员 小周",
            "options": [
                {"platform_id": P["A"], "exit_platform_id": P["D"],
                 "equipment_id": eq3["id"]},
                {"platform_id": P["B"], "exit_platform_id": P["D"],
                 "equipment_id": eq4["id"]},
            ],
        }
        d3 = c.must("POST", "/api/rescue/dispatches", d3_body, 201)["dispatch"]
        did3 = d3["dispatch_id"]
        bullet(f"派出 {d3['dispatch_no']}（RT-02，EQ-003/EQ-004）")
        wd = c.must("POST", f"/api/rescue/dispatches/{did3}/withdraw",
                    {"request_no": "REQ-WD-02", "operator": "值班员 小周",
                     "reason": "阿哲自行回到 A 台，无需救援"}, 200)["dispatch"]
        bullet(f"值班员接管前撤回 -> {wd['status']}；队与两件装备立即释放")
        wd_rep = c.must("POST", f"/api/rescue/dispatches/{did3}/withdraw",
                        {"request_no": "REQ-WD-02", "operator": "值班员 小周",
                         "reason": "阿哲自行回到 A 台，无需救援"}, 200)
        assert wd_rep["duplicated"]
        bullet("撤回请求号重送 -> duplicated，取回原撤回结果")
        # O3 原未决指令照常回报 stayed
        rep3 = c.must("POST", f"/api/instructions/{instructions['o3']}/reports",
                      {"result": "stayed", "reporter": "训练员 周野",
                       "note": "阿哲未走成，仍在 A"}, 200)
        bullet(f"O3 原回报 stayed 照常受理：位置={rep3['order']['position']['code']}，"
               f"失败过渡={rep3['order']['failed_transition_ids']}")
        expect_error(c, "POST",
                     f"/api/orders/{orders['o3']['order_id']}/claims",
                     {"transition_id": t1}, "transition_failed_for_order")
        cl = c.must("POST", f"/api/orders/{orders['o3']['order_id']}/claims",
                    {"transition_id": t3}, 201)
        c.must("POST",
               f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
               {"result": "arrived"}, 200)
        cl = c.must("POST", f"/api/orders/{orders['o3']['order_id']}/claims",
                    {"transition_id": t4}, 201)
        done3 = c.must("POST",
                       f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
                       {"result": "arrived"}, 200)
        bullet(f"O3 经 t3(A→C)→t4(C→D) 续走完成：status={done3['order']['status']}")

        # ---- 6. 只有被派出的队能接管；RT-01 核实 A/没走成 ----------------
        banner("6. DSP-0001 接管：身份校验 + 核实未决步，选中 A 方案、释放备选装备")
        expect_error(c, "POST", f"/api/rescue/dispatches/{did1}/takeover",
                     {"request_no": "REQ-TKO-WRONG", "team_id": rt2["id"],
                      "responder": "石磊", "seen_platform_id": P["A"],
                      "step_outcome": "failed"}, "rescue_team_mismatch")
        tk = c.must("POST", f"/api/rescue/dispatches/{did1}/takeover", {
            "request_no": "REQ-TKO-01", "team_id": rt1["id"],
            "responder": "高峰", "seen_platform_id": P["A"],
            "step_outcome": "failed"}, 200)["dispatch"]
        assert tk["status"] == "active"
        bullet(f"RT-01 高峰确认看到小林在 A 台；核实 t1 没走成 -> 救援起点=A")
        for o in tk["options"]:
            bullet(f"  备选 {o['platform']['code']}→{o['exit_platform']['code']} "
                   f"装备={o['equipment']['equip_no'] if o['equipment'] else '原地'} "
                   f"选中={o['chosen']} 生命周期={o['lifecycle']['state']}")
        res = c.must("GET", "/api/rescue/resources")
        bullet("接管后占用装备只剩执行现场方案所需："
               + ", ".join(f"{e['equip_no']}({[h['dispatch_no'] for h in e['holds']]})"
                           for e in res["occupied_equipment"]))
        eq2_after_tko = c.must("GET", f"/api/rescue/equipment/{eq2['id']}")
        assert eq2_after_tko["current_hold"] is None
        bullet("EQ-002（B 备选）未被选中，接管事务提交即释放，可用于别的派工")

        # ---- 7. 重点：晚于接管的旧训练回报留存但不改单 -------------------
        banner("7. 【重点】原训练回报晚于救援接管：相符则留存为原指令回报，不改动训练")
        late = c.must("POST", f"/api/instructions/{instructions['o1']}/reports", {
            "result": "stayed", "reporter": "旧现场终端",
            "note": "网络延迟，接管后才送达：确认 t1 未走成、人在 A"}, 200)
        bullet(f"晚到回报受理：matched_takeover={late['rescue_report']['matched_takeover']}，"
               f"order_mutated={late['rescue_report']['order_mutated']}")
        ins1 = c.must("GET", f"/api/instructions/{instructions['o1']}")
        bullet(f"指令 {ins1['instr_no']} 状态={ins1['status']}，"
               f"留存原回报 result={ins1['report']['result']} reporter={ins1['report']['reporter']}")
        bullet(f"订单 O1 当前训练视图：位置={late['order']['position']['code']}，"
               f"未决指针={late['order']['pending_instruction']}，"
               f"本单失败过渡={late['order']['failed_transition_ids']}（t1 永久禁用）")
        expect_error(c, "POST",
                     f"/api/instructions/{instructions['o1']}/reports",
                     {"result": "arrived"}, "conflicting_report")
        bullet("与接管核实记录冲突的 arrived 回报被拒绝，已留存的 stayed 不变")

        # ---- 8. 重点：释放的 EQ-002 派给另一张单 O2 ----------------------
        banner("8. 【重点】已释放的备选装备 EQ-002 继续派给小夏的 O2（DSP-0003）")
        d2_body = {
            "request_no": "REQ-DSP-03",
            "order_id": orders["o2"]["order_id"],
            "team_id": rt2["id"],
            "requested_by": "值班员 小周",
            "note": "复用 DSP-0001 接管时释放的 EQ-002",
            "options": [
                {"platform_id": P["A"], "exit_platform_id": P["D"],
                 "equipment_id": eq3["id"]},
                {"platform_id": P["B"], "exit_platform_id": P["D"],
                 "equipment_id": eq2["id"]},
            ],
        }
        d2 = c.must("POST", "/api/rescue/dispatches", d2_body, 201)["dispatch"]
        did2 = d2["dispatch_id"]
        bullet(f"O2 派工 {d2['dispatch_no']}：RT-02（O3 撤回后已空闲）；"
               f"B 备选正是刚释放的 EQ-002，A 备选 EQ-003")
        res = c.must("GET", "/api/rescue/resources")
        bullet("此刻资源占用（一个先后顺序下的快照）：")
        bullet("  队：" + ", ".join(t["team_no"] for t in res["occupied_teams"]))
        bullet("  单：" + ", ".join(o["order_no"] for o in res["occupied_orders"]))
        bullet("  装备：" + ", ".join(
            f"{e['equip_no']}←{e['holds'][0]['dispatch_no']}("
            f"{e['holds'][0]['role']})" for e in res["occupied_equipment"]))

        # ---- 9. D1 交回：接管后不能撤回；非派出队不能交回；原地交还 -------
        banner("9. DSP-0001 现场交回：接管后只能交回，装备与队伍归还")
        expect_error(c, "POST", f"/api/rescue/dispatches/{did1}/withdraw",
                     {"request_no": "REQ-WD-AFTER-TKO", "operator": "小周"},
                     "takeover_cannot_withdraw")
        expect_error(c, "POST", f"/api/rescue/dispatches/{did1}/handover",
                     {"request_no": "REQ-HO-WRONG", "team_id": rt2["id"],
                      "responder": "石磊", "outcome": "returned"},
                     "rescue_team_mismatch")
        ho1 = c.must("POST", f"/api/rescue/dispatches/{did1}/handover", {
            "request_no": "REQ-HO-01", "team_id": rt1["id"],
            "responder": "高峰", "outcome": "returned", "platform_id": P["A"],
            "note": "队员没有移动，在接管确认的 A 台交还给训练员 周野"}, 200)
        assert ho1["dispatch"]["status"] == "closed"
        bullet(f"RT-01 交回完成：outcome=returned，地点=A；DSP-0001 closed，"
               f"O1 仍 active、位置回到 A，按原规则继续")
        res = c.must("GET", "/api/rescue/resources")
        bullet("交回后剩余占用（应只剩 O2 的 DSP-0003）："
               + json.dumps(res["summary"], ensure_ascii=False))
        ho1_rep = c.must("POST", f"/api/rescue/dispatches/{did1}/handover", {
            "request_no": "REQ-HO-01", "team_id": rt1["id"],
            "responder": "高峰", "outcome": "returned", "platform_id": P["A"],
            "note": "队员没有移动，在接管确认的 A 台交还给训练员 周野"}, 200)
        assert ho1_rep["duplicated"] and \
            ho1_rep["dispatch"]["status"] == "closed"
        bullet("交回请求号重送 -> duplicated，取回原交回办理结果")

        # ---- 10. O1 恢复普通训练并经冗余分支结单 -------------------------
        banner("10. 小林恢复普通训练：失败过渡不可重试，走 t3→t4 到出口结单")
        expect_error(c, "POST",
                     f"/api/orders/{orders['o1']['order_id']}/claims",
                     {"transition_id": t1}, "transition_failed_for_order")
        cl = c.must("POST", f"/api/orders/{orders['o1']['order_id']}/claims",
                    {"transition_id": t3}, 201)
        c.must("POST",
               f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
               {"result": "arrived", "reporter": "训练员 周野"}, 200)
        cl = c.must("POST", f"/api/orders/{orders['o1']['order_id']}/claims",
                    {"transition_id": t4}, 201)
        done1 = c.must("POST",
                       f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
                       {"result": "arrived", "reporter": "训练员 周野"}, 200)
        bullet(f"O1 {orders['o1']['order_no']} 最终 status={done1['order']['status']} "
               f"位置={done1['order']['position']['code']}")

        # ---- 11. D2 接管 B（走成）-> 送到指定出口 D -> 装备归还轨迹 -------
        banner("11. DSP-0003 接管并交回：EQ-002 从备选释放到选中归还的完整轨迹")
        tk2 = c.must("POST", f"/api/rescue/dispatches/{did2}/takeover", {
            "request_no": "REQ-TKO-03", "team_id": rt2["id"],
            "responder": "沈冰", "seen_platform_id": P["B"],
            "step_outcome": "succeeded"}, 200)["dispatch"]
        assert tk2["status"] == "active"
        chosen = next(o for o in tk2["options"] if o["chosen"])
        bullet(f"RT-02 沈冰确认小夏在 B、核实 t1 走成；选中 B→D 方案 "
               f"{chosen['equipment']['equip_no']}，A 备选 EQ-003 释放")
        ho2 = c.must("POST", f"/api/rescue/dispatches/{did2}/handover", {
            "request_no": "REQ-HO-03", "team_id": rt2["id"],
            "responder": "沈冰", "outcome": "delivered",
            "note": "已用担架把人交到方案指定出口 D"}, 200)
        assert ho2["dispatch"]["status"] == "closed"
        assert ho2["order"]["status"] == "completed"
        bullet(f"交回 outcome=delivered 到 D：O2 {orders['o2']['order_no']} "
               f"status={ho2['order']['status']}；DSP-0003 closed")
        res = c.must("GET", "/api/rescue/resources")
        bullet("最终资源占用：" + json.dumps(res["summary"], ensure_ascii=False))
        eq2_hist = c.must("GET", f"/api/rescue/equipment/{eq2['id']}")
        bullet("EQ-002（按件编号装备）履历：")
        for h in eq2_hist["assignment_history"]:
            bullet(f"  {h['dispatch_no']} {h['platform']['code']}→"
                   f"{h['exit_platform']['code']} 状态={h['state']} "
                   f"预留={h['reserved_at']} 释放={h['released_at']} "
                   f"归还={h['returned_at']}")
        dj1 = c.must("GET", f"/api/rescue/dispatches/{did1}")["dispatch"]
        bullet("DSP-0001 时间线（谁接过手、何时交回）：")
        for ev in dj1["timeline"]:
            bullet(f"  {ev['at']} {ev['event']} by={ev.get('by')} "
                   f"{ev.get('platform', {}).get('code') if ev.get('platform') else ''} "
                   f"{ev.get('verified_result') or ev.get('outcome') or ''}")
        ops = c.must("GET", "/api/ops?limit=300")["operations"]
        rescue_ops = [op for op in ops if op["op"].startswith("rescue_")
                      or op["op"] == "report"]
        bullet("op_log 中救援相关的完整先后顺序（seq 即提交全序）：")
        for op in rescue_ops[-14:]:
            bullet(f"  seq={op['seq']:>3} {op['op']:<28} "
                   f"{op.get('detail') or ''}")

        # ---- 12. 重启验证：SQLite 持久化后继续办理 -----------------------
        banner("12. 重启后端（同一 SQLite 文件）：派工/台账/回报/装备轨迹全部延续")
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=5)
        httpd2 = make_server(str(db_path), host="127.0.0.1", port=0)
        port2 = httpd2.server_address[1]
        th2 = threading.Thread(target=httpd2.serve_forever,
                               kwargs={"poll_interval": 0.1}, daemon=True)
        th2.start()
        c2 = Client(f"http://127.0.0.1:{port2}")
        h2 = c2.must("GET", "/api/health")
        bullet(f"重启后健康检查 ok，op_log.seq={h2['operation_seq']}")
        for did, no, status in [(did1, "DSP-0001", "closed"),
                                (did3, "DSP-0002", "withdrawn"),
                                (did2, "DSP-0003", "closed")]:
            dj = c2.must("GET", f"/api/rescue/dispatches/{did}")["dispatch"]
            assert dj["dispatch_no"] == no and dj["status"] == status, dj
            bullet(f"  {no} 重启后 status={dj['status']}，"
                   f"timeline {len(dj['timeline'])} 个事件、"
                   f"audit_ops {len(dj['audit_ops'])} 条")
        # 请求号台账持久：重放 D1 交回仍取回原结果
        st, rep = c2.call("POST", f"/api/rescue/dispatches/{did1}/handover", {
            "request_no": "REQ-HO-01", "team_id": rt1["id"],
            "responder": "高峰", "outcome": "returned", "platform_id": P["A"],
            "note": "队员没有移动，在接管确认的 A 台交还给训练员 周野"})
        assert st == 200 and rep["duplicated"] and \
            rep["dispatch"]["dispatch_no"] == "DSP-0001"
        bullet("重启后重放 REQ-HO-01 -> duplicated，仍取回 DSP-0001 原交回结果")
        eq2h = c2.must("GET", f"/api/rescue/equipment/{eq2['id']}")
        states = [(h["dispatch_no"], h["state"]) for h in eq2h["assignment_history"]]
        assert ("DSP-0001", "released_alternative") in states
        assert ("DSP-0003", "returned") in states
        bullet(f"EQ-002 归还轨迹重启后仍在：{states}")
        all_orders = c2.must("GET", "/api/orders?status=all")["orders"]
        final_status = {o["order_no"]: o["status"] for o in all_orders}
        bullet("三张训练单最终状态：" + json.dumps(
            {orders[k]["order_no"]: final_status[orders[k]["order_no"]]
             for k in ("o1", "o2", "o3")}, ensure_ascii=False))
        assert final_status[orders["o1"]["order_no"]] == "completed"
        assert final_status[orders["o2"]["order_no"]] == "completed"
        assert final_status[orders["o3"]["order_no"]] == "completed"
        res2 = c2.must("GET", "/api/rescue/resources")
        assert res2["summary"]["teams_occupied"] == 0
        assert res2["summary"]["equipment_pieces_occupied"] == 0
        bullet("重启后资源占用推导为 0（所有派工均已终态）")
        httpd2.shutdown()
        httpd2.server_close()
        th2.join(timeout=5)

        banner("样例完成 ✔")
        print("""
本样例验证了救援派工的完整闭环：
  • 馆方登记救援队与按件编号装备；装备的「落脚台→出口」覆盖范围独立于
    普通线路过渡，可按件登记多段、同件可进同一派工多个备选；
  • 值班员只能为当前需协助的未结单派工，备选平台必须与当时全部可能落脚台
    一一对应，每个备选的出口/装备覆盖都兑现才发 DSP 派工号；
  • 一单/一队/一件装备同时只参加一张在用派工；请求号对派工/接管/撤回/交回
    统一幂等，同号同参重送取回原结果、同号异参 409；
  • 派工后原训练回报照常受理；接管前回报确认到出口会自动结束派工释放资源；
    接管前可撤回并让训练单按原规则继续；
  • 只有被派出的队能接管/交回；接管必须确认看到人的台，并核实未决步走成/
    没走成且与已到回报相符；接管后只保留选中方案的队与装备，其余备选装备
    即时释放并可派给别的单（EQ-002 -> DSP-0003）；
  • 晚于接管的相符旧回报作为原指令回报留存但不改训练动作，冲突回报拒绝；
    没走成的过渡在恢复训练后仍永久禁用；
  • 交回分“送到方案出口（结单）”与“接管台原地交还（从该台按原规则继续）”，
    两种交回都结束派工、归还队伍与剩余装备；接管后不能撤回；
  • 派工/接管/撤回/交回/回报全部落 SQLite 并写 op_log 全序；重启后继续办理，
    查询在 WAL 一致性快照上读取，不会读到半次交接。

数据库文件保留在: %s
可自行启动服务继续调用: python3 -m climbgym.server --db %s --port 8000
接口说明见 README.md《5.12 救援派工》。
""" % (db_path, db_path))
        return 0
    except Exception:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description="ClimbGym 救援派工可运行样例")
    ap.add_argument("--db", default=os.environ.get(
        "CLIMBGYM_RESCUE_SAMPLE_DB",
        str(Path(__file__).resolve().parent / "data" / "sample_rescue.db")))
    args = ap.parse_args()
    return run(Path(args.db).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
