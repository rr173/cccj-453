#!/usr/bin/env python3
"""可运行的本地样例：两条线路共用岩点 + 回报延迟如何改变可做的改装。

运行（在 /workspace 下）：

    python3 sample.py                 # 使用 ./data/sample.db（每次重建）
    python3 sample.py --db /tmp/x.db  # 自定义数据库

脚本会在后台线程启动 ClimbGym HTTP 服务（不依赖外部设备/网络），
按以下剧情走完整个业务闭环，并在最后重启服务验证“重启后继续办理”：

  1. 登记一面墙、5 个落脚台、10 个孔位；安装 10 件岩点并全部检验合格。
  2. 建两条线路 R1/R2：H2（以及 H5）被两条线路的过渡共用。
  3. 给两位体验者开单 O1（红线）、O2（蓝线）。
  4. 管理员评估一次“同时换 H2、H3 两件岩点”的多孔位批次 M：
     此时两张单都在入口且有备选路径 -> M 可以整批做。
  5. 教练为 O1 请领 R1 的第一步 A→B（指令列出实际安装 I1、I2，
     其中 I2 就是共用孔位 H2 上的岩点）。现场回报延迟未到。
  6. 再次评估同一批次 M -> 被拒：未决指令的 I2 必须保留，且 O1 在
     原台/目的台都要有离场路径（目的台 B 唯一出口经过被换的 H3）。
     拒绝响应里可查到受影响训练单、候选落脚台、未决指令；现场不变。
  7. 现场上报 H3 的 I3 有缺陷 -> O1 立即标“需协助”，/api/assistance
     能查到需要现场协助的人（小林 + 教练周）。
  8. 现场如实回报原未决动作“仍在原台（stayed）”；重送同结果取回原
     回报，冲突结果被拒绝。随后修理 I3 并对“当前安装 I3”复检合格，
     O1 恢复办理。
  9. 再评估 M -> 又变为允许；正式提交整批应用。新装入的两件岩点未经
     检验，不能被任何过渡使用（请领会被拒），复检合格后才可用。
 10. O2 沿备选安全路径完成两步并确认到达出口 E -> 结单。O1 因第一步
     已未走成，剩余首步请领的“双结果保路径”检查不通过，教练登记取消。
 11. 重启 HTTP 服务（同一数据库），核对订单/指令/原回报/被拒批次均在。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from climbgym.server import make_server  # noqa: E402


# ---------------------------------------------------------------------------
# Tiny HTTP client
# ---------------------------------------------------------------------------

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
                f"响应: {json.dumps(data, ensure_ascii=False, indent=2)[:2000]}")
        return data


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------

def banner(title: str) -> None:
    print("\n" + "█" * 86)
    print(f"  {title}")
    print("█" * 86)


def step(msg: str) -> None:
    print(f"\n▶ {msg}")


def bullet(msg: str) -> None:
    print(f"    • {msg}")


def compact(obj, limit: int = 1600) -> str:
    s = json.dumps(obj, ensure_ascii=False, indent=2, default=str)
    return s if len(s) <= limit else s[:limit] + f"\n    …（截断，共 {len(s)} 字符）"


def fail(code: str, msg: str) -> None:
    print(f"    ✗ 被拒绝 [{code}] {msg}")


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------

def run(db_path: Path) -> int:
    if db_path.exists():
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_path) + suffix)
            if p.exists():
                p.unlink()
        shutil.rmtree(str(db_path.parent / (db_path.name + "-wal")),
                      ignore_errors=True)

    httpd = make_server(str(db_path), host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever,
                                     kwargs={"poll_interval": 0.1}, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{port}"
    c = Client(base)
    print(f"ClimbGym 样例服务已启动: {base}  数据库: {db_path}")

    try:
        st, health = c.get("/api/health")
        assert st == 200 and health["status"] == "ok", health

        # ---- 1. 墙面 / 落脚台 / 孔位 / 岩点 / 检验 -----------------------
        banner("1. 路线员登记墙面、落脚台与孔位")
        wall = c.must("POST", "/api/walls",
                      {"code": "W-MAIN", "name": "主馆·共用岩点演示墙"}, 201)
        wid = wall["id"]
        bullet(f"墙面 #{wid} {wall['code']} {wall['name']}")

        platforms = {}
        for code, name in [("A", "入口台（等待区）"), ("B", "左中转台"),
                           ("C", "右中转台"), ("D", "左出口台 D"),
                           ("E", "右出口台 E")]:
            p = c.must("POST", f"/api/walls/{wid}/platforms",
                       {"code": code, "name": name}, 201)
            platforms[code] = p["id"]
            bullet(f"落脚台 {code} -> platform_id={p['id']}（{name}）")

        hole_codes = ["H1", "H2", "H3", "H4", "H5",
                      "H6", "H7", "H8", "H9", "H10"]
        holes = {}
        for code in hole_codes:
            h = c.must("POST", f"/api/walls/{wid}/holes",
                       {"code": code, "name": f"孔位 {code}"}, 201)
            holes[code] = h["id"]
        bullet(f"登记孔位 {len(holes)} 个：{', '.join(hole_codes)}")

        hold_codes = {
            "H1": "HOLD-R1-T1A", "H2": "HOLD-SHARED-H2",
            "H3": "HOLD-R1-BD", "H4": "HOLD-R1-AC",
            "H5": "HOLD-SHARED-H5", "H6": "HOLD-R1-CB",
            "H7": "HOLD-R2-AC2", "H8": "HOLD-R2-AB",
            "H9": "HOLD-R2-BE", "H10": "HOLD-R2-CB",
        }
        install_of_hole: dict[str, int] = {}
        for hc, hold in hold_codes.items():
            inst = c.must("POST", f"/api/holes/{holes[hc]}/install",
                          {"hold_code": hold}, 201)
            iid = inst["id"]
            install_of_hole[hc] = iid
            insp = c.must("POST", f"/api/installations/{iid}/inspections",
                          {"result": "pass", "inspector": "质检员 林检",
                           "note": "安装后首检合格"}, 201)
            assert insp["installation"]["usable"] is True
        bullet("10 件岩点全部完成安装并通过针对本次安装的检验（usable=true）")
        I = install_of_hole
        bullet(f"共用明星安装：H2 孔位上的 I{I['H2']:04d} "
               f"({hold_codes['H2']})；H5 上的 I{I['H5']:04d} "
               f"({hold_codes['H5']})")

        # ---- 2. 两条线路，共用孔位 ---------------------------------------
        banner("2. 路线员发布两条线路（允许分叉/回环，共用 H2、H5）")
        r1_body = {
            "code": "R1-RED", "name": "红线 R1（共享 H2 段）",
            "wall_id": wid,
            "entry_platform_id": platforms["A"],
            "exit_platform_ids": [platforms["D"]],
            "transitions": [
                {"code": "R1-t1 A→B", "from_platform_id": platforms["A"],
                 "to_platform_id": platforms["B"], "hole_ids": [holes["H1"], holes["H2"]]},
                {"code": "R1-t2 B→D", "from_platform_id": platforms["B"],
                 "to_platform_id": platforms["D"], "hole_ids": [holes["H3"]]},
                {"code": "R1-t3 A→C", "from_platform_id": platforms["A"],
                 "to_platform_id": platforms["C"], "hole_ids": [holes["H4"]]},
                {"code": "R1-t4 C→D", "from_platform_id": platforms["C"],
                 "to_platform_id": platforms["D"], "hole_ids": [holes["H5"]]},
                {"code": "R1-t5 C→B", "from_platform_id": platforms["C"],
                 "to_platform_id": platforms["B"], "hole_ids": [holes["H6"]]},
            ],
        }
        r1 = c.must("POST", "/api/routes", r1_body, 201)
        r2_body = {
            "code": "R2-BLUE", "name": "蓝线 R2（共用 H2/H5）",
            "wall_id": wid,
            "entry_platform_id": platforms["A"],
            "exit_platform_ids": [platforms["E"]],
            "transitions": [
                {"code": "R2-t1 A→C", "from_platform_id": platforms["A"],
                 "to_platform_id": platforms["C"], "hole_ids": [holes["H2"], holes["H7"]]},
                {"code": "R2-t2 C→E", "from_platform_id": platforms["C"],
                 "to_platform_id": platforms["E"], "hole_ids": [holes["H5"]]},
                {"code": "R2-t3 A→B", "from_platform_id": platforms["A"],
                 "to_platform_id": platforms["B"], "hole_ids": [holes["H8"]]},
                {"code": "R2-t4 B→E", "from_platform_id": platforms["B"],
                 "to_platform_id": platforms["E"], "hole_ids": [holes["H9"]]},
                {"code": "R2-t5 C→B", "from_platform_id": platforms["C"],
                 "to_platform_id": platforms["B"], "hole_ids": [holes["H10"]]},
            ],
        }
        r2 = c.must("POST", "/api/routes", r2_body, 201)
        bullet(f"线路 R1 id={r1['id']} 当前版本 v{r1['versions'][-1]['version_no']}，"
               f"5 条单向过渡，出口 D")
        bullet(f"线路 R2 id={r2['id']} 当前版本 v{r2['versions'][-1]['version_no']}，"
               f"5 条单向过渡，出口 E")

        # 从线路定义反查“同一孔位被哪些过渡共用”
        usage: dict[str, list[str]] = {}
        for rt in (r1, r2):
            for v in rt["versions"]:
                for t in v["transitions"]:
                    for hh in t["required_holes"]:
                        usage.setdefault(hh["hole_code"], []).append(
                            f"{rt['code']}:{t['code']}")
        step("共用关系（同一孔位 -> 所有要求它的过渡；岩点安装全馆唯一）：")
        for hc in ("H2", "H5"):
            bullet(f"孔位 {hc}（当前安装 I{I[hc]:04d}）被 "
                   f"{len(usage[hc])} 条过渡共用：")
            for u in usage[hc]:
                print(f"            └─ {u}")

        # ---- 3. 开两张训练单 ---------------------------------------------
        banner("3. 训练员发体验单（固定开单时线路版本；入口可达出口才发单）")
        o1 = c.must("POST", "/api/orders",
                    {"route_id": r1["id"], "climber_code": "CLIMBER-01 小林",
                     "trainer": "教练 周野"}, 201)
        o2 = c.must("POST", "/api/orders",
                    {"route_version_id": r2["versions"][-1]["version_id"],
                     "climber_code": "CLIMBER-02 小夏",
                     "trainer": "教练 陈安"}, 201)
        bullet(f"{o1['order_no']} 选手={o1['climber_code']} 教练={o1['trainer']} "
               f"固定 {o1['route']['route_code']} v{o1['route']['version_no']} "
               f"初始位置={o1['position']['code']} 需协助={o1['assistance_required']}")
        bullet(f"{o2['order_no']} 选手={o2['climber_code']} 教练={o2['trainer']} "
               f"固定 {o2['route']['route_code']} v{o2['route']['version_no']} "
               f"初始位置={o2['position']['code']} 需协助={o2['assistance_required']}")

        # ---- 4. 改装前评估多孔位批次 M -----------------------------------
        banner("4. 管理员判断计划改装 M（同时换 H2 共用点 + H3）现在能否做")
        plan_m = [
            {"action": "remove", "hole_id": holes["H2"],
             "installation_id": I["H2"]},
            {"action": "install", "hole_id": holes["H2"],
             "hold_code": "HOLD-NEW-H2-REPLACEMENT"},
            {"action": "remove", "hole_id": holes["H3"],
             "installation_id": I["H3"]},
            {"action": "install", "hole_id": holes["H3"],
             "hold_code": "HOLD-NEW-H3-REPLACEMENT"},
        ]
        step("先调用只读评估 POST /api/modifications/evaluate（不落任何状态）")
        ev1 = c.must("POST", "/api/modifications/evaluate",
                     {"items": plan_m, "requester": "改装员 老吴"})
        print(compact({k: ev1[k] for k in
                       ("allowed", "touched_hole_ids", "summary")}, 900))
        for chk in ev1["order_checks"]:
            paths = "; ".join(
                f"{p['platform_code']}({p['role']})→离场={'是' if p['has_exit_path'] else '否'}"
                for p in chk["positions"])
            bullet(f"{chk['order_no']} {chk['climber_code']}：{paths}")
        assert ev1["allowed"] is True
        bullet("结论：M 现在可以整批确认 —— 改装后 H2/H3 上的新点未检验不可用，"
               "但 O1 可走 A→C(H4)→D(H5)，O2 可走 A→B(H8)→E(H9)，均有完整离场路径。")

        # ---- 5. O1 请领第一步（使用共用 I2），回报延迟 -------------------
        banner("5. 教练为 O1 请领 R1-t1（A→B，实际要用 I1 与共用 I2）")
        nxt = c.must("GET", f"/api/orders/{o1['order_id']}/next")
        t1 = next(t for t in nxt["transitions"] if t["code"] == "R1-t1 A→B")
        bullet(f"候选过渡 {t1['code']} transition_id={t1['transition_id']} "
               f"claimable={t1['claimable']}")
        for hh in t1["required_holes"]:
            bullet(f"  需要孔位 {hh['hole_code']} -> 实际安装编号 "
                   f"I{hh['installation_id']:04d} ({hh['hold_code']}) "
                   f"usable={hh['usable']}")
        assert t1["claim_safety"]["safe_to_claim"] is True
        bullet("双结果检查：成功到 B 可经 R1-t2(H3)→D；未走成留在 A 且禁⽤本过渡，"
               "可经 R1-t3(H4)→R1-t4(H5)→D —— 两种结果都保得住离场。")

        claim = c.must("POST", f"/api/orders/{o1['order_id']}/claims",
                       {"transition_id": t1["transition_id"],
                        "trainer": "教练 周野"}, 201)
        ins = claim["instruction"]
        iid = ins["instruction_id"]
        bullet(f"服务下发稳定指令 {ins['instr_no']}（instruction_id={iid}），"
               f"状态={ins['status']}")
        bullet("指令列出的现场实际岩点安装编号：" +
               ", ".join(f"I{h['installation_id']:04d}({h['hole_code']}/{h['hold_code']})"
                         for h in ins["holds"]))
        o1_after_claim = claim["order"]
        bullet(f"O1 同时只允许一步未明；当前可能位置 = "
               f"{[p['code'] + '/' + p['role'] for p in o1_after_claim['possible_positions']]}")

        step("现场因保护交接/视线遮挡，回报迟迟未到（模拟“一次回报延迟”）")
        time.sleep(0.05)

        # ---- 6. 同一批次再评估 -> 被拒 ------------------------------------
        banner("6. 延迟期间再评估同一改装 M：现在不能做了（核心对比）")
        ev2 = c.must("POST", "/api/modifications/evaluate", {"items": plan_m})
        bullet(f"allowed = {ev2['allowed']}；受影响训练单 "
               f"{[o['order_no'] for o in ev2['affected_orders']]}；"
               f"未决指令 {[p['instr_no'] for p in ev2['pending_instructions']]}")
        assert ev2["allowed"] is False
        aff = ev2["affected_orders"][0]
        bullet(f"受影响单 {aff['order_no']}（选手 {aff['climber_code']}，"
               f"教练 {aff['trainer']}）的阻断原因：")
        for b in aff["blockers"]:
            print("    " + compact(b, 700).replace("\n", "\n    "))
        for p in ev2["pending_instructions"]:
            bullet(f"未决指令 {p['instr_no']} 对所列安装的保障="
                   f"{p['guaranteed_installations']}；问题="
                   f"{[x['would_be'] + ':' + str(x['installation_id']) for x in p['installation_problems']]}")
        bullet("可查候选落脚台（所有未结单仍可能/确认的位置）：" +
               ", ".join(p["code"] for p in ev2["candidate_platforms"]))

        step("正式提交同一批次 -> 整批拒绝（409），并持久化 rejected 记录")
        st, rej = c.post("/api/modifications", {"items": plan_m, "requester": "改装员 老吴"})
        assert st == 409 and rej["error"]["code"] == "modification_rejected", (st, rej)
        mod_rej = rej["error"]["details"]["modification"]
        mid_rej = mod_rej["id"]
        bullet(f"拒绝批次已留档：{mod_rej['mod_no']} status={mod_rej['status']} "
               f"id={mid_rej}；可 GET /api/modifications/{mid_rej} 取回完整影响分析")
        got = c.must("GET", f"/api/modifications/{mid_rej}")
        assert got["status"] == "rejected" and got["evaluation"]["allowed"] is False

        step("核对现场状态原样未动：H2 上仍是原安装 I2 且可用")
        h2_now = c.must("GET", f"/api/holes")
        h2_row = next(h for h in h2_now["holes"] if h["code"] == "H2")
        bullet(f"H2 当前安装 = I{h2_row['current_installation']['id']:04d} "
               f"usable={h2_row['current_installation']['usable']} "
               f"（计划中的新点并未装入）")
        assert h2_row["current_installation"]["id"] == I["H2"]

        # ---- 7. 故障 -> 协助名单 -> 如实回报 -> 修理复检恢复 ---------------
        banner("7. 现场直接上报 I3(H3) 缺陷：受理并立即标出需协助的人")
        st, fault_resp = c.post("/api/faults", {
            "installation_id": I["H3"], "reporter": "现场保护员 阿海",
            "note": "H3 岩点有松动、螺栓外露，暂停使用"})
        assert st == 201, fault_resp
        fid = fault_resp["fault"]["id"]
        bullet(f"故障记录 FLT#{fid} 已受理（与计划拆装是不同操作）；"
               f"即使它让候选位置 B 失去离场路径也必须受理")

        assist = c.must("GET", "/api/assistance")
        bullet(f"当前需要现场协助的训练单数量 = {assist['count']}")
        assert assist["count"] >= 1
        for ao in assist["orders"]:
            bullet(f"→ {ao['order_no']} 选手 {ao['climber_code']} / "
                   f"教练 {ao['trainer']}：")
            for r in ao["assistance_reasons"]:
                print("      reason:", r["code"], "-", r["message"])
        assert any(o["order_no"] == o1["order_no"] for o in assist["orders"])

        step("稳定指令重取：GET /api/instructions/{iid} 与请领时一致")
        got_ins = c.must("GET", f"/api/instructions/{iid}")
        assert got_ins["instr_no"] == ins["instr_no"]
        bullet(f"取回 {got_ins['instr_no']}，holds="
               f"{[h['installation_id'] for h in got_ins['holds']]}")

        step("现场仍可如实回报原未决动作：小林未走成，仍在 A 台（stayed）")
        rep = c.must("POST", f"/api/instructions/{iid}/reports", {
            "result": "stayed", "reporter": "阿海",
            "note": "尝试 R1-t1 未成功，选手仍在入口 A 台"})
        o1r = rep["order"]
        bullet(f"回报已受理：O1 确认位置={o1r['position']['code']}；"
               f"本单已禁用过渡 {o1r['failed_transition_ids']}（R1-t1）；"
               f"pending={o1r['pending_instruction']}；"
               f"assistance={o1r['assistance_required']}")
        assert rep["duplicated"] is False
        assert o1r["position"]["code"] == "A"
        assert t1["transition_id"] in o1r["failed_transition_ids"]

        step("重送同一回报 -> 取回原结果（幂等）；冲突回报 -> 拒绝")
        st, dup = c.post(f"/api/instructions/{iid}/reports",
                         {"result": "stayed", "reporter": "阿海"})
        assert st == 200 and dup["duplicated"] is True
        bullet(f"同结果重送：duplicated=true，原报告 id={dup['report']['id']} "
               f"result={dup['report']['result']}")
        st, conflict = c.post(f"/api/instructions/{iid}/reports",
                              {"result": "arrived"})
        assert st == 409 and conflict["error"]["code"] == "conflicting_report"
        bullet(f"冲突回报 arrived 被拒绝 [{conflict['error']['code']}]："
               f"已受理结果仍为 stayed")

        step("修理 I3（登记修复）并对“当前安装 I3”做复检 pass")
        rf = c.must("POST", f"/api/faults/{fid}/resolve",
                    {"resolver": "改装员 老吴",
                     "note": "重新紧固 H3 并更换螺栓，现场复核"})
        assert rf["fault"]["resolved_at"] is not None
        insp2 = c.must("POST", f"/api/installations/{I['H3']}/inspections",
                       {"result": "pass", "inspector": "质检员 林检",
                        "note": "修理后复检，检验记录针对当前安装 I3"}, 201)
        assert insp2["installation"]["usable"] is True
        assist2 = c.must("GET", "/api/assistance")
        bullet(f"修理+复检后需协助单数 = {assist2['count']}（回报与复检可使单恢复办理）")
        assert assist2["count"] == 0

        # ---- 8. 延迟解除后 M 再次允许并正式应用 ----------------------------
        banner("8. 延迟回报已落地：同一 M 重新评估为允许，并整批应用")
        ev3 = c.must("POST", "/api/modifications/evaluate", {"items": plan_m})
        bullet(f"allowed = {ev3['allowed']}；检查单数="
               f"{ev3['summary']['open_orders_checked']}，"
               f"未决步骤={ev3['summary']['pending_steps_checked']}")
        for chk in ev3["order_checks"]:
            paths = "; ".join(
                f"{p['platform_code']}({p['role']})→离场={'是' if p['has_exit_path'] else '否'}"
                for p in chk["positions"])
            bullet(f"{chk['order_no']}：{paths}")
        assert ev3["allowed"] is True

        applied = c.must("POST", "/api/modifications",
                         {"items": plan_m, "requester": "改装员 老吴",
                          "note": "延迟回报已处理、故障已修复复检，整批换装"}, 201)
        mid_ok = applied["id"]
        bullet(f"批次 {applied['mod_no']} 已整批应用（id={mid_ok}），"
               f"应用项 {len(applied['item_records'])} 条")
        new_h2 = next(it["installation_id"] for it in applied["item_records"]
                      if it["action"] == "install" and it["hole_id"] == holes["H2"])
        new_h3 = next(it["installation_id"] for it in applied["item_records"]
                      if it["action"] == "install" and it["hole_id"] == holes["H3"])
        bullet(f"新安装编号：H2 -> I{new_h2:04d}（{hold_codes['H2']} 的替换件），"
               f"H3 -> I{new_h3:04d}；旧 I{I['H2']:04d}/I{I['H3']:04d} 已拆除")
        v_new = c.must("GET", f"/api/installations/{new_h2}")
        bullet(f"新点 I{new_h2:04d} 此刻 usable={v_new['usable']} "
               f"reason={v_new['unusable_reason']}（改装确认不能预先算它可用）")
        assert v_new["usable"] is False and v_new["unusable_reason"] == "not_inspected"

        step("未检验的新点不能用于请领：O2 查询 R2-t1 显示不可用，直接请领被拒")
        nxt2 = c.must("GET", f"/api/orders/{o2['order_id']}/next")
        t_r2t1 = next(t for t in nxt2["transitions"] if t["code"] == "R2-t1 A→C")
        h2_view = next(h for h in t_r2t1["required_holes"] if h["hole_code"] == "H2")
        bullet(f"R2-t1 的 H2 现在指向新安装 I{h2_view['installation_id']:04d}，"
               f"usable={h2_view['usable']}，claimable={t_r2t1['claimable']}，"
               f"block={t_r2t1['block_reason']}")
        assert h2_view["installation_id"] == new_h2 and h2_view["usable"] is False
        st, blocked_claim = c.post(f"/api/orders/{o2['order_id']}/claims",
                                   {"transition_id": t_r2t1["transition_id"]})
        assert st == 409 and blocked_claim["error"]["code"] == "transition_unavailable"
        fail(blocked_claim["error"]["code"], blocked_claim["error"]["message"])

        step("改装后必须重新检验：对两件新安装分别提交 pass 检验")
        for nid, label in ((new_h2, "H2 新点"), (new_h3, "H3 新点")):
            r = c.must("POST", f"/api/installations/{nid}/inspections",
                       {"result": "pass", "inspector": "质检员 林检",
                        "note": f"{label}安装后首检合格（检验针对新安装 I{nid}）"}, 201)
            assert r["installation"]["usable"] is True
        bullet("两件新点复检合格，当前世界全部所需安装可用")

        # ---- 9. O2 安全路径走完并在出口结单 --------------------------------
        banner("9. O2（小夏）沿备选安全路径完成两步，确认到达出口 E 才结单")
        nxt2b = c.must("GET", f"/api/orders/{o2['order_id']}/next")
        t_r2t1 = next(t for t in nxt2b["transitions"] if t["code"] == "R2-t1 A→C")
        assert t_r2t1["claimable"] is True
        bullet(f"R2-t1 现在 claimable=true；双结果安全="
               f"{t_r2t1['claim_safety']['safe_to_claim']}")
        cl2 = c.must("POST", f"/api/orders/{o2['order_id']}/claims",
                     {"transition_id": t_r2t1["transition_id"]}, 201)
        ins2 = cl2["instruction"]
        ins2_holds = ", ".join(f"I{h['installation_id']:04d}" for h in ins2["holds"])
        bullet(f"请领 R2-t1 -> 指令 {ins2['instr_no']}，实际安装 {ins2_holds}")
        r2rep = c.must("POST", f"/api/instructions/{ins2['instruction_id']}/reports",
                       {"result": "arrived", "reporter": "现场保护员 阿海",
                        "note": "小夏已到 C 右中转台"})
        o2c = r2rep["order"]
        bullet(f"回报 arrived -> O2 确认位置={o2c['position']['code']} "
               f"status={o2c['status']}（C 不是出口，继续办理）")
        assert o2c["position"]["code"] == "C" and o2c["status"] == "active"

        nxt2c = c.must("GET", f"/api/orders/{o2['order_id']}/next")
        t_r2t2 = next(t for t in nxt2c["transitions"] if t["code"] == "R2-t2 C→E")
        bullet(f"在 C 台可走 R2-t2 C→E；claimable={t_r2t2['claimable']}；"
               f"若此步未走成，可经 R2-t5(H10)→C→B→R2-t4(H9) 绕行，"
               f"安全={t_r2t2['claim_safety']['safe_to_claim']}")
        assert t_r2t2["claimable"] is True
        cl2b = c.must("POST", f"/api/orders/{o2['order_id']}/claims",
                      {"transition_id": t_r2t2["transition_id"]}, 201)
        ins2b = cl2b["instruction"]
        r2done = c.must("POST", f"/api/instructions/{ins2b['instruction_id']}/reports",
                        {"result": "arrived", "reporter": "现场保护员 阿海",
                         "note": "小夏已到达右出口台 E，体验完成"})
        o2done = r2done["order"]
        bullet(f"回报 arrived 且目的台 E 是出口 -> O2 status={o2done['status']} "
               f"completed_at={o2done['completed_at']}（只有确认到达出口才结单）")
        assert o2done["status"] == "completed" and o2done["completed_at"]

        # ---- 10. O1 的安全边界与取消 --------------------------------------
        banner("10. O1（小林）的剩余步骤受双结果规则约束；教练登记取消")
        nxt1 = c.must("GET", f"/api/orders/{o1['order_id']}/next")
        for tr in nxt1["transitions"]:
            bullet(f"O1 位于 A 的过渡 {tr['code']}: usable={tr['currently_usable']} "
                   f"failed={tr['failed_for_order']} claimable={tr['claimable']} "
                   f"block={tr['block_reason']}")
        t_r1t3 = next(t for t in nxt1["transitions"] if t["code"] == "R1-t3 A→C")
        st, unsafe = c.post(f"/api/orders/{o1['order_id']}/claims",
                            {"transition_id": t_r1t3["transition_id"]})
        assert st == 409 and unsafe["error"]["code"] == "claim_unsafe"
        fail("claim_unsafe",
             "R1-t1 已对本单判失败；若 R1-t3 也未走成，A 台将没有可用离场路径，"
             "因此服务拒绝请领（其他单不受影响，O2 已正常完成）")
        o1c = c.must("POST", f"/api/orders/{o1['order_id']}/cancel",
                     {"reason": "小林体验结束，教练登记取消（非正常到达出口结单）"})
        bullet(f"O1 已登记取消 status={o1c['status']} reason={o1c['cancel_reason']}")

        overview = c.must("GET", "/api/overview")
        bullet("当前总览计数：" + json.dumps(overview["counts"], ensure_ascii=False))

        # ---- 11. 重启验证 --------------------------------------------------
        banner("11. 重启后端（同一 SQLite 文件）：指令、原回报、批次全部继续可查")
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=3)
        httpd2 = make_server(str(db_path), host="127.0.0.1", port=0)
        port2 = httpd2.server_address[1]
        server_thread2 = threading.Thread(target=httpd2.serve_forever,
                                          kwargs={"poll_interval": 0.1}, daemon=True)
        server_thread2.start()
        c2 = Client(f"http://127.0.0.1:{port2}")
        h2 = c2.must("GET", "/api/health")
        bullet(f"重启后健康检查 ok，全局操作序号 op_log.seq={h2['operation_seq']}")
        orders_all = c2.must("GET", "/api/orders?status=all")["orders"]
        by_no = {o["order_no"]: o for o in orders_all}
        bullet(f"重启后订单：" + ", ".join(
            f"{o['order_no']}={o['status']}" for o in orders_all))
        assert by_no[o2["order_no"]]["status"] == "completed"
        assert by_no[o1["order_no"]]["status"] == "cancelled"
        persisted_ins = c2.must("GET", f"/api/instructions/{iid}")
        assert persisted_ins["status"] == "reported" and \
            persisted_ins["report"]["result"] == "stayed"
        persisted_mod = c2.must("GET", f"/api/modifications/{mid_rej}")
        assert persisted_mod["status"] == "rejected"
        ops = c2.must("GET", "/api/ops?limit=200")["operations"]
        bullet(f"操作顺序日志共 {len(ops)} 条（展示最后 8 条的完整先后顺序）：")
        for op in ops[-8:]:
            print(f"      seq={op['seq']:>3} {op['op']:<22} "
                  f"{op['ref_type'] or ''}#{op['ref_id'] or ''} {op.get('detail') or ''}")
        httpd2.shutdown()
        httpd2.server_close()
        server_thread2.join(timeout=3)

        banner("样例完成 ✔")
        print("""
本样例验证了：
  • 两条线路（R1/R2）通过同一孔位 H2/H5 共用岩点；每个孔位始终至多一件当前安装；
  • 只有“检验合格且无故障”的当前安装可用于过渡；同件岩点重装即新安装、需重新检验；
  • 开单固定线路版本，入口能到任一出口才发单；请领一步要求成功/未走成两种结果
    都保得住离场路径，且一张单同时只有一步结果未明；
  • 稳定指令列出实际安装编号；重送取回原结果、冲突回报拒绝、迟到旧回报不推进；
  • 多孔位改装批次整批闸门：未决指令的具体安装必须保留，原台（按失败计）与目的台
    都要能离场；被拒时可查受影响订单/候选台/未决指令且现场不变；
  • 现场故障必受理，相关单立即进入协助名单；如实回报 + 修理后针对当前安装复检可恢复；
  • 所有状态落 SQLite，重启后继续办理；并发写经 BEGIN IMMEDIATE 串行化并由 op_log
    的 seq 给出完整先后顺序（并发测试见 tests/test_climbgym.py）。

数据库文件保留在: %s
可自行启动服务继续调用: python3 -m climbgym.server --db %s --port 8000
调用说明见 README.md。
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
    ap = argparse.ArgumentParser(description="ClimbGym 可运行样例")
    ap.add_argument("--db", default=os.environ.get(
        "CLIMBGYM_SAMPLE_DB", str(Path(__file__).resolve().parent / "data" / "sample.db")))
    args = ap.parse_args()
    return run(Path(args.db).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
