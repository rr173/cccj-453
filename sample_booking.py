#!/usr/bin/env python3
"""可复跑小例子：团体预约、满班互换（联组换班单）与按名单签到。

运行（在 /workspace 下）：

    python3 sample_booking.py                 # 临时库，跑完即删
    python3 sample_booking.py --db /tmp/d.db  # 保留数据库，可自行查询

脚本在后台线程启动真实的 ClimbGym HTTP 服务（stdlib，无外部依赖），
完整演示：

  1. 馆方登记一条可用线路（含通过检验的岩点），并排出 4 场同线路团体课。
  2. 组长用成员名单整组预约；两场满员后新预约被容量闸门拒绝。
  3. 馆方发起联组换班单：两个满班组互相想去对方的班。
     - 服务先按「换班组数最多 → 登记顺序 → 志愿顺序」选出安排；
     - 待答复期间原预约始终有效，席位被两种结果同时占住；
     - 一组拒绝/退约/到期都会使整张单失效；本例全部同意后一起改班；
     - 旧安排编号作废，新安排编号生效。
  4. 班次开始后，前台凭正式安排编号为名单成员签到：
     - 签到复用现有训练开单检查（按该班线路版本+教练发训练单）；
     - 未开课不能签到；重复签到取回同一张训练单。
  5. 重启服务：待确认单/正式安排/签到记录都在，已到期单不占位。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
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
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body if body is not None else {})

    def must(self, method, path, body=None, expected=200):
        st, data = self.call(method, path, body)
        if st != expected:
            raise AssertionError(
                f"{method} {path} 期望 {expected}，实际 {st}\n"
                f"{json.dumps(data, ensure_ascii=False, indent=2)[:2500]}")
        return data


def banner(t: str) -> None:
    print("\n" + "─" * 84 + f"\n  {t}\n" + "─" * 84)


def bullet(t: str) -> None:
    print(f"  • {t}")


def utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def run(db_path: Path, keep_db: bool) -> int:
    httpd = make_server(str(db_path), host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever,
                          kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    c = Client(f"http://127.0.0.1:{port}")
    now = datetime.now(timezone.utc)
    print(f"服务已启动: http://127.0.0.1:{port}  库: {db_path}")
    print(f"服务端当前 UTC 时间约为: {utc(now)}")

    try:
        # ---- 1. 线路 + 岩点（让训练开单检查能通过） ---------------------
        banner("1. 馆方准备一条可开课的线路")
        wid = c.must("POST", "/api/walls",
                     {"code": "W-GRP", "name": "团体课墙"}, 201)["id"]
        pids = {}
        for code, name in [("A", "入口台"), ("B", "中转台"), ("D", "出口台")]:
            pids[code] = c.must("POST", f"/api/walls/{wid}/platforms",
                                {"code": code, "name": name}, 201)["id"]
        hids = []
        for i in (1, 2):
            h = c.must("POST", f"/api/walls/{wid}/holes",
                       {"code": f"GH{i}", "name": f"团体课孔位 {i}"}, 201)
            hids.append(h["id"])
            inst = c.must("POST", f"/api/holes/{h['id']}/install",
                          {"hold_code": f"HOLD-GRP-{i}"}, 201)
            c.must("POST", f"/api/installations/{inst['id']}/inspections",
                   {"result": "pass", "inspector": "馆内质检"}, 201)
        route = c.must("POST", "/api/routes", {
            "code": "R-GRP", "name": "团体课红线", "wall_id": wid,
            "entry_platform_id": pids["A"], "exit_platform_ids": [pids["D"]],
            "transitions": [
                {"code": "g1 A→B", "from_platform_id": pids["A"],
                 "to_platform_id": pids["B"], "hole_ids": [hids[0]]},
                {"code": "g2 B→D", "from_platform_id": pids["B"],
                 "to_platform_id": pids["D"], "hole_ids": [hids[1]]},
            ]}, 201)
        vid = route["current_version_id"]
        bullet(f"线路 R-GRP 当前版本 id={vid}，岩点全部检验合格")

        # ---- 2. 排 4 场班 ------------------------------------------------
        banner("2. 馆方登记班次（同线路、不同时刻、容量 2）")
        def session(off_min, trainer, cap=2, note=""):
            start = now + timedelta(minutes=off_min)
            return c.must("POST", "/api/sessions", {
                "route_version_id": vid, "trainer": trainer,
                "start_at": utc(start),
                "end_at": utc(start + timedelta(minutes=60)),
                "capacity": cap, "note": note}, 201)

        sat_am = session(60, "周教", note="周六上午")
        sat_pm = session(130, "吴教", note="周六下午")
        # 一场马上开课的班，用于演示签到窗口
        live = session(0.1, "值班教练", cap=4, note="签到演示班")
        later = session(200, "郑教", cap=4, note="候补时段")
        for s in (sat_am, sat_pm, live):
            bullet(f"{s['session_no']} {s['start_at']}~{s['end_at']} "
                   f"教练={s['trainer']} 容量={s['capacity']}")

        # ---- 3. 整组预约，两场满员 --------------------------------------
        banner("3. 组长按名单整组预约（满员后再约被拒）")
        alpha = c.must("POST", "/api/appointments", {
            "session_id": sat_am["session_id"], "leader_code": "甲-1",
            "member_codes": ["甲-1", "甲-2"]}, 201)
        beta = c.must("POST", "/api/appointments", {
            "session_id": sat_pm["session_id"], "leader_code": "乙-1",
            "member_codes": ["乙-1", "乙-2"]}, 201)
        bullet(f"甲组 {alpha['appt_no']} 约 {sat_am['session_no']}，安排号 "
               f"{alpha['active_arrangement']['arr_no']}")
        bullet(f"乙组 {beta['appt_no']} 约 {sat_pm['session_no']}，安排号 "
               f"{beta['active_arrangement']['arr_no']}")
        st, d = c.post("/api/appointments",
                       {"session_id": sat_am["session_id"],
                        "member_codes": ["丙-1", "丙-2"]})
        bullet(f"丙组再约满员的 {sat_am['session_no']} -> {st} "
               f"{d['error']['code']}（计入待确认单最坏情况后容量不足）")

        # 正式名单查询
        roster = c.must("GET", f"/api/sessions/{sat_am['session_id']}/roster")
        bullet(f"{sat_am['session_no']} 正式名单: "
               + ", ".join(f"{e['appt_no']}={e['member_codes']}"
                           for e in roster["roster"]))

        # ---- 4. 满班互换：建联组换班单 ----------------------------------
        banner("4. 馆方发起联组换班单（甲乙互选对方的班，先求换班组数最多）")
        sheet_res = c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(now + timedelta(hours=12)),
            "groups": [
                {"appointment_id": alpha["appointment_id"],
                 "preferences": [sat_pm["session_id"], later["session_id"]]},
                {"appointment_id": beta["appointment_id"],
                 "preferences": [sat_am["session_id"]]},
            ]}, 201)
        sheet = sheet_res["sheet"]
        swid = sheet["sheet_id"]
        bullet(f"换班单 {swid} 已生成，截止 {sheet['deadline_at']}，"
               f"入选 {sheet['progress']['total']} 组（两组都能换，均为第 1 志愿）")
        for e in sheet["entries"]:
            bullet(f"  {e['appt_no']}: {e['from_session']['session_no']} → "
                   f"{e['target_session']['session_no']}（志愿 #{e['preference_rank']}）")

        # 待答复期间原预约仍有效、同一预约不能再进第二张单
        av = c.must("GET", f"/api/appointments/{alpha['appointment_id']}")
        bullet(f"待答复时甲组正式安排仍指向 {av['active_arrangement']['session']['session_no']}")
        st, d = c.post("/api/swap-sheets", {
            "deadline_at": utc(now + timedelta(hours=12)),
            "groups": [{"appointment_id": alpha["appointment_id"],
                        "preferences": [later["session_id"]]}]})
        bullet(f"甲组再进另一张待确认单 -> {st} {d['error']['code']}")

        # ---- 5. 各组答复；重送取回已受理结果；全同意后一起改班 ----------
        banner("5. 各组答复（答复受理后不可改，重送取回原结果）")
        r1 = c.must(
            "POST",
            f"/api/swap-sheets/{swid}/entries/{alpha['appointment_id']}/reply",
            {"decision": "accepted", "responder": "组长甲-1"}, 200)
        bullet(f"甲组同意 -> {r1['outcome']}（等待其他组）")
        r1b = c.must(
            "POST",
            f"/api/swap-sheets/{swid}/entries/{alpha['appointment_id']}/reply",
            {"decision": "rejected", "responder": "误操作"}, 200)
        bullet(f"甲组改送拒绝 -> duplicated={r1b['duplicated']}，"
               f"取回已受理: {r1b['accepted_reply']['decision']}")
        r2 = c.must(
            "POST",
            f"/api/swap-sheets/{swid}/entries/{beta['appointment_id']}/reply",
            {"decision": "accepted", "responder": "组长乙-1"}, 200)
        bullet(f"乙组同意 -> {r2['outcome']}（最后一组，整单一起改班）")

        alpha2 = c.must("GET", f"/api/appointments/{alpha['appointment_id']}")
        beta2 = c.must("GET", f"/api/appointments/{beta['appointment_id']}")
        new_alpha = alpha2["active_arrangement"]
        old_alpha = next(a for a in alpha2["arrangements"] if a["status"] == "void")
        bullet(f"甲组新安排 {new_alpha['arr_no']} → "
               f"{new_alpha['session']['session_no']}；旧号 {old_alpha['arr_no']} 已作废")
        for sid, label in ((sat_am["session_id"], sat_am["session_no"]),
                           (sat_pm["session_id"], sat_pm["session_no"])):
            ros = c.must("GET", f"/api/sessions/{sid}/roster")
            bullet(f"换班后 {label} 名单: "
                   + ", ".join(e["appt_no"] for e in ros["roster"]))

        # 旧安排号即使以后换回原班也不能再用
        st, d = c.post("/api/checkins",
                       {"arrangement_no": old_alpha["arr_no"],
                        "member_code": "甲-1"})
        bullet(f"拿作废旧号 {old_alpha['arr_no']} 签到 -> {st} "
               f"{d['error']['code']}")

        # ---- 6. 拒绝使整单失效的演示（再建一张，然后拒绝） -------------
        banner("6. 任一组拒绝 → 整张换班单失效，其他组留在原班")
        gx = c.must("POST", "/api/appointments",
                    {"session_id": later["session_id"],
                     "member_codes": ["丁-1"]}, 201)
        # 另排一场有空位的班作为丁组的备选
        alt = session(260, "代课教练", cap=4, note="丁组备选")
        fail_sheet = c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(now + timedelta(hours=12)),
            "groups": [{"appointment_id": gx["appointment_id"],
                        "preferences": [alt["session_id"]]}]}, 201)
        fswid = fail_sheet["sheet"]["sheet_id"]
        out = c.must(
            "POST",
            f"/api/swap-sheets/{fswid}/entries/{gx['appointment_id']}/reply",
            {"decision": "rejected", "responder": "组长丁-1"}, 200)
        fv = c.must("GET", f"/api/swap-sheets/{fswid}")
        bullet(f"丁组拒绝 -> {out['outcome']}；单据状态={fv['status']}，"
               f"原因={fv['fail_reason']}，丁组仍在原班")

        # ---- 7. 按名单签到（复用训练开单检查） --------------------------
        banner("7. 班次开始后前台按名单签到（发出训练单才算成功）")
        live_appt = c.must("POST", "/api/appointments", {
            "session_id": live["session_id"], "leader_code": "签到-1",
            "member_codes": ["签到-1", "签到-2"]}, 201)
        live_arr = live_appt["active_arrangement"]["arr_no"]
        st, d = c.post("/api/checkins",
                       {"arrangement_no": live_arr, "member_code": "签到-1"})
        bullet(f"开课前签到 -> {st} {d['error']['code']}（稍后可再试）")
        bullet("等待班次开始（约 7 秒）……")
        time.sleep(7)
        chk = c.must("POST", "/api/checkins",
                     {"arrangement_no": live_arr,
                      "member_code": "签到-1"}, 201)
        bullet(f"签到成功 {chk['checkin']['checkin_no']}，"
               f"已发训练单 {chk['order']['order_no']}（线路版本 "
               f"{chk['order']['route']['version_id']}，教练 "
               f"{chk['order']['trainer']}）")
        st, d = c.post("/api/checkins",
                       {"arrangement_no": live_arr, "member_code": "外人"})
        bullet(f"非名单成员签到 -> {st} {d['error']['code']}")
        chk2 = c.must("POST", "/api/checkins",
                      {"arrangement_no": live_arr,
                       "member_code": "签到-1"}, 201)
        bullet(f"同一成员重复签到 -> duplicated={chk2['duplicated']}，"
               f"取回原训练单 {chk2['order']['order_id']}")

        # ---- 8. 重启：状态延续，到期单不占位 ----------------------------
        banner("8. 重启服务：待确认单可继续办理，已到期单自动失效不占位")
        # 造一张很快到期、未答复的待确认单
        soon = session(0.2, "临时教练", cap=4, note="两分钟后开课")
        tmp_appt = c.must("POST", "/api/appointments",
                          {"session_id": soon["session_id"],
                           "member_codes": ["戊-1"]}, 201)
        exp_sheet = c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(now + timedelta(days=30)),  # 会被开课时刻夹断
            "groups": [{"appointment_id": tmp_appt["appointment_id"],
                        "preferences": [later["session_id"]]}]}, 201)
        bullet(f"待确认单 {exp_sheet['sheet']['sheet_no']} 截止被夹到 "
               f"{exp_sheet['sheet']['deadline_at']}")
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)
        httpd = make_server(str(db_path), "127.0.0.1", port)
        th = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        time.sleep(13)  # 等其跨过截止时刻
        c = Client(f"http://127.0.0.1:{httpd.server_address[1]}")
        # 任意写操作触发清扫；这里先直接 GET 看 effective_status
        ev = c.must("GET",
                    f"/api/swap-sheets/{exp_sheet['sheet']['sheet_id']}")
        bullet(f"重启后查询：effective_status={ev['effective_status']}")
        c.must("POST", "/api/appointments",
               {"session_id": later["session_id"],
                "member_codes": ["触发清扫-1"]}, 201)
        ev2 = c.must("GET",
                     f"/api/swap-sheets/{exp_sheet['sheet']['sheet_id']}")
        bullet(f"清扫后状态={ev2['status']}/{ev2['fail_reason']}，"
               f"戊组锁定已释放、留在原班")
        kept = c.must("GET", f"/api/checkins?session_id={live['session_id']}")
        bullet(f"签到记录仍在: {[x['checkin_no'] for x in kept['checkins']]}")
        ops = c.must("GET", "/api/ops?limit=1000")
        new_ops = {o["op"] for o in ops["operations"]
                   if o["op"] in {"session_created", "appointment_booked",
                                  "swap_sheet_created", "swap_sheet_effective",
                                  "swap_sheet_failed", "group_swapped",
                                  "checkin"}}
        bullet(f"op_log 中新操作类型齐全: {sorted(new_ops)}")

        print("\n✅ 样例全部跑通：满班互换、整单失效、按名单签到、重启延续。")
        return 0
    finally:
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)
        if not keep_db:
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(db_path) + suffix)
                p.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="团体课满班互换 + 签到可复跑样例")
    ap.add_argument("--db", default=None, help="保留数据库到该路径（默认临时库）")
    args = ap.parse_args()
    if args.db:
        db_path = Path(args.db)
        keep = True
    else:
        import tempfile
        db_path = Path(tempfile.mkdtemp(prefix="climbgym-booking-")) / "demo.db"
        keep = False
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return run(db_path, keep)


if __name__ == "__main__":
    raise SystemExit(main())
