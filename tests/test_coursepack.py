"""HTTP-level tests for family course packages: batch registration, paid-class
check-in debits, refund acceptance rules and payment-service synchronisation.

Run from /workspace:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from climbgym.paysim import make_server as make_pay_server  # noqa: E402
from climbgym.server import make_server  # noqa: E402


def utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def request(self, method: str, path: str, body=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"} if data else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=None):
        return self.request("POST", path, body if body is not None else {})

    def must(self, method, path, body=None, expected=200):
        st, data = self.request(method, path, body)
        if st != expected:
            raise AssertionError(
                f"{method} {path}: expected {expected}, got {st}\n"
                f"{json.dumps(data, ensure_ascii=False, indent=2)[:2500]}")
        return data


def start_gym(db_path: Path, pay_url: str | None):
    httpd = make_server(str(db_path), "127.0.0.1", 0, pay_url=pay_url)
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, thread, Client(f"http://127.0.0.1:{httpd.server_address[1]}")


def start_paysim(db_path: Path, settle_ms: int = 0):
    httpd = make_pay_server(str(db_path), "127.0.0.1", 0, settle_ms=settle_ms)
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, thread, Client(f"http://127.0.0.1:{httpd.server_address[1]}")


class CoursepackBaseCase(unittest.TestCase):
    SETTLE_MS = 0  # 默认付款服务立即进入终态；需要 processing 的子类覆盖

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.gym_db = Path(self.tmp.name) / "gym.db"
        self.pay_db = Path(self.tmp.name) / "pay.db"
        self.payd, self.pay_thread, self.pay = start_paysim(
            self.pay_db, settle_ms=self.SETTLE_MS)
        self.httpd, self.thread, self.c = start_gym(self.gym_db, self.pay.base)
        self.now = datetime.now(timezone.utc)
        self.rid, self.vid = self._seed_route()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.payd.shutdown()
        self.payd.server_close()
        self.pay_thread.join(timeout=5)
        self.tmp.cleanup()

    def restart_gym(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.httpd, self.thread, self.c = start_gym(self.gym_db, self.pay.base)

    # -- seeds ---------------------------------------------------------------
    def _seed_route(self):
        c = self.c
        wid = c.must("POST", "/api/walls", {"code": "W", "name": "墙"}, 201)["id"]
        pids = {}
        for code in ("A", "B", "D"):
            pids[code] = c.must("POST", f"/api/walls/{wid}/platforms",
                                {"code": code}, 201)["id"]
        hids = []
        for i in (1, 2):
            h = c.must("POST", f"/api/walls/{wid}/holes",
                       {"code": f"H{i}"}, 201)
            hids.append(h["id"])
            inst = c.must("POST", f"/api/holes/{h['id']}/install",
                          {"hold_code": f"hold-{i}"}, 201)
            c.must("POST", f"/api/installations/{inst['id']}/inspections",
                   {"result": "pass"}, 201)
        route = c.must("POST", "/api/routes", {
            "code": "R1", "name": "红线", "wall_id": wid,
            "entry_platform_id": pids["A"], "exit_platform_ids": [pids["D"]],
            "transitions": [
                {"code": "t1", "from_platform_id": pids["A"],
                 "to_platform_id": pids["B"], "hole_ids": [hids[0]]},
                {"code": "t2", "from_platform_id": pids["B"],
                 "to_platform_id": pids["D"], "hole_ids": [hids[1]]},
            ]}, 201)
        return route["id"], route["current_version_id"]

    def make_session(self, start_off_min: float, *, paid: bool = True,
                     capacity: int = 8, dur_min: int = 60) -> dict:
        start = self.now + timedelta(minutes=start_off_min)
        body = {"route_version_id": self.vid, "trainer": "周教",
                "start_at": utc(start),
                "end_at": utc(start + timedelta(minutes=dur_min)),
                "capacity": capacity}
        if paid:
            body["paid"] = True
        return self.c.must("POST", "/api/sessions", body, 201)

    def make_family(self, code: str = "FAM-1") -> dict:
        return self.c.must("POST", "/api/family-accounts",
                           {"code": code, "name": "林家"}, 201)

    def register_batch(self, family: str, payment_no: str, sessions: int,
                       *, price: int = 12000, members=("m1", "m2"),
                       routes=None, valid_from=None, valid_to=None,
                       expected=201) -> dict:
        body = {
            "original_payment_no": payment_no,
            "session_count": sessions,
            "unit_price_cents": price,
            "member_codes": list(members),
            "route_ids": routes if routes is not None else [self.rid],
            "valid_from": valid_from or utc(self.now - timedelta(days=30)),
            "valid_to": valid_to or utc(self.now + timedelta(days=300)),
        }
        return self.c.must(
            "POST", f"/api/family-accounts/{family}/batches", body, expected)

    def book(self, session_id: int, members: list[str]) -> dict:
        return self.c.must("POST", "/api/appointments",
                           {"session_id": session_id, "member_codes": members},
                           201)

    def live_session_with_booking(self, members=("m1", "m2"), **kw):
        """付费班 + 整组预约，并等进入签到窗口。返回 (session, arr_no)。"""
        s = self.make_session(0.05, **kw)
        a = self.book(s["session_id"], list(members))
        time.sleep(3.5)
        return s, a["active_arrangement"]["arr_no"]

    def family_view(self, code: str = "FAM-1") -> dict:
        return self.c.must("GET", f"/api/family-accounts/{code}")

    def batch_of(self, view: dict, payment_no: str) -> dict:
        return next(b for b in view["batches"]
                    if b["original_payment_no"] == payment_no)


class TestFamilyAndBatch(CoursepackBaseCase):
    def test_family_create_and_duplicate(self):
        fam = self.make_family()
        self.assertEqual(fam["code"], "FAM-1")
        st, d = self.c.post("/api/family-accounts", {"code": "FAM-1"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "family_exists")
        st, d = self.c.post("/api/family-accounts", {"code": "  "})
        self.assertEqual(st, 400)

    def test_batch_validation(self):
        self.make_family()
        st, d = self.c.post("/api/family-accounts/FAM-1/batches", {
            "original_payment_no": "P1", "session_count": 0,
            "unit_price_cents": 100, "member_codes": ["m1"],
            "route_ids": [self.rid],
            "valid_from": "2026-01-01 00:00:00",
            "valid_to": "2026-12-01 00:00:00"})
        self.assertEqual((st, d["error"]["code"]), (400, "bad_sessions"))
        st, d = self.c.post("/api/family-accounts/FAM-1/batches", {
            "original_payment_no": "P1", "session_count": 5,
            "unit_price_cents": -1, "member_codes": ["m1"],
            "route_ids": [self.rid],
            "valid_from": "2026-01-01 00:00:00",
            "valid_to": "2026-12-01 00:00:00"})
        self.assertEqual((st, d["error"]["code"]), (400, "bad_price"))
        st, d = self.c.post("/api/family-accounts/FAM-1/batches", {
            "original_payment_no": "P1", "session_count": 5,
            "unit_price_cents": 100, "member_codes": ["m1"],
            "route_ids": [999],
            "valid_from": "2026-01-01 00:00:00",
            "valid_to": "2026-12-01 00:00:00"})
        self.assertEqual((st, d["error"]["code"]), (404, "route_not_found"))
        st, d = self.c.post("/api/family-accounts/FAM-1/batches", {
            "original_payment_no": "P1", "session_count": 5,
            "unit_price_cents": 100, "member_codes": ["m1"],
            "route_ids": [self.rid],
            "valid_from": "2026-12-01 00:00:00",
            "valid_to": "2026-01-01 00:00:00"})
        self.assertEqual((st, d["error"]["code"]), (400, "bad_time"))
        st, d = self.c.post("/api/family-accounts/NOPE/batches", {
            "original_payment_no": "P1", "session_count": 5,
            "unit_price_cents": 100, "member_codes": ["m1"],
            "route_ids": [self.rid],
            "valid_from": "2026-01-01 00:00:00",
            "valid_to": "2026-12-01 00:00:00"})
        self.assertEqual((st, d["error"]["code"]), (404, "family_not_found"))

    def test_batch_idempotent_replay_and_conflict(self):
        self.make_family()
        b1 = self.register_batch("FAM-1", "PAY-1", 10)
        self.assertEqual(b1["batch_no"], "PB-0001")
        self.assertEqual(b1["remaining_sessions"], 10)
        # 原样重送 -> 200 取回原登记
        b2 = self.register_batch("FAM-1", "PAY-1", 10, expected=200)
        self.assertTrue(b2["duplicated"])
        self.assertEqual(b2["batch_no"], "PB-0001")
        # 同编号不同内容 -> 409
        st, d = self.c.post("/api/family-accounts/FAM-1/batches", {
            "original_payment_no": "PAY-1", "session_count": 11,
            "unit_price_cents": 12000, "member_codes": ["m1", "m2"],
            "route_ids": [self.rid],
            "valid_from": utc(self.now - timedelta(days=30)),
            "valid_to": utc(self.now + timedelta(days=300))})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "payment_no_conflict")
        # 另一家庭也不能复用该付款编号
        self.make_family("FAM-2")
        st, d = self.c.post("/api/family-accounts/FAM-2/batches", {
            "original_payment_no": "PAY-1", "session_count": 10,
            "unit_price_cents": 12000, "member_codes": ["m1", "m2"],
            "route_ids": [self.rid],
            "valid_from": utc(self.now - timedelta(days=30)),
            "valid_to": utc(self.now + timedelta(days=300))})
        self.assertEqual(st, 200)  # 内容完全一致 -> 仍是同一笔登记的幂等重送
        st, d = self.c.post("/api/family-accounts/FAM-2/batches", {
            "original_payment_no": "PAY-1", "session_count": 9,
            "unit_price_cents": 12000, "member_codes": ["m1", "m2"],
            "route_ids": [self.rid],
            "valid_from": utc(self.now - timedelta(days=30)),
            "valid_to": utc(self.now + timedelta(days=300))})
        self.assertEqual((st, d["error"]["code"]), (409, "payment_no_conflict"))


class TestPaidCheckin(CoursepackBaseCase):
    def test_paid_checkin_deducts_and_resend_returns_original(self):
        self.make_family()
        self.register_batch("FAM-1", "PAY-1", 2)
        s, arr_no = self.live_session_with_booking(("m1", "m2", "m3"))
        # 预约本身不扣课
        self.assertEqual(self.family_view()["totals"]["debited_sessions"], 0)

        chk = self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"}, 201)
        self.assertFalse(chk["duplicated"])
        self.assertEqual(chk["debit"]["member_code"], "m1")
        self.assertEqual(chk["debit"]["route_id"], self.rid)
        debit_no = chk["debit"]["debit_no"]

        # 重送（即使带上别的家庭账户）取回原结果
        chk2 = self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"}, 201)
        self.assertTrue(chk2["duplicated"])
        self.assertEqual(chk2["debit"]["debit_no"], debit_no)
        self.assertEqual(chk2["order"]["order_id"], chk["order"]["order_id"])

        view = self.family_view()
        self.assertEqual(view["totals"]["debited_sessions"], 1)
        # 1 笔扣课锁住了该批 1 课时（还可退 1）
        self.assertEqual(self.batch_of(view, "PAY-1")["committed_sessions"], 1)
        self.assertEqual(self.batch_of(view, "PAY-1")["max_refundable_now"], 1)
        self.assertEqual(view["debits"][0]["checkin_no"],
                         chk["checkin"]["checkin_no"])

        # 第二人扣第二课时；第三人没有可用课时 -> 409，可稍后再试
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m2",
            "family_account": "FAM-1"}, 201)
        st, d = self.c.post("/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m3",
            "family_account": "FAM-1"})
        self.assertEqual((st, d["error"]["code"]), (409, "no_usable_sessions"))
        # 失败不留下签到/训练单/扣课：补足课时后重试成功
        self.register_batch("FAM-1", "PAY-2", 1, members=("m3",))
        chk3 = self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m3",
            "family_account": "FAM-1"}, 201)
        self.assertFalse(chk3["duplicated"])
        self.assertEqual(self.family_view()["totals"]["debited_sessions"], 3)

    def test_paid_checkin_requires_known_family(self):
        self.make_family()
        self.register_batch("FAM-1", "PAY-1", 2)
        s, arr_no = self.live_session_with_booking(("m1",))
        st, d = self.c.post("/api/checkins",
                            {"arrangement_no": arr_no, "member_code": "m1"})
        self.assertEqual((st, d["error"]["code"]), (400, "missing_fields"))
        st, d = self.c.post("/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "GHOST"})
        self.assertEqual((st, d["error"]["code"]), (404, "family_not_found"))

    def test_batch_applicability_member_route_window(self):
        self.make_family()
        # 只适用 m9、且有效时段不覆盖现在 -> 不能承担 m1 的扣课
        self.register_batch("FAM-1", "PAY-OLD", 3, members=("m9",),
                            valid_from=utc(self.now - timedelta(days=60)),
                            valid_to=utc(self.now - timedelta(days=30)))
        s, arr_no = self.live_session_with_booking(("m1",))
        st, d = self.c.post("/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"})
        self.assertEqual((st, d["error"]["code"]), (409, "no_usable_sessions"))
        # 登记适用批次后重试成功
        self.register_batch("FAM-1", "PAY-OK", 1)
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"}, 201)

    def test_free_session_and_walkin_unchanged(self):
        s = self.make_session(0.05, paid=False)
        a = self.book(s["session_id"], ["w1"])
        time.sleep(3.5)
        chk = self.c.must("POST", "/api/checkins", {
            "arrangement_no": a["active_arrangement"]["arr_no"],
            "member_code": "w1"}, 201)
        self.assertNotIn("debit", chk)
        order = self.c.must("POST", "/api/orders", {
            "route_id": self.rid, "climber_code": "散客", "trainer": "周"}, 201)
        self.assertEqual(order["status"], "active")
        self.assertEqual(self.c.must("GET", "/api/family-accounts")["families"],
                         [])


class TestRefundRules(CoursepackBaseCase):
    def test_xiaolin_reallocation_example(self):
        """小林的课当时甲、乙各可承担一课时：退甲时改由乙承担。"""
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", 1)
        self.register_batch("FAM-1", "PAY-B", 1)
        s, arr_no = self.live_session_with_booking(("m1",))
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"}, 201)
        view = self.family_view()
        # 两批各自最多还可退 1（对方可承担那笔扣课）
        self.assertEqual(self.batch_of(view, "PAY-A")["max_refundable_now"], 1)
        self.assertEqual(self.batch_of(view, "PAY-B")["max_refundable_now"], 1)

        rf = self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 1}, 201)
        self.assertEqual(rf["status"], "pending")
        self.assertEqual(rf["amount_cents"], 12000)
        # 在途期间：甲冻结 1 课时，乙的课时必须留给那笔扣课 -> 都不可再退
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-A")["inflight_sessions"], 1)
        self.assertEqual(self.batch_of(view, "PAY-A")["max_refundable_now"], 0)
        self.assertEqual(self.batch_of(view, "PAY-B")["max_refundable_now"], 0)

        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "success")
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-A")["refunded_sessions"], 1)
        self.assertEqual(self.batch_of(view, "PAY-A")["remaining_sessions"], 0)
        self.assertEqual(self.batch_of(view, "PAY-B")["max_refundable_now"], 0)
        # 终态后再同步：不再打扰付款服务
        again = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(again["outcome"], "already_success")
        ledger = self.pay.must("GET", "/api/pay/refunds")["refunds"]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["request_count"], 1)

    def test_refund_rejected_when_alternative_not_applicable(self):
        """乙只供其他成员使用时，甲承担的那课时不能退。"""
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", 1)
        self.register_batch("FAM-1", "PAY-B", 5, members=("m2",))
        s, arr_no = self.live_session_with_booking(("m1",))
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"}, 201)
        st, d = self.c.post("/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 1})
        self.assertEqual((st, d["error"]["code"]), (409, "refund_not_coverable"))
        self.assertEqual(d["error"]["details"]["max_refundable_now"], 0)

    def test_late_registered_batch_cannot_cover_earlier_debit(self):
        """后来登记的批次即使可用时段追溯到过去，也不能承担此前的签到。"""
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", 1)
        s, arr_no = self.live_session_with_booking(("m1",))
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"}, 201)
        time.sleep(1.2)  # 跨过秒边界，确保登记时刻晚于扣课发生时刻
        # 乙批次现在才登记，但可用时段追溯到扣课之前
        self.register_batch(
            "FAM-1", "PAY-B", 5,
            valid_from=utc(datetime.now(timezone.utc) - timedelta(days=30)))
        view = self.family_view()
        # 乙不能承担此前签到 -> 甲那课时退不了；乙自己没有负担，全额可退
        self.assertEqual(self.batch_of(view, "PAY-A")["max_refundable_now"], 0)
        self.assertEqual(self.batch_of(view, "PAY-B")["max_refundable_now"], 5)
        st, d = self.c.post("/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 1})
        self.assertEqual((st, d["error"]["code"]), (409, "refund_not_coverable"))
        # 乙可以正常退
        self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-2", "original_payment_no": "PAY-B",
            "sessions": 5}, 201)

    def test_refund_exceeds_available(self):
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", 2)
        st, d = self.c.post("/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 3})
        self.assertEqual((st, d["error"]["code"]),
                         (409, "refund_exceeds_available"))
        st, d = self.c.post("/api/refunds", {
            "request_no": "REQ-2", "original_payment_no": "NOPE",
            "sessions": 1})
        self.assertEqual((st, d["error"]["code"]), (404, "payment_not_found"))
        st, d = self.c.post("/api/refunds", {
            "request_no": "REQ-3", "original_payment_no": "PAY-A",
            "sessions": 0})
        self.assertEqual((st, d["error"]["code"]), (400, "bad_sessions"))

    def test_refund_request_no_idempotency_and_conflict(self):
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", 5)
        r1 = self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 2}, 201)
        r2 = self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 2}, 200)
        self.assertTrue(r2["duplicated"])
        self.assertEqual(r2["refund_no"], r1["refund_no"])
        st, d = self.c.post("/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 3})
        self.assertEqual((st, d["error"]["code"]),
                         (409, "refund_request_conflict"))

    def test_inflight_blocks_checkin_and_failure_releases(self):
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", 2)
        self.make_family("FAM-2")
        self.register_batch("FAM-2", "PAY-X", 2, members=("m3",))
        s, arr_no = self.live_session_with_booking(("m1", "m2", "m3"))
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m1",
            "family_account": "FAM-1"}, 201)
        rf = self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 1}, 201)
        # 在途课时不能承担新签到：m2 现在签不了（2 课时 - 1 在途 = 1，已被 m1 占用）
        st, d = self.c.post("/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m2",
            "family_account": "FAM-1"})
        self.assertEqual((st, d["error"]["code"]), (409, "no_usable_sessions"))
        # 等待付款服务期间，其他家庭照常签到、申请退款
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m3",
            "family_account": "FAM-2"}, 201)
        self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-X", "original_payment_no": "PAY-X",
            "sessions": 1}, 201)
        # 确认失败 -> 课时释放，m2 可以签了
        self.pay.must("POST", "/_control/outcome",
                      {"refund_no": rf["refund_no"], "terminal": "failed"})
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["refund"]["status"], "failed")
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-A")["remaining_sessions"], 2)
        self.c.must("POST", "/api/checkins", {
            "arrangement_no": arr_no, "member_code": "m2",
            "family_account": "FAM-1"}, 201)

    def test_expired_batch_still_refundable(self):
        self.make_family()
        # 有效时段整个在过去：课包已到期，但尚能退的课时仍可退
        self.register_batch(
            "FAM-1", "PAY-OLD", 3,
            valid_from=utc(self.now - timedelta(days=60)),
            valid_to=utc(self.now - timedelta(days=1)))
        rf = self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-OLD",
            "sessions": 3}, 201)
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "success")
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-OLD")["refunded_sessions"], 3)


class TestPaymentSync(CoursepackBaseCase):
    def _family_with_refund(self, sessions=2, refund_sessions=1):
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", sessions)
        return self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": refund_sessions}, 201)

    def test_lost_first_response_then_reconcile(self):
        """退款已到账但首个应答丢失：保持待确认，再同步对上同一笔。"""
        rf = self._family_with_refund(sessions=2, refund_sessions=1)
        # 付款服务处理下一笔请求但丢弃应答
        self.pay.must("POST", "/_control/drop", {"count": 1})
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "unconfirmed")
        self.assertEqual(out["refund"]["status"], "pending")
        # 课时仍在途（既不多退也不多放）
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-A")["inflight_sessions"], 1)
        self.assertEqual(self.batch_of(view, "PAY-A")["refunded_sessions"], 0)
        # 付款服务台账：该笔已按约定处理一次，且已是终态
        ledger = self.pay.must("GET", "/api/pay/refunds")["refunds"]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["refund_no"], rf["refund_no"])
        self.assertEqual(ledger[0]["status"], "success")
        # 财务再次同步：取回该笔当前状态，对上账
        out2 = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out2["outcome"], "success")
        self.assertEqual(out2["refund"]["status"], "success")
        self.assertEqual(out2["refund"]["sync_count"], 2)
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-A")["refunded_sessions"], 1)
        self.assertEqual(self.batch_of(view, "PAY-A")["inflight_sessions"], 0)
        # 台账仍只有一条记录（相同退款编号只处理一次）
        ledger = self.pay.must("GET", "/api/pay/refunds")["refunds"]
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]["request_count"], 2)
        self.assertEqual(ledger[0]["amount_cents"], 12000)

    def test_payment_unreachable_then_recover(self):
        rf = self._family_with_refund()
        # 指向一个无人监听的端口：请求失败 -> 仍待确认
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.httpd, self.thread, self.c = start_gym(
            self.gym_db, "http://127.0.0.1:9")  # 9 端口（discard）无人监听
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "unconfirmed")
        self.assertEqual(out["refund"]["status"], "pending")
        # 恢复正确地址后同步成功
        self.restart_gym()
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "success")

    def test_concurrent_syncs_settle_exactly_once(self):
        rf = self._family_with_refund(sessions=3, refund_sessions=2)
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(
                lambda _: self.c.post(f"/api/refunds/{rf['refund_id']}/sync"),
                range(8)))
        self.assertTrue(all(st == 200 for st, _ in results))
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-A")["refunded_sessions"], 2)
        self.assertEqual(self.batch_of(view, "PAY-A")["inflight_sessions"], 0)
        refund = self.c.must("GET", f"/api/refunds/{rf['refund_id']}")
        self.assertEqual(refund["status"], "success")
        # 付款服务侧只有一条记录；馆方只结算了一次
        ledger = self.pay.must("GET", "/api/pay/refunds")["refunds"]
        self.assertEqual(len(ledger), 1)
        ops = self.c.must("GET", "/api/ops?limit=500")["operations"]
        self.assertEqual(
            sum(1 for o in ops if o["op"] == "refund_success"), 1)

    def test_restart_keeps_pending_refund(self):
        rf = self._family_with_refund()
        self.restart_gym()
        refund = self.c.must("GET", f"/api/refunds/{rf['refund_id']}")
        self.assertEqual(refund["status"], "pending")
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "success")
        view = self.family_view()
        self.assertEqual(self.batch_of(view, "PAY-A")["refunded_sessions"], 1)

    def test_payment_not_configured(self):
        rf = self._family_with_refund()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.httpd, self.thread, self.c = start_gym(self.gym_db, None)
        st, d = self.c.post(f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual((st, d["error"]["code"]),
                         (503, "payment_not_configured"))

    def test_paysim_param_conflict_rejected(self):
        # 相同退款编号、不同金额 -> 付款服务拒绝（直接打付款服务验证契约）
        r1 = self.pay.must("POST", "/api/pay/refunds", {
            "refund_no": "RF-X", "original_payment_no": "P1",
            "amount_cents": 100}, 201)
        self.assertEqual(r1["status"], "success")  # settle_ms=0
        st, d = self.pay.post("/api/pay/refunds", {
            "refund_no": "RF-X", "original_payment_no": "P1",
            "amount_cents": 200})
        self.assertEqual((st, d["error"]["code"]),
                         (409, "refund_param_conflict"))
        again = self.pay.must("POST", "/api/pay/refunds", {
            "refund_no": "RF-X", "original_payment_no": "P1",
            "amount_cents": 100}, 200)
        self.assertEqual(again["status"], "success")


class TestPaymentProcessing(CoursepackBaseCase):
    SETTLE_MS = 1500  # 付款服务 1.5 秒后才进入终态

    def test_processing_then_terminal(self):
        self.make_family()
        self.register_batch("FAM-1", "PAY-A", 2)
        rf = self.c.must("POST", "/api/refunds", {
            "request_no": "REQ-1", "original_payment_no": "PAY-A",
            "sessions": 1}, 201)
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "processing")
        self.assertEqual(out["refund"]["status"], "pending")
        time.sleep(1.8)
        out = self.c.must("POST", f"/api/refunds/{rf['refund_id']}/sync")
        self.assertEqual(out["outcome"], "success")
        self.assertEqual(out["refund"]["status"], "success")


if __name__ == "__main__":
    unittest.main()
