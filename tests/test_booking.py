"""HTTP-level tests for group classes: sessions, group bookings, multi-group
swap sheets and roster-based check-in.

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


def start_server(db_path: Path):
    httpd = make_server(str(db_path), "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever,
                             kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, thread, Client(f"http://127.0.0.1:{httpd.server_address[1]}")


class BookingBaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "booking_test.db"
        self.httpd, self.thread, self.c = start_server(self.db_path)
        self.now = datetime.now(timezone.utc)
        self.vid = self._seed_route()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def restart_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.httpd, self.thread, self.c = start_server(self.db_path)

    def _seed_route(self) -> int:
        c = self.c
        wid = c.must("POST", "/api/walls",
                     {"code": "W", "name": "测试墙"}, 201)["id"]
        pids = {}
        for code, name in [("A", "入口"), ("B", "中转"), ("D", "出口")]:
            pids[code] = c.must("POST", f"/api/walls/{wid}/platforms",
                                {"code": code, "name": name}, 201)["id"]
        hids = []
        for i in (1, 2):
            h = c.must("POST", f"/api/walls/{wid}/holes",
                       {"code": f"H{i}"}, 201)
            hids.append(h["id"])
            inst = c.must("POST", f"/api/holes/{h['id']}/install",
                          {"hold_code": f"hold-{i}"}, 201)
            c.must("POST", f"/api/installations/{inst['id']}/inspections",
                   {"result": "pass", "inspector": "t"}, 201)
        route = c.must("POST", "/api/routes", {
            "code": "R1", "name": "红线", "wall_id": wid,
            "entry_platform_id": pids["A"], "exit_platform_ids": [pids["D"]],
            "transitions": [
                {"code": "t1", "from_platform_id": pids["A"],
                 "to_platform_id": pids["B"], "hole_ids": [hids[0]]},
                {"code": "t2", "from_platform_id": pids["B"],
                 "to_platform_id": pids["D"], "hole_ids": [hids[1]]},
            ]}, 201)
        return route["current_version_id"]

    def make_session(self, start_off_min: float, dur_min: int = 60,
                     capacity: int = 4, trainer: str = "周教") -> dict:
        start = self.now + timedelta(minutes=start_off_min)
        end = start + timedelta(minutes=dur_min)
        return self.c.must("POST", "/api/sessions", {
            "route_version_id": self.vid, "trainer": trainer,
            "start_at": utc(start), "end_at": utc(end),
            "capacity": capacity}, 201)

    def book(self, session_id: int, members: list[str], leader: str | None = None) -> dict:
        body = {"session_id": session_id, "member_codes": members}
        if leader:
            body["leader_code"] = leader
        return self.c.must("POST", "/api/appointments", body, 201)


class TestSessionAndBooking(BookingBaseCase):
    def test_create_session_validations(self):
        st, d = self.c.post("/api/sessions",
                            {"route_version_id": 999999, "trainer": "t",
                             "start_at": utc(self.now + timedelta(days=1)),
                             "end_at": utc(self.now + timedelta(days=1, hours=1)),
                             "capacity": 2})
        self.assertEqual(st, 404)
        self.assertEqual(d["error"]["code"], "version_not_found")
        st, d = self.c.post("/api/sessions", {
            "route_version_id": self.vid, "trainer": "t",
            "start_at": utc(self.now + timedelta(days=1, hours=1)),
            "end_at": utc(self.now + timedelta(days=1)), "capacity": 2})
        self.assertEqual(st, 400)
        self.assertEqual(d["error"]["code"], "bad_time")
        st, d = self.c.post("/api/sessions", {
            "route_version_id": self.vid, "trainer": "t",
            "start_at": utc(self.now + timedelta(days=1)),
            "end_at": utc(self.now + timedelta(days=1, hours=1)), "capacity": 0})
        self.assertEqual(st, 400)
        self.assertEqual(d["error"]["code"], "bad_capacity")

    def test_booking_roster_and_capacity(self):
        s = self.make_session(60, capacity=2)
        a = self.book(s["session_id"], ["m1", "m2"], leader="m1")
        self.assertEqual(a["group_size"], 2)
        self.assertEqual(a["active_arrangement"]["seat_count"], 2)
        self.assertEqual(a["active_arrangement"]["source"], "booking")
        # full -> another group rejected, worst-case accounting visible
        st, d = self.c.post("/api/appointments",
                            {"session_id": s["session_id"], "member_codes": ["x"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "session_full")
        view = self.c.must("GET", f"/api/sessions/{s['session_id']}")
        self.assertEqual(view["seats"]["firm"], 2)
        self.assertEqual(view["seats"]["available_worst_case"], 0)
        roster = self.c.must("GET", f"/api/sessions/{s['session_id']}/roster")
        self.assertEqual(roster["roster_seat_total"], 2)
        self.assertEqual(roster["roster"][0]["member_codes"], ["m1", "m2"])

    def test_duplicate_member_in_roster_rejected(self):
        s = self.make_session(60, capacity=5)
        st, d = self.c.post("/api/appointments",
                            {"session_id": s["session_id"],
                             "member_codes": ["m1", "m1"]})
        self.assertEqual(st, 400)
        self.assertEqual(d["error"]["code"], "duplicate_member")

    def test_member_time_overlap_and_back_to_back(self):
        s1 = self.make_session(60, dur_min=60, capacity=5)
        # back-to-back: starts exactly when s1 ends
        s2 = self.make_session(120, dur_min=60, capacity=5)
        self.book(s1["session_id"], ["m1"])
        self.book(s2["session_id"], ["m1"])  # back-to-back allowed
        # overlapping session rejected
        s3 = self.make_session(90, dur_min=60, capacity=5)
        st, d = self.c.post("/api/appointments",
                            {"session_id": s3["session_id"], "member_codes": ["m1"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "member_time_conflict")
        self.assertEqual(d["error"]["details"]["member_code"], "m1")

    def test_cancel_must_be_before_start_and_releases_seats(self):
        s = self.make_session(0.05, dur_min=60, capacity=1)
        a = self.book(s["session_id"], ["m1"])
        st, _ = self.c.post("/api/appointments",
                            {"session_id": s["session_id"], "member_codes": ["m2"]})
        self.assertEqual(st, 409)  # full
        self.c.must("POST", f"/api/appointments/{a['appointment_id']}/cancel",
                    {"reason": "改期"}, 200)
        # seat released
        self.book(s["session_id"], ["m2"])
        av = self.c.must("GET", f"/api/appointments/{a['appointment_id']}")
        self.assertEqual(av["status"], "cancelled")
        self.assertIsNone(av["active_arrangement"])

    def test_booking_after_session_started_rejected(self):
        s = self.make_session(0.03, dur_min=60, capacity=5)
        time.sleep(2.2)
        st, d = self.c.post("/api/appointments",
                            {"session_id": s["session_id"], "member_codes": ["m1"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "session_already_started")


class TestSwapSheet(BookingBaseCase):
    def _two_full_sessions(self, off1=60, off2=130):
        s1 = self.make_session(off1, capacity=2)
        s2 = self.make_session(off2, capacity=2)
        a = self.book(s1["session_id"], ["m1", "m2"])
        b = self.book(s2["session_id"], ["m3", "m4"])
        return s1, s2, a, b

    def test_full_class_mutual_swap_end_to_end(self):
        s1, s2, a, b = self._two_full_sessions()
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [
                {"appointment_id": a["appointment_id"],
                 "preferences": [s2["session_id"]]},
                {"appointment_id": b["appointment_id"],
                 "preferences": [s1["session_id"]]},
            ]}, 201)
        self.assertTrue(res["created"])
        sheet = res["sheet"]
        swid = sheet["sheet_id"]
        self.assertEqual(sheet["progress"]["total"], 2)
        # original bookings remain valid while pending
        av = self.c.must("GET", f"/api/appointments/{a['appointment_id']}")
        self.assertEqual(av["active_arrangement"]["session"]["session_id"],
                         s1["session_id"])
        self.assertIsNotNone(av["pending_sheet"])

        # one appointment cannot join a second pending sheet
        st, d = self.c.post("/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [{"appointment_id": a["appointment_id"],
                        "preferences": [s2["session_id"]]}]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "appointment_already_in_swap")

        r1 = self.c.must(
            "POST",
            f"/api/swap-sheets/{swid}/entries/{a['appointment_id']}/reply",
            {"decision": "accepted", "responder": "m1"}, 200)
        self.assertEqual(r1["outcome"], "awaiting_others")
        # reply is immutable: resend returns the accepted result
        r1b = self.c.must(
            "POST",
            f"/api/swap-sheets/{swid}/entries/{a['appointment_id']}/reply",
            {"decision": "rejected"}, 200)
        self.assertTrue(r1b["duplicated"])
        self.assertEqual(r1b["accepted_reply"]["decision"], "accepted")

        r2 = self.c.must(
            "POST",
            f"/api/swap-sheets/{swid}/entries/{b['appointment_id']}/reply",
            {"decision": "accepted"}, 200)
        self.assertEqual(r2["outcome"], "effective")

        # arrangements swapped; old numbers void
        av2 = self.c.must("GET", f"/api/appointments/{a['appointment_id']}")
        self.assertEqual(av2["active_arrangement"]["session"]["session_id"],
                         s2["session_id"])
        self.assertEqual(av2["active_arrangement"]["source"], "swap")
        old_no = next(x["arr_no"] for x in av2["arrangements"]
                      if x["status"] == "void")
        st, d = self.c.post("/api/checkins",
                            {"arrangement_no": old_no, "member_code": "m1"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "arrangement_void")
        # rosters reflect the swap and still respect capacity
        r1roster = self.c.must("GET", f"/api/sessions/{s1['session_id']}/roster")
        self.assertEqual({e["appointment_id"] for e in r1roster["roster"]},
                         {b["appointment_id"]})
        self.assertEqual(r1roster["seats"]["firm"], 2)

    def test_rejection_fails_whole_sheet(self):
        s1, s2, a, b = self._two_full_sessions()
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [
                {"appointment_id": a["appointment_id"],
                 "preferences": [s2["session_id"]]},
                {"appointment_id": b["appointment_id"],
                 "preferences": [s1["session_id"]]}]}, 201)
        swid = res["sheet"]["sheet_id"]
        out = self.c.must(
            "POST",
            f"/api/swap-sheets/{swid}/entries/{a['appointment_id']}/reply",
            {"decision": "rejected"}, 200)
        self.assertEqual(out["outcome"], "sheet_failed")
        sv = self.c.must("GET", f"/api/swap-sheets/{swid}")
        self.assertEqual(sv["status"], "failed")
        self.assertEqual(sv["fail_reason"], "rejected")
        # both groups stay in original sessions, locks released
        for appt, sid in ((a, s1), (b, s2)):
            av = self.c.must("GET", f"/api/appointments/{appt['appointment_id']}")
            self.assertEqual(av["active_arrangement"]["session"]["session_id"],
                             sid["session_id"])
            self.assertIsNone(av["pending_sheet"])

    def test_no_swap_feasible_returns_result_without_persisting_sheet(self):
        s1 = self.make_session(60, capacity=1)
        s2 = self.make_session(130, capacity=1)
        self.book(s1["session_id"], ["m1"])
        # full target, nobody exchanges -> no feasible move
        a2 = self.book(s2["session_id"], ["m2"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [{"appointment_id": a2["appointment_id"],
                        "preferences": [s1["session_id"]]}]}, 200)
        self.assertFalse(res["created"])
        self.assertEqual(res["reason"], "no_swap_feasible")
        sheets = self.c.must("GET", "/api/swap-sheets")["swap_sheets"]
        self.assertNotIn("pending", [s["status"] for s in sheets])

    def test_preference_must_be_same_route_unstarted_other_session(self):
        s1 = self.make_session(60, capacity=4)
        # a second route/version
        wid = self.c.must("POST", "/api/walls",
                          {"code": "W2", "name": "墙2"}, 201)["id"]
        pa = self.c.must("POST", f"/api/walls/{wid}/platforms",
                         {"code": "A2"}, 201)["id"]
        pd = self.c.must("POST", f"/api/walls/{wid}/platforms",
                         {"code": "D2"}, 201)["id"]
        hh = self.c.must("POST", f"/api/walls/{wid}/holes",
                         {"code": "HZ"}, 201)["id"]
        inst = self.c.must("POST", f"/api/holes/{hh}/install",
                           {"hold_code": "z"}, 201)
        self.c.must("POST", f"/api/installations/{inst['id']}/inspections",
                    {"result": "pass"}, 201)
        other_route = self.c.must("POST", "/api/routes", {
            "code": "RX", "name": "别的线路", "wall_id": wid,
            "entry_platform_id": pa, "exit_platform_ids": [pd],
            "transitions": [{"code": "x", "from_platform_id": pa,
                             "to_platform_id": pd, "hole_ids": [hh]}]}, 201)
        other = self.c.must("POST", "/api/sessions", {
            "route_version_id": other_route["current_version_id"], "trainer": "t",
            "start_at": utc(self.now + timedelta(minutes=70)),
            "end_at": utc(self.now + timedelta(minutes=130)),
            "capacity": 4}, 201)
        a = self.book(s1["session_id"], ["m1"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [{"appointment_id": a["appointment_id"],
                        "preferences": [other["session_id"], s1["session_id"]]}]}, 200)
        self.assertFalse(res["created"])
        prefs = res["groups"][0]["preferences"]
        self.assertIn("different_route", prefs[0]["reasons"])
        self.assertIn("same_as_current", prefs[1]["reasons"])

    def test_deadline_is_clamped_and_expiry_releases_everything(self):
        s1 = self.make_session(0.1, dur_min=60, capacity=4)   # starts in ~6s
        s2 = self.make_session(70, capacity=4)
        a = self.book(s1["session_id"], ["m1"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(days=30)),
            "groups": [{"appointment_id": a["appointment_id"],
                        "preferences": [s2["session_id"]]}]}, 201)
        sheet = res["sheet"]
        self.assertEqual(sheet["deadline_at"], s1["start_at"])  # clamped
        time.sleep(6.5)
        # a write triggers the sweep
        self.c.must("POST", "/api/appointments",
                    {"session_id": s2["session_id"], "member_codes": ["z"]}, 201)
        sv = self.c.must("GET", f"/api/swap-sheets/{sheet['sheet_id']}")
        self.assertEqual(sv["status"], "failed")
        self.assertEqual(sv["fail_reason"], "expired")
        av = self.c.must("GET", f"/api/appointments/{a['appointment_id']}")
        self.assertIsNone(av["pending_sheet"])
        self.assertEqual(av["active_arrangement"]["session"]["session_id"],
                         s1["session_id"])

    def test_cancellation_while_pending_fails_sheet(self):
        s1, s2, a, b = self._two_full_sessions()
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [
                {"appointment_id": a["appointment_id"],
                 "preferences": [s2["session_id"]]},
                {"appointment_id": b["appointment_id"],
                 "preferences": [s1["session_id"]]}]}, 201)
        swid = res["sheet"]["sheet_id"]
        self.c.must("POST",
                    f"/api/appointments/{b['appointment_id']}/cancel", {}, 200)
        sv = self.c.must("GET", f"/api/swap-sheets/{swid}")
        self.assertEqual(sv["status"], "failed")
        self.assertEqual(sv["fail_reason"], "appointment_cancelled")

    def test_registration_order_tie_break_prefers_earlier_group(self):
        # target T has exactly one free seat; both groups want it
        t = self.make_session(300, capacity=2)
        self.book(t["session_id"], ["u1"])
        p = self.make_session(370, capacity=1)
        q = self.make_session(440, capacity=1)
        h1 = self.book(p["session_id"], ["h1"])
        h2 = self.book(q["session_id"], ["h2"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=10)),
            "groups": [
                {"appointment_id": h1["appointment_id"],
                 "preferences": [t["session_id"]]},
                {"appointment_id": h2["appointment_id"],
                 "preferences": [t["session_id"]]}]}, 201)
        moved = [e["appointment_id"] for e in res["sheet"]["entries"]]
        self.assertEqual(moved, [h1["appointment_id"]])

    def test_tie_break_uses_registration_order_not_request_order(self):
        # Same setup, but the later-registered group is listed first in the
        # request: registration order (appointment id) must still win.
        t = self.make_session(300, capacity=2)
        self.book(t["session_id"], ["u1"])
        p = self.make_session(370, capacity=1)
        q = self.make_session(440, capacity=1)
        h1 = self.book(p["session_id"], ["h1"])   # registered first
        h2 = self.book(q["session_id"], ["h2"])   # registered second
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=10)),
            "groups": [
                {"appointment_id": h2["appointment_id"],   # listed first
                 "preferences": [t["session_id"]]},
                {"appointment_id": h1["appointment_id"],
                 "preferences": [t["session_id"]]}]}, 201)
        moved = [e["appointment_id"] for e in res["sheet"]["entries"]]
        self.assertEqual(moved, [h1["appointment_id"]])
        # persisted entry ord reflects registration order
        self.assertEqual(res["sheet"]["entries"][0]["ord"], 0)

    def test_pending_sheet_seats_block_new_booking_under_worst_case(self):
        s1 = self.make_session(60, capacity=3)
        s2 = self.make_session(130, capacity=3)
        a = self.book(s1["session_id"], ["m1", "m2"])
        self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [{"appointment_id": a["appointment_id"],
                        "preferences": [s2["session_id"]]}]}, 201)
        self.book(s2["session_id"], ["f1"])  # firm 1, pending inflow 2
        st, d = self.c.post("/api/appointments",
                            {"session_id": s2["session_id"],
                             "member_codes": ["f2", "f3"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "session_full")


class TestCheckin(BookingBaseCase):
    def test_checkin_issues_training_order_and_is_idempotent(self):
        s = self.make_session(0.05, dur_min=60, capacity=4)
        a = self.book(s["session_id"], ["k1", "k2"])
        arr_no = a["active_arrangement"]["arr_no"]
        # before start
        st, d = self.c.post("/api/checkins",
                            {"arrangement_no": arr_no, "member_code": "k1"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "not_checkin_window")
        # unknown member
        st, d = self.c.post("/api/checkins",
                            {"arrangement_no": arr_no, "member_code": "zz"})
        self.assertEqual(st, 404)
        self.assertEqual(d["error"]["code"], "member_not_in_roster")
        time.sleep(3.5)
        chk = self.c.must("POST", "/api/checkins",
                          {"arrangement_no": arr_no, "member_code": "k1"}, 201)
        self.assertFalse(chk["duplicated"])
        self.assertEqual(chk["order"]["climber_code"], "k1")
        self.assertEqual(chk["order"]["trainer"], "周教")
        self.assertEqual(chk["order"]["route"]["version_id"], self.vid)
        order_id = chk["order"]["order_id"]
        # repeat -> original training order
        chk2 = self.c.must("POST", "/api/checkins",
                           {"arrangement_no": arr_no, "member_code": "k1"}, 201)
        self.assertTrue(chk2["duplicated"])
        self.assertEqual(chk2["order"]["order_id"], order_id)
        listed = self.c.must("GET", f"/api/checkins?session_id={s['session_id']}")
        self.assertEqual(len(listed["checkins"]), 1)

    def test_checkin_uses_void_arrangement_rejected_after_swap(self):
        s1 = self.make_session(60, capacity=2)
        s2 = self.make_session(130, capacity=2)
        a = self.book(s1["session_id"], ["m1", "m2"])
        b = self.book(s2["session_id"], ["m3", "m4"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [
                {"appointment_id": a["appointment_id"],
                 "preferences": [s2["session_id"]]},
                {"appointment_id": b["appointment_id"],
                 "preferences": [s1["session_id"]]}]}, 201)
        swid = res["sheet"]["sheet_id"]
        for appt in (a, b):
            self.c.must(
                "POST",
                f"/api/swap-sheets/{swid}/entries/{appt['appointment_id']}/reply",
                {"decision": "accepted"}, 200)
        old_no = next(x["arr_no"] for x in
                      self.c.must("GET", f"/api/appointments/{a['appointment_id']}")["arrangements"]
                      if x["status"] == "void")
        st, d = self.c.post("/api/checkins",
                            {"arrangement_no": old_no, "member_code": "m1"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "arrangement_void")


class TestRestartAndConcurrency(BookingBaseCase):
    def test_pending_sheet_survives_restart_and_then_effects(self):
        s1 = self.make_session(60, capacity=3)
        s2 = self.make_session(130, capacity=3)
        a = self.book(s1["session_id"], ["m1"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=2)),
            "groups": [{"appointment_id": a["appointment_id"],
                        "preferences": [s2["session_id"]]}]}, 201)
        swid = res["sheet"]["sheet_id"]
        self.restart_server()
        sv = self.c.must("GET", f"/api/swap-sheets/{swid}")
        self.assertEqual(sv["status"], "pending")
        out = self.c.must(
            "POST", f"/api/swap-sheets/{swid}/entries/{a['appointment_id']}/reply",
            {"decision": "accepted"}, 200)
        self.assertEqual(out["outcome"], "effective")
        av = self.c.must("GET", f"/api/appointments/{a['appointment_id']}")
        self.assertEqual(av["active_arrangement"]["session"]["session_id"],
                         s2["session_id"])

    def test_expired_sheet_swept_on_restart_does_not_hold_seats(self):
        s1 = self.make_session(0.08, dur_min=60, capacity=2)
        s2 = self.make_session(130, capacity=2)
        a = self.book(s1["session_id"], ["m1", "m2"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(seconds=3)),
            "groups": [{"appointment_id": a["appointment_id"],
                        "preferences": [s2["session_id"]]}]}, 201)
        swid = res["sheet"]["sheet_id"]
        time.sleep(4)
        self.restart_server()  # startup sweep must expire the sheet
        sv = self.c.must("GET", f"/api/swap-sheets/{swid}")
        self.assertEqual(sv["status"], "failed")
        self.assertEqual(sv["fail_reason"], "expired")
        av = self.c.must("GET", f"/api/appointments/{a['appointment_id']}")
        self.assertIsNone(av["pending_sheet"])

    def test_concurrent_bookings_over_capacity_single_winner(self):
        s = self.make_session(60, capacity=1)

        def book(_):
            return self.c.request("POST", "/api/appointments",
                                  {"session_id": s["session_id"],
                                   "member_codes": [f"m{_}"]})

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(book, range(8)))
        wins = [d for st, d in results if st == 201]
        self.assertEqual(len(wins), 1, results)
        for st, d in results:
            if st != 201:
                self.assertEqual(st, 409)
                self.assertEqual(d["error"]["code"], "session_full")

    def test_concurrent_replies_only_last_triggers_effective_once(self):
        s1 = self.make_session(60, capacity=2)
        s2 = self.make_session(130, capacity=2)
        a = self.book(s1["session_id"], ["m1", "m2"])
        b = self.book(s2["session_id"], ["m3", "m4"])
        res = self.c.must("POST", "/api/swap-sheets", {
            "deadline_at": utc(self.now + timedelta(hours=12)),
            "groups": [
                {"appointment_id": a["appointment_id"],
                 "preferences": [s2["session_id"]]},
                {"appointment_id": b["appointment_id"],
                 "preferences": [s1["session_id"]]}]}, 201)
        swid = res["sheet"]["sheet_id"]
        self.c.must(
            "POST", f"/api/swap-sheets/{swid}/entries/{a['appointment_id']}/reply",
            {"decision": "accepted"}, 200)

        def reply(_):
            return self.c.request(
                "POST",
                f"/api/swap-sheets/{swid}/entries/{b['appointment_id']}/reply",
                {"decision": "accepted"})

        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(reply, range(6)))
        self.assertTrue(all(st == 200 for st, _ in results), results)
        # Exactly one request performs the effective move; the rest are
        # idempotent resends returning the already-accepted reply.
        effective = [d for _, d in results if d.get("outcome") == "effective"]
        duplicated = [d for _, d in results if d.get("duplicated")]
        self.assertEqual(len(effective), 1, results)
        self.assertEqual(len(duplicated), 5, results)
        sv = self.c.must("GET", f"/api/swap-sheets/{swid}")
        self.assertEqual(sv["status"], "effective")
        # exactly one new active arrangement per moved appointment
        for appt, sid in ((a, s2), (b, s1)):
            av = self.c.must("GET", f"/api/appointments/{appt['appointment_id']}")
            self.assertEqual(av["active_arrangement"]["session"]["session_id"],
                             sid["session_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
