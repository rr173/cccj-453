#!/usr/bin/env python3
"""可复跑小例子：家庭课包、付费班签到扣课、退费与付款服务对账。

运行（在 /workspace 下）：

    python3 sample_coursepack.py                                  # 临时库，跑完即删
    python3 sample_coursepack.py --db /tmp/gym.db --pay-db /tmp/pay.db   # 保留库复查

脚本同时启动两个真实 HTTP 服务（stdlib，无外部依赖）：

  * 馆方后端（climbgym.server，带 --pay-url）——家庭课包与退费都在这里办理；
  * 独立模拟付款服务（climbgym.paysim）——单独进程、单独库，不接真实支付。

完整演示：

  1. 前台登记家庭账户与课包批次（原付款编号幂等：重送取回、冲突拒绝）。
  2. 付费班开课：按名单签到即扣一课时；扣课、签到、发训练单一起办成；
     课时不足则整体失败、可再试；重送成功签到取回原结果。
  3. 承担规则：后来登记的批次即使可用时段追溯到过去，也不能承担此前的
     签到；退甲时扣课可在当初适用的批次间重分配（小林例子）。
  4. 退款申请（请求号幂等）→ 主动同步付款服务：processing → success。
  5. 重点一幕：退款已到账但首个应答丢失——馆方保持待确认，再次同步
     即按相同退款编号对上这笔退款（付款服务只处理一次）。
  6. 确认失败释放课时；重启馆方服务状态不丢；最后与付款台账逐笔对账。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from climbgym.paysim import make_server as make_pay_server  # noqa: E402
from climbgym.server import make_server  # noqa: E402


class Client:
    def __init__(self, base: str, label: str):
        self.base = base.rstrip("/")
        self.label = label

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


def fen(cents: int) -> str:
    return f"{cents} 分（{cents / 100:.2f} 元）"


def show_account(c: Client, code: str) -> dict:
    view = c.must("GET", f"/api/family-accounts/{code}")
    t = view["totals"]
    bullet(f"账户 {code}：购买 {t['purchased_sessions']} 课时｜已扣 "
           f"{t['debited_sessions']}｜已退 {t['refunded_sessions']}｜在途 "
           f"{t['inflight_sessions']}｜剩余 {t['remaining_sessions']}")
    for b in view["batches"]:
        bullet(f"  批次 {b['batch_no']}（付款 {b['original_payment_no']}）："
               f"购买 {b['session_count']}、已退 {b['refunded_sessions']}、"
               f"在途 {b['inflight_sessions']}、被扣课锁定 "
               f"{b['committed_sessions']}、现在最多还可退 "
               f"{b['max_refundable_now']}")
    return view


def sync_until_terminal(c: Client, refund_id: int, note: str = "") -> dict:
    """财务的常规动作：同步；若付款服务还在处理，稍候再同步直到终态。"""
    for attempt in range(1, 6):
        out = c.must("POST", f"/api/refunds/{refund_id}/sync")
        if out["outcome"] in ("success", "failed", "already_success",
                              "already_failed"):
            return out
        bullet(f"  第 {attempt} 次同步 -> {out['outcome']}，稍候再试{note}")
        time.sleep(0.8)
    raise AssertionError("退款长时间未进入终态")


def run(db_path: Path, pay_db_path: Path, keep: bool) -> int:
    # ---- 0. 启动两个服务 -------------------------------------------------
    payd = make_pay_server(str(pay_db_path), "127.0.0.1", 0, settle_ms=600)
    pay_port = payd.server_address[1]
    pth = threading.Thread(target=payd.serve_forever,
                           kwargs={"poll_interval": 0.05}, daemon=True)
    pth.start()
    pay = Client(f"http://127.0.0.1:{pay_port}", "付款服务")

    httpd = make_server(str(db_path), "127.0.0.1", 0,
                        pay_url=f"http://127.0.0.1:{pay_port}")
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever,
                          kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    c = Client(f"http://127.0.0.1:{port}", "馆方")
    now = datetime.now(timezone.utc)
    print(f"馆方服务: http://127.0.0.1:{port}  库: {db_path}")
    print(f"模拟付款服务: http://127.0.0.1:{pay_port}  库: {pay_db_path}"
          "（新退款 0.6 秒后由 processing 进入终态）")

    try:
        # ---- 1. 场地与付费班 ---------------------------------------------
        banner("1. 馆方准备线路，并排一场付费班（签到扣课时）")
        wid = c.must("POST", "/api/walls",
                     {"code": "W-FAM", "name": "家庭课墙"}, 201)["id"]
        pids = {}
        for code in ("A", "B", "D"):
            pids[code] = c.must("POST", f"/api/walls/{wid}/platforms",
                                {"code": code}, 201)["id"]
        hids = []
        for i in (1, 2):
            h = c.must("POST", f"/api/walls/{wid}/holes",
                       {"code": f"FH{i}"}, 201)
            hids.append(h["id"])
            inst = c.must("POST", f"/api/holes/{h['id']}/install",
                          {"hold_code": f"HOLD-FAM-{i}"}, 201)
            c.must("POST", f"/api/installations/{inst['id']}/inspections",
                   {"result": "pass", "inspector": "质检"}, 201)
        route = c.must("POST", "/api/routes", {
            "code": "R-FAM", "name": "家庭课红线", "wall_id": wid,
            "entry_platform_id": pids["A"], "exit_platform_ids": [pids["D"]],
            "transitions": [
                {"code": "f1 A→B", "from_platform_id": pids["A"],
                 "to_platform_id": pids["B"], "hole_ids": [hids[0]]},
                {"code": "f2 B→D", "from_platform_id": pids["B"],
                 "to_platform_id": pids["D"], "hole_ids": [hids[1]]},
            ]}, 201)
        rid, vid = route["id"], route["current_version_id"]
        start = now + timedelta(seconds=4)
        ses = c.must("POST", "/api/sessions", {
            "route_version_id": vid, "trainer": "周教",
            "start_at": utc(start),
            "end_at": utc(start + timedelta(minutes=60)),
            "capacity": 8, "paid": True, "note": "付费家庭班"}, 201)
        bullet(f"付费班 {ses['session_no']} "
               f"{ses['start_at']} 开课，paid={ses['paid']}")

        # ---- 2. 家庭账户与课包批次登记（幂等） ---------------------------
        banner("2. 前台登记家庭账户与课包批次（原付款编号全馆唯一、幂等）")
        c.must("POST", "/api/family-accounts",
               {"code": "FAM-LIN", "name": "林家"}, 201)
        c.must("POST", "/api/family-accounts",
               {"code": "FAM-WANG", "name": "王家"}, 201)
        batch_body = {
            "original_payment_no": "PAY-2026-1201",
            "session_count": 10,
            "unit_price_cents": 12000,
            "member_codes": ["小林", "小夏"],
            "route_ids": [rid],
            "valid_from": utc(now - timedelta(days=7)),
            "valid_to": utc(now + timedelta(days=180)),
        }
        b1 = c.must("POST", "/api/family-accounts/FAM-LIN/batches",
                    batch_body, 201)
        bullet(f"批次甲 {b1['batch_no']} 登记成功：10 课时 × "
               f"{fen(12000)}/课时，适用 小林/小夏、线路 R-FAM")
        again = c.must("POST", "/api/family-accounts/FAM-LIN/batches",
                       batch_body, 200)
        bullet(f"原样重送 -> duplicated={again['duplicated']}，"
               f"取回原登记 {again['batch_no']}")
        st, d = c.post("/api/family-accounts/FAM-LIN/batches",
                       {**batch_body, "session_count": 12})
        bullet(f"同付款编号不同内容 -> {st} {d['error']['code']}（拒绝覆盖）")
        c.must("POST", "/api/family-accounts/FAM-WANG/batches", {
            "original_payment_no": "PAY-2026-1209",
            "session_count": 2, "unit_price_cents": 15000,
            "member_codes": ["小王"], "route_ids": [rid],
            "valid_from": utc(now - timedelta(days=7)),
            "valid_to": utc(now + timedelta(days=180))}, 201)
        bullet("王家批次登记成功（2 课时，仅适用 小王）")

        # ---- 3. 预约不扣课；开课后签到扣课 -------------------------------
        banner("3. 预约不扣课；付费班开课后按名单签到，成功即扣一课时")
        appt_lin = c.must("POST", "/api/appointments", {
            "session_id": ses["session_id"],
            "member_codes": ["小林", "小夏"]}, 201)
        appt_wang = c.must("POST", "/api/appointments", {
            "session_id": ses["session_id"], "member_codes": ["小王"]}, 201)
        arr_lin = appt_lin["active_arrangement"]["arr_no"]
        arr_wang = appt_wang["active_arrangement"]["arr_no"]
        bullet(f"林家安排号 {arr_lin}、王家安排号 {arr_wang}（预约阶段不扣课）")
        st, d = c.post("/api/checkins", {
            "arrangement_no": arr_lin, "member_code": "小林",
            "family_account": "FAM-LIN"})
        bullet(f"开课前签到 -> {st} {d['error']['code']}")
        bullet("等待开课（约 4.5 秒）……")
        time.sleep(4.5)

        st, d = c.post("/api/checkins", {
            "arrangement_no": arr_lin, "member_code": "小林"})
        bullet(f"付费班签到不带家庭账户 -> {st} {d['error']['code']}")
        chk = c.must("POST", "/api/checkins", {
            "arrangement_no": arr_lin, "member_code": "小林",
            "family_account": "FAM-LIN"}, 201)
        bullet(f"小林签到成功 {chk['checkin']['checkin_no']}：发训练单 "
               f"{chk['order']['order_no']}，扣课回执 "
               f"{chk['debit']['debit_no']}（{chk['debit']['occurred_at']}）")
        dup = c.must("POST", "/api/checkins", {
            "arrangement_no": arr_lin, "member_code": "小林",
            "family_account": "FAM-LIN"}, 201)
        bullet(f"重送签到 -> duplicated={dup['duplicated']}，取回同一训练单 "
               f"{dup['order']['order_no']} 与同一回执 {dup['debit']['debit_no']}")
        c.must("POST", "/api/checkins", {
            "arrangement_no": arr_lin, "member_code": "小夏",
            "family_account": "FAM-LIN"}, 201)
        bullet("小夏签到成功，再扣一课时")
        show_account(c, "FAM-LIN")

        # ---- 4. 承担规则：登记时刻先于扣课才可承担 ------------------------
        banner("4. 后来登记的批次不能承担此前的签到（即使时段追溯到过去）")
        st, d = c.post("/api/refunds", {
            "request_no": "REQ-0001", "original_payment_no": "PAY-2026-1201",
            "sessions": 10})
        bullet(f"直接退甲全部 10 课时 -> {st} {d['error']['code']}"
               f"（已扣 2 课时须有着落，最多可退 "
               f"{d['error']['details']['max_refundable_now']}）")
        time.sleep(1.2)  # 跨过秒边界：让乙的登记时刻明确晚于刚才的签到
        c.must("POST", "/api/family-accounts/FAM-LIN/batches", {
            "original_payment_no": "PAY-2026-1202",
            "session_count": 1, "unit_price_cents": 12000,
            "member_codes": ["小林", "小夏"], "route_ids": [rid],
            "valid_from": utc(now - timedelta(days=30)),   # 时段追溯到扣课之前
            "valid_to": utc(now + timedelta(days=180))}, 201)
        bullet("批次乙登记：1 课时，可用时段追溯到 30 天前")
        st, d = c.post("/api/refunds", {
            "request_no": "REQ-0002", "original_payment_no": "PAY-2026-1201",
            "sessions": 9})
        bullet(f"再试退甲 9 课时 -> {st} {d['error']['code']}"
               "（乙登记在签到之后，不能替甲承担那 2 笔扣课）")
        rf1 = c.must("POST", "/api/refunds", {
            "request_no": "REQ-0003", "original_payment_no": "PAY-2026-1201",
            "sessions": 8}, 201)
        bullet(f"退甲 8 课时受理：{rf1['refund_no']}，金额 "
               f"{fen(rf1['amount_cents'])}，状态 {rf1['status']}")
        show_account(c, "FAM-LIN")

        # ---- 5. 同步退款：processing -> success ---------------------------
        banner("5. 财务主动同步退款（等待付款服务期间，其他家庭照常办理）")
        out = c.must("POST", f"/api/refunds/{rf1['refund_id']}/sync")
        bullet(f"第一次同步 -> {out['outcome']}（付款服务还在处理）")
        chk_w = c.must("POST", "/api/checkins", {
            "arrangement_no": arr_wang, "member_code": "小王",
            "family_account": "FAM-WANG"}, 201)
        bullet(f"等待期间王家照常签到：{chk_w['checkin']['checkin_no']}，"
               f"扣课回执 {chk_w['debit']['debit_no']}")
        time.sleep(0.8)
        out = c.must("POST", f"/api/refunds/{rf1['refund_id']}/sync")
        bullet(f"再次同步 -> {out['outcome']}，退款 {out['refund']['refund_no']} "
               f"状态 {out['refund']['status']}")
        show_account(c, "FAM-LIN")

        # ---- 6. 重点：退款已到账但首个应答丢失 ----------------------------
        banner("6. 退款已到账但首个应答丢失：保持待确认，再同步对上账")
        rf2 = c.must("POST", "/api/refunds", {
            "request_no": "REQ-0004", "original_payment_no": "PAY-2026-1202",
            "sessions": 1}, 201)
        bullet(f"退乙 1 课时受理：{rf2['refund_no']}，金额 "
               f"{fen(rf2['amount_cents'])}")
        pay.must("POST", "/_control/drop", {"count": 1})
        bullet("（演示机关：付款服务会处理下一笔请求并落库，但丢弃应答）")
        out = c.must("POST", f"/api/refunds/{rf2['refund_id']}/sync")
        bullet(f"同步时应答丢失 -> outcome={out['outcome']}，退款仍 "
               f"{out['refund']['status']}（课时保持冻结，不多退也不多放）")
        time.sleep(0.8)
        ledger = pay.must("GET", "/api/pay/refunds")["refunds"]
        rec = next(r for r in ledger if r["refund_no"] == rf2["refund_no"])
        bullet(f"付款服务台账：{rec['refund_no']} 已按约定处理一次，"
               f"状态 {rec['status']}，金额 {fen(rec['amount_cents'])}")
        out = c.must("POST", f"/api/refunds/{rf2['refund_id']}/sync")
        bullet(f"财务再次同步（相同退款编号重发）-> {out['outcome']}，"
               f"馆方状态 {out['refund']['status']}，这笔退款对上了")
        rec = pay.must("GET", f"/api/pay/refunds/{rf2['refund_no']}")
        bullet(f"台账复核：仍只有这一条记录（被请求 {rec['request_count']} 次，"
               "只处理一次），终态不再变化")

        # ---- 7. 确认失败释放课时 ------------------------------------------
        banner("7. 确认退款失败才释放课时（在途课时不能承担新签到）")
        c.must("POST", "/api/family-accounts/FAM-LIN/batches", {
            "original_payment_no": "PAY-2026-1203",
            "session_count": 2, "unit_price_cents": 12000,
            "member_codes": ["小林", "小夏"], "route_ids": [rid],
            "valid_from": utc(now - timedelta(days=1)),
            "valid_to": utc(now + timedelta(days=180))}, 201)
        rf3 = c.must("POST", "/api/refunds", {
            "request_no": "REQ-0005", "original_payment_no": "PAY-2026-1203",
            "sessions": 1}, 201)
        bullet(f"批次丙 2 课时；退 1 课时受理：{rf3['refund_no']}，在途冻结")
        pay.must("POST", "/_control/outcome",
                 {"refund_no": rf3["refund_no"], "terminal": "failed"})
        out = sync_until_terminal(c, rf3["refund_id"])
        bullet(f"付款服务确认失败 -> {out['outcome']}，课时释放，"
               "批次丙恢复 2 课时可用")
        show_account(c, "FAM-LIN")

        # ---- 8. 重启馆方服务：状态延续，终局对账 ---------------------------
        banner("8. 重启馆方服务：课包/扣课/退款状态全部保留，并与付款台账对账")
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)
        httpd = make_server(str(db_path), "127.0.0.1", port,
                            pay_url=f"http://127.0.0.1:{pay_port}")
        th = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        c = Client(f"http://127.0.0.1:{httpd.server_address[1]}", "馆方")
        view = show_account(c, "FAM-LIN")
        bullet("逐笔对账（馆方退款状态 vs 付款服务台账）：")
        ledger = {r["refund_no"]: r
                  for r in pay.must("GET", "/api/pay/refunds")["refunds"]}
        ok = True
        for rf in view["refunds"]:
            rec = ledger.get(rf["refund_no"])
            match = (rec is not None and rec["status"] == rf["status"]
                     and rec["amount_cents"] == rf["amount_cents"])
            ok = ok and match
            bullet(f"  {rf['refund_no']}（请求号 {rf['request_no']}）：馆方 "
                   f"{rf['status']} / 台账 {rec['status'] if rec else '缺失'}，"
                   f"金额 {fen(rf['amount_cents'])} -> "
                   f"{'一致' if match else '不一致！'}")
        assert ok, "对账不一致"
        # 散客流程保持不变
        order = c.must("POST", "/api/orders", {
            "route_id": rid, "climber_code": "散客小赵", "trainer": "周"}, 201)
        bullet(f"散客开单不受影响：{order['order_no']}（不涉及课包扣费）")

        print("\n✅ 样例全部跑通：课包登记幂等、签到扣课原子、承担与重分配规则、")
        print("   退款受理/同步/失败释放、应答丢失后对账、重启延续。")
        return 0
    finally:
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=5)
        payd.shutdown()
        payd.server_close()
        pth.join(timeout=5)
        if not keep:
            import shutil
            for p in (db_path.parent, pay_db_path.parent):
                shutil.rmtree(p, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="家庭课包与退费样例")
    parser.add_argument("--db", default=None,
                        help="馆方数据库路径（默认临时目录，跑完即删）")
    parser.add_argument("--pay-db", default=None,
                        help="付款服务数据库路径（默认临时目录）")
    args = parser.parse_args()
    keep = bool(args.db or args.pay_db)
    tmp = tempfile.mkdtemp(prefix="coursepack-")
    db_path = Path(args.db) if args.db else Path(tmp) / "gym.db"
    pay_db_path = Path(args.pay_db) if args.pay_db else Path(tmp) / "pay.db"
    for p in (db_path, pay_db_path):
        for suffix in ("", "-wal", "-shm"):
            Path(str(p) + suffix).unlink(missing_ok=True)
        p.parent.mkdir(parents=True, exist_ok=True)
    return run(db_path, pay_db_path, keep)


if __name__ == "__main__":
    raise SystemExit(main())
