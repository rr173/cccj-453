"""HTTP-level tests for rescue dispatch (救援派工).

Run from /workspace:

    python3 -m unittest tests.test_rescue -v
    python3 -m unittest discover -s tests -v

The suite spins up the real ThreadingHTTPServer on an ephemeral port with a
temporary SQLite file per test, exactly like tests/test_climbgym.py.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from climbgym.server import make_server  # noqa: E402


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


def seed_rescue_world(c: Client) -> dict:
    """Redundant graph so the claim double-result gate allows every walk used
    by the rescue scenarios, plus a second direct-exit route for in-place
    alternatives and two teams / five numbered equipment pieces."""
    wall = c.must("POST", "/api/walls",
                  {"code": "W-RESCUE", "name": "救援测试墙"}, expected=201)
    wid = wall["id"]
    codes = ["A", "B", "C", "F", "D", "X", "P", "Y"]
    P = {}
    for code in codes:
        P[code] = c.must("POST", f"/api/walls/{wid}/platforms",
                        {"code": code, "name": f"台-{code}"}, expected=201)["id"]

    hcodes = [f"H{i}" for i in range(1, 13)]
    H = {hc: c.must("POST", f"/api/walls/{wid}/holes",
                    {"code": hc}, expected=201)["id"] for hc in hcodes}
    I = {}
    for i, hc in enumerate(hcodes, start=1):
        row = c.must("POST", f"/api/holes/{H[hc]}/install",
                     {"hold_code": f"HOLD-{i:02d}"}, expected=201)
        I[i] = row["id"]
        c.must("POST", f"/api/installations/{row['id']}/inspections",
               {"result": "pass", "inspector": "tester"}, expected=201)

    r1 = c.must("POST", "/api/routes", {
        "code": "R1-RESCUE", "name": "救援红线", "wall_id": wid,
        "entry_platform_id": P["A"], "exit_platform_ids": [P["D"]],
        "transitions": [
            {"code": "t1 A-B", "from_platform_id": P["A"],
             "to_platform_id": P["B"], "hole_ids": [H["H1"]]},
            {"code": "t2 B-D", "from_platform_id": P["B"],
             "to_platform_id": P["D"], "hole_ids": [H["H2"]]},
            {"code": "t3 A-C", "from_platform_id": P["A"],
             "to_platform_id": P["C"], "hole_ids": [H["H3"]]},
            {"code": "t4 C-D", "from_platform_id": P["C"],
             "to_platform_id": P["D"], "hole_ids": [H["H4"]]},
            {"code": "t5 A-F", "from_platform_id": P["A"],
             "to_platform_id": P["F"], "hole_ids": [H["H5"]]},
            {"code": "t6 F-D", "from_platform_id": P["F"],
             "to_platform_id": P["D"], "hole_ids": [H["H6"]]},
            {"code": "t7 C-F", "from_platform_id": P["C"],
             "to_platform_id": P["F"], "hole_ids": [H["H7"]]},
            {"code": "t8 F-C", "from_platform_id": P["F"],
             "to_platform_id": P["C"], "hole_ids": [H["H8"]]},
        ]}, expected=201)

    r2 = c.must("POST", "/api/routes", {
        "code": "R2-INPLACE", "name": "原地确认线", "wall_id": wid,
        "entry_platform_id": P["X"], "exit_platform_ids": [P["Y"]],
        "transitions": [
            {"code": "z1 X-Y", "from_platform_id": P["X"],
             "to_platform_id": P["Y"], "hole_ids": [H["H9"]]},
            {"code": "z2 X-P", "from_platform_id": P["X"],
             "to_platform_id": P["P"], "hole_ids": [H["H10"]]},
            {"code": "z3 P-Y", "from_platform_id": P["P"],
             "to_platform_id": P["Y"], "hole_ids": [H["H11"]]},
        ]}, expected=201)

    tids = {t["code"]: t["transition_id"]
            for v in r1["versions"] for t in v["transitions"]}
    zids = {t["code"]: t["transition_id"]
            for v in r2["versions"] for t in v["transitions"]}

    rt1 = c.must("POST", "/api/rescue/teams", {
        "team_no": "RT-01", "name": "山鹰救援队", "leader": "高峰",
        "members": ["高峰", "林溪", "阿力"], "contact": "138-0000-0001"},
        expected=201)
    rt2 = c.must("POST", "/api/rescue/teams", {
        "team_no": "RT-02", "name": "雪峰救援队", "leader": "沈冰",
        "members": ["沈冰", "石磊"]}, expected=201)

    eq1 = c.must("POST", "/api/rescue/equipment", {
        "equip_no": "EQ-001", "name": "主救援绳组", "kind": "rope",
        "covers": [{"platform_id": P["A"], "exit_platform_id": P["D"]}]},
        expected=201)
    eq2 = c.must("POST", "/api/rescue/equipment", {
        "equip_no": "EQ-002", "name": "便携担架", "kind": "stretcher",
        "covers": [{"platform_id": P["B"], "exit_platform_id": P["D"]}]},
        expected=201)
    eq3 = c.must("POST", "/api/rescue/equipment", {
        "equip_no": "EQ-003", "name": "备用绳组", "kind": "rope",
        "covers": [{"platform_id": P["A"], "exit_platform_id": P["D"]}]},
        expected=201)
    eq4 = c.must("POST", "/api/rescue/equipment", {
        "equip_no": "EQ-004", "name": "备用担架", "kind": "stretcher",
        "covers": [{"platform_id": P["B"], "exit_platform_id": P["D"]}]},
        expected=201)
    eq5 = c.must("POST", "/api/rescue/equipment", {
        "equip_no": "EQ-005", "name": "跨台救援板", "kind": "board",
        "covers": [
            {"platform_id": P["C"], "exit_platform_id": P["D"]},
            {"platform_id": P["F"], "exit_platform_id": P["D"]},
            {"platform_id": P["X"], "exit_platform_id": P["Y"]},
        ]}, expected=201)
    # EQ-006 专门覆盖 R2 的 X->Y（与 EQ-005 的同组合并存也允许）
    eq6 = c.must("POST", "/api/rescue/equipment", {
        "equip_no": "EQ-006", "name": "原地线绳组", "kind": "rope",
        "covers": [{"platform_id": P["X"], "exit_platform_id": P["Y"]}]},
        expected=201)

    return {"wid": wid, "P": P, "H": H, "I": I, "r1": r1, "r2": r2,
            "t1": tids["t1 A-B"], "t3": tids["t3 A-C"], "t4": tids["t4 C-D"],
            "t5": tids["t5 A-F"], "t6": tids["t6 F-D"],
            "z1": zids["z1 X-Y"],
            "rt1": rt1["id"], "rt2": rt2["id"],
            "eq1": eq1["id"], "eq2": eq2["id"], "eq3": eq3["id"],
            "eq4": eq4["id"], "eq5": eq5["id"], "eq6": eq6["id"]}


class RescueBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "rescue_test.db"
        self.httpd, self.thread, self.c = start_server(self.db_path)
        self.w = seed_rescue_world(self.c)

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

    # -- scenario helpers --------------------------------------------------
    def open_order(self, route="r1", climber="选手甲", trainer="教练"):
        rid = self.w[route]["id"]
        return self.c.must("POST", "/api/orders",
                           {"route_id": rid, "climber_code": climber,
                            "trainer": trainer}, expected=201)

    def claim(self, oid, tid):
        return self.c.must("POST", f"/api/orders/{oid}/claims",
                           {"transition_id": tid}, expected=201)

    def fault_h2(self):
        return self.c.must("POST", "/api/faults",
                           {"installation_id": self.w["I"][2],
                            "reporter": "现场", "note": "H2 缺陷"},
                           expected=201)

    def make_r1_assisted(self, climber="小林"):
        """R1 单：已请领 t1（A->B 未回报），H2 故障使目的台 B 无出口。

        注意：故障必须在请领 t1 之后登记（请领双结果闸门要求 B->D 仍可用）。
        同一测试里需要多张 R1 单时用 :meth:`make_r1_assisted_group`
        （先全部请领、再统一登记故障）。
        """
        o = self.open_order(climber=climber)
        cl = self.claim(o["order_id"], self.w["t1"])
        iid = cl["instruction"]["instruction_id"]
        self.fault_h2()
        assisted = self.c.must("GET", "/api/assistance")
        self.assertIn(o["order_no"], [x["order_no"] for x in assisted["orders"]])
        return {"order": o, "iid": iid}

    def make_r1_assisted_group(self, climbers):
        """多张 R1 单：先各自开单并请领 t1（世界尚健康），再登记 H2 故障，
        使每张单的目的台 B 都失去离场路径、进入协助名单。"""
        group = []
        for name in climbers:
            o = self.open_order(climber=name)
            cl = self.claim(o["order_id"], self.w["t1"])
            group.append({"order": o,
                          "iid": cl["instruction"]["instruction_id"]})
        self.fault_h2()
        assisted_nos = {o["order_no"] for o in
                        self.c.must("GET", "/api/assistance")["orders"]}
        for sc in group:
            self.assertIn(sc["order"]["order_no"], assisted_nos)
        return group

    def make_r2_assisted(self, climber="原地选手"):
        """R2 单：已请领 z1（X->Y 出口，未回报），快照岩点 H9 故障。"""
        o = self.open_order(route="r2", climber=climber)
        cl = self.claim(o["order_id"], self.w["z1"])
        iid = cl["instruction"]["instruction_id"]
        self.c.must("POST", "/api/faults",
                    {"installation_id": self.w["I"][9], "note": "H9 缺陷"},
                    expected=201)
        return {"order": o, "iid": iid}

    def dispatch_body_r1(self, oid, team, *, a_eq=None, b_eq=None,
                          request_no="REQ-DSP-1", extra=None):
        body = {
            "request_no": request_no,
            "order_id": oid,
            "team_id": team,
            "requested_by": "值班员 小周",
            "options": [
                {"platform_id": self.w["P"]["A"],
                 "exit_platform_id": self.w["P"]["D"],
                 "equipment_id": self.w["eq1"] if a_eq is None else a_eq},
                {"platform_id": self.w["P"]["B"],
                 "exit_platform_id": self.w["P"]["D"],
                 "equipment_id": self.w["eq2"] if b_eq is None else b_eq},
            ],
        }
        if extra:
            body.update(extra)
        return body

    def create_dispatch(self, body, expected=201):
        return self.c.must("POST", "/api/rescue/dispatches", body,
                           expected=expected)

    def takeover(self, did, *, request_no="REQ-TKO-1", team=None,
                 seen="A", outcome="failed", responder="高峰", expected=200):
        pcode = seen if isinstance(seen, str) else None
        seen_id = self.w["P"][pcode] if pcode else seen
        body = {"request_no": request_no,
                "team_id": self.w["rt1"] if team is None else team,
                "responder": responder,
                "seen_platform_id": seen_id}
        if outcome is not None:
            body["step_outcome"] = outcome
        return self.c.must("POST",
                           f"/api/rescue/dispatches/{did}/takeover",
                           body, expected=expected)

    def handover(self, did, *, request_no="REQ-HO-1", team=None,
                 outcome="returned", platform=None, responder="高峰",
                 note="交回", expected=200):
        body = {"request_no": request_no,
                "team_id": self.w["rt1"] if team is None else team,
                "responder": responder, "outcome": outcome, "note": note}
        if platform is not None:
            body["platform_id"] = (self.w["P"][platform] if isinstance(platform, str)
                                   else platform)
        return self.c.must("POST",
                           f"/api/rescue/dispatches/{did}/handover",
                           body, expected=expected)


class TestRegistration(RescueBase):
    def test_duplicate_numbers_and_cover_validation(self):
        st, d = self.c.post("/api/rescue/teams",
                            {"team_no": "RT-01", "name": "重复队"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_team_exists")

        st, d = self.c.post("/api/rescue/equipment",
                            {"equip_no": "EQ-001", "name": "重复件"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_equipment_exists")

        # 同一件装备重复登记同一覆盖组合 -> 冲突
        st, d = self.c.post(
            f"/api/rescue/equipment/{self.w['eq1']}/covers",
            {"platform_id": self.w["P"]["A"], "exit_platform_id": self.w["P"]["D"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_cover_exists")

        # 台 == 出口 不允许登记覆盖（原地确认不需要装备）
        st, d = self.c.post(
            f"/api/rescue/equipment/{self.w['eq1']}/covers",
            {"platform_id": self.w["P"]["D"], "exit_platform_id": self.w["P"]["D"]})
        self.assertEqual(st, 400)
        self.assertEqual(d["error"]["code"], "bad_cover")

        # 不存在的落脚台 -> 404
        st, d = self.c.post(
            f"/api/rescue/equipment/{self.w['eq1']}/covers",
            {"platform_id": 999999, "exit_platform_id": self.w["P"]["D"]})
        self.assertEqual(st, 404)
        self.assertEqual(d["error"]["code"], "platform_not_found")

        # 装备详情含覆盖范围与空历史
        ej = self.c.must("GET", f"/api/rescue/equipment/{self.w['eq2']}")
        self.assertEqual([c["platform"]["code"] for c in ej["covers"]], ["B"])
        self.assertEqual(ej["covers"][0]["exit_platform"]["code"], "D")
        self.assertEqual(ej["assignment_history"], [])
        self.assertIsNone(ej["current_hold"])

        teams = self.c.must("GET", "/api/rescue/teams")["teams"]
        self.assertEqual({t["team_no"] for t in teams}, {"RT-01", "RT-02"})
        self.assertIsNone(next(t for t in teams if t["team_no"] == "RT-01")
                          ["current_dispatch"])

    def test_cover_scope_is_independent_of_route_transitions(self):
        # EQ-005 登记了 C->D / F->D / X->Y；其中 X->Y 与 R2 的 z1 重合，
        # 而 C/F 的覆盖组合是救援专用范围，不依赖任何普通过渡孔位。
        ej = self.c.must("GET", f"/api/rescue/equipment/{self.w['eq5']}")
        pairs = {(c["platform"]["code"], c["exit_platform"]["code"])
                 for c in ej["covers"]}
        self.assertEqual(pairs, {("C", "D"), ("F", "D"), ("X", "Y")})


class TestDispatchCreation(RescueBase):
    def test_dispatch_requires_assistance_and_request_no(self):
        o = self.open_order(climber="健康单")
        self.claim(o["order_id"], self.w["t1"])  # 岩点全部合格、两结果都有路径
        body = self.dispatch_body_r1(o["order_id"], self.w["rt1"])
        st, d = self.c.post("/api/rescue/dispatches", body)
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "order_not_assistance_required")

        body_no_req = dict(body)
        del body_no_req["request_no"]
        st, d = self.c.post("/api/rescue/dispatches", body_no_req)
        self.assertEqual(st, 400)
        self.assertEqual(d["error"]["code"], "missing_fields")

        st, d = self.c.post("/api/rescue/dispatches",
                            self.dispatch_body_r1(999999, self.w["rt1"]))
        self.assertEqual(st, 404)
        self.assertEqual(d["error"]["code"], "order_not_found")

    def test_options_must_cover_every_possible_platform(self):
        sc = self.make_r1_assisted()
        oid = sc["order"]["order_id"]
        body = self.dispatch_body_r1(oid, self.w["rt1"])
        body["options"] = [body["options"][0]]  # 只给 A，缺 B
        st, d = self.c.post("/api/rescue/dispatches", body)
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "dispatch_options_mismatch")
        self.assertEqual(d["error"]["details"]["possible_platform_ids"],
                         sorted([self.w["P"]["A"], self.w["P"]["B"]]))

        # 重复平台
        body2 = self.dispatch_body_r1(oid, self.w["rt1"],
                                      request_no="REQ-DUP-PLAT")
        body2["options"][1]["platform_id"] = body2["options"][0]["platform_id"]
        st, d = self.c.post("/api/rescue/dispatches", body2)
        self.assertEqual(st, 400)
        self.assertEqual(d["error"]["code"], "duplicate_option_platform")

    def test_unfulfillable_alternatives_block_dispatch_number(self):
        sc = self.make_r1_assisted()
        oid = sc["order"]["order_id"]
        # B 备选误用只覆盖 A->D 的 EQ-003
        body = self.dispatch_body_r1(oid, self.w["rt1"], b_eq=self.w["eq3"],
                                     request_no="REQ-BAD-COVER")
        st, d = self.c.post("/api/rescue/dispatches", body)
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "dispatch_plan_unfulfillable")
        codes = {p["code"] for p in d["error"]["details"]["problems"]}
        self.assertIn("equipment_cover_not_registered", codes)
        # 没有派工号产生
        lst = self.c.must("GET", "/api/rescue/dispatches")["dispatches"]
        self.assertEqual(lst, [])

        # 出口不属于本单版本（用 R2 的出口 Y）
        body2 = self.dispatch_body_r1(oid, self.w["rt1"],
                                      request_no="REQ-BAD-EXIT")
        body2["options"][0]["exit_platform_id"] = self.w["P"]["Y"]
        st, d = self.c.post("/api/rescue/dispatches", body2)
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "dispatch_plan_unfulfillable")
        codes = {p["code"] for p in d["error"]["details"]["problems"]}
        self.assertIn("exit_not_in_order_version", codes)

    def test_dispatch_creates_number_and_reserves_all_resources(self):
        sc = self.make_r1_assisted(climber="小林")
        body = self.dispatch_body_r1(sc["order"]["order_id"], self.w["rt1"])
        d = self.create_dispatch(body)
        self.assertTrue(d["duplicated"] is False)
        dj = d["dispatch"]
        self.assertEqual(dj["dispatch_no"], "DSP-0001")
        self.assertEqual(dj["status"], "dispatched")
        self.assertEqual(dj["order"]["order_no"], sc["order"]["order_no"])
        self.assertEqual(dj["team"]["team_no"], "RT-01")
        self.assertEqual([o["platform"]["code"] for o in dj["options"]],
                         ["A", "B"])
        self.assertTrue(all(o["lifecycle"]["state"] == "reserved"
                            for o in dj["options"]))
        self.assertEqual(dj["source_instruction"]["instr_no"], "INS-0001")
        self.assertEqual(dj["timeline"][0]["event"], "created")

        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual([t["team_no"] for t in res["occupied_teams"]],
                         ["RT-01"])
        self.assertEqual([o["order_no"] for o in res["occupied_orders"]],
                         [sc["order"]["order_no"]])
        held = {e["equip_no"]: e for e in res["occupied_equipment"]}
        self.assertEqual(set(held), {"EQ-001", "EQ-002"})
        self.assertTrue(all(h["role"] == "reserved_alternative"
                            for e in held.values() for h in e["holds"]))

        # 协助名单中该单带派工标注
        assist = self.c.must("GET", "/api/assistance")
        ao = next(o for o in assist["orders"]
                  if o["order_no"] == sc["order"]["order_no"])
        self.assertEqual(ao["rescue_dispatch"]["dispatch_no"], "DSP-0001")

        # 队/装备列表的 current_dispatch / current_hold 同步
        teams = self.c.must("GET", "/api/rescue/teams")["teams"]
        self.assertEqual(next(t for t in teams if t["id"] == self.w["rt1"]
                             )["current_dispatch"]["dispatch_no"], "DSP-0001")
        eq2 = self.c.must("GET", f"/api/rescue/equipment/{self.w['eq2']}")
        self.assertEqual(eq2["current_hold"]["dispatch_no"], "DSP-0001")

    def test_request_no_replay_and_same_no_diff_params(self):
        sc = self.make_r1_assisted()
        body = self.dispatch_body_r1(sc["order"]["order_id"], self.w["rt1"],
                                      request_no="REQ-IDEM-1")
        first = self.create_dispatch(body)
        # 原样重送 -> 200 duplicated，同一个派工号
        st, replay = self.c.post("/api/rescue/dispatches", body)
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicated"])
        self.assertEqual(replay["dispatch"]["dispatch_id"],
                         first["dispatch"]["dispatch_id"])
        # 同号异参（换队）-> 冲突
        bad = dict(body)
        bad["team_id"] = self.w["rt2"]
        st, d = self.c.post("/api/rescue/dispatches", bad)
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_request_conflict")
        # 同号换动作（拿去接管）也拒绝
        did = first["dispatch"]["dispatch_id"]
        st, d = self.c.post(f"/api/rescue/dispatches/{did}/takeover",
                             {"request_no": "REQ-IDEM-1",
                              "team_id": self.w["rt1"], "responder": "高峰",
                              "seen_platform_id": self.w["P"]["A"],
                              "step_outcome": "failed"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_request_conflict")
        # 只有一张派工
        self.assertEqual(len(self.c.must("GET", "/api/rescue/dispatches")
                             ["dispatches"]), 1)

    def test_exclusivity_order_team_equipment_and_same_equip_multi_options(self):
        sc1, sc2, sc3 = self.make_r1_assisted_group(["甲", "乙", "丙"])
        d1 = self.create_dispatch(
            self.dispatch_body_r1(sc1["order"]["order_id"], self.w["rt1"],
                                   request_no="REQ-EX-1"))
        did1 = d1["dispatch"]["dispatch_id"]

        # 同一单不能再派
        st, d = self.c.post("/api/rescue/dispatches",
                            self.dispatch_body_r1(sc1["order"]["order_id"],
                                                  self.w["rt2"],
                                                  request_no="REQ-EX-2"))
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "order_already_dispatched")

        # 同一支队不能参加两张派工
        st, d = self.c.post("/api/rescue/dispatches",
                            self.dispatch_body_r1(sc2["order"]["order_id"],
                                                  self.w["rt1"],
                                                  request_no="REQ-EX-3"))
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "team_already_busy")

        # 装备 EQ-001 已被 D1 预留 -> D2 的 A 备选不能用它
        st, d = self.c.post("/api/rescue/dispatches",
                            self.dispatch_body_r1(sc2["order"]["order_id"],
                                                  self.w["rt2"],
                                                  a_eq=self.w["eq1"],
                                                  b_eq=self.w["eq4"],
                                                  request_no="REQ-EX-4"))
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "equipment_already_busy")

        # 同件装备在同一派工多个备选里出现（两段覆盖都登记）-> 允许，只占一份。
        # 用尚未被占用的 EQ-004，并补登 A->D 覆盖（它原本只覆盖 B->D）。
        self.c.must("POST", f"/api/rescue/equipment/{self.w['eq4']}/covers",
                    {"platform_id": self.w["P"]["A"],
                     "exit_platform_id": self.w["P"]["D"]}, expected=201)
        body = self.dispatch_body_r1(sc3["order"]["order_id"], self.w["rt2"],
                                      a_eq=self.w["eq4"], b_eq=self.w["eq4"],
                                      request_no="REQ-EX-5")
        d3 = self.create_dispatch(body)
        self.assertEqual(d3["dispatch"]["status"], "dispatched")
        self.assertEqual(d3["dispatch"]["dispatch_no"], "DSP-0002")
        res = self.c.must("GET", "/api/rescue/resources")
        held_ids = {e["equipment_id"] for e in res["occupied_equipment"]}
        # D1 占 EQ-001/EQ-002；D3 只占 EQ-004（同派工两备选重复去重）
        self.assertEqual(held_ids,
                         {self.w["eq1"], self.w["eq2"], self.w["eq4"]})
        eq4_group = next(e for e in res["occupied_equipment"]
                         if e["equipment_id"] == self.w["eq4"])
        self.assertEqual(len(eq4_group["holds"]), 2)  # 两个备选各一行
        self.assertEqual({h["dispatch_no"] for h in eq4_group["holds"]},
                         {"DSP-0002"})


class TestTakeover(RescueBase):
    def _d1(self, climber="小林", request_no="REQ-D1"):
        sc = self.make_r1_assisted(climber=climber)
        d = self.create_dispatch(
            self.dispatch_body_r1(sc["order"]["order_id"], self.w["rt1"],
                                  request_no=request_no))
        return sc, d["dispatch"]["dispatch_id"]

    def test_only_assigned_team_can_takeover(self):
        _, did = self._d1()
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-TKO-W", "team_id": self.w["rt2"],
             "responder": "外人", "seen_platform_id": self.w["P"]["A"],
             "step_outcome": "failed"})
        self.assertEqual(st, 403)
        self.assertEqual(d["error"]["code"], "rescue_team_mismatch")
        dj = self.c.must("GET", f"/api/rescue/dispatches/{did}")["dispatch"]
        self.assertEqual(dj["status"], "dispatched")
        self.assertIsNone(dj["takeover"])

    def test_takeover_failed_verification_releases_alternative_equipment(self):
        sc, did = self._d1()
        tk = self.takeover(did, request_no="REQ-TKO-1", seen="A",
                           outcome="failed")
        dj = tk["dispatch"]
        self.assertEqual(dj["status"], "active")
        self.assertEqual(dj["takeover"]["seen_platform"]["code"], "A")
        self.assertEqual(dj["takeover"]["verified_result"], "failed")
        chosen = [o for o in dj["options"] if o["chosen"]]
        self.assertEqual(len(chosen), 1)
        self.assertEqual(chosen[0]["platform"]["code"], "A")
        self.assertEqual(chosen[0]["equipment"]["equip_no"], "EQ-001")
        alt_b = next(o for o in dj["options"] if o["platform"]["code"] == "B")
        self.assertEqual(alt_b["lifecycle"]["state"], "released_alternative")
        self.assertIsNotNone(alt_b["lifecycle"]["released_at"])
        kept_a = next(o for o in dj["options"] if o["platform"]["code"] == "A")
        self.assertEqual(kept_a["lifecycle"]["state"], "in_use")

        # 资源占用只剩选中装备 EQ-001；EQ-002 即时可派
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual([e["equip_no"] for e in res["occupied_equipment"]],
                         ["EQ-001"])

        # 核实没走成已固化为该单失败过渡，未决指针清除
        o = self.c.must("GET", f"/api/orders/{sc['order']['order_id']}")
        self.assertIn(self.w["t1"], o["failed_transition_ids"])
        self.assertIsNone(o["pending_instruction"])
        ins = self.c.must("GET", f"/api/instructions/{sc['iid']}")
        self.assertEqual(ins["status"], "pending")  # 原回报尚未到

        # 接管请求重送取回原结果；新请求再接管被拒
        st, replay = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-TKO-1", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["A"],
             "step_outcome": "failed"})
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicated"])
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-TKO-2", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["A"],
             "step_outcome": "failed"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "dispatch_already_taken_over")

    def test_takeover_rejects_contradictory_seen_and_outcome(self):
        _, did = self._d1()
        # 声称没走成却看到人在目的台 B
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-TKO-BAD1", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["B"],
             "step_outcome": "failed"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "takeover_verification_mismatch")
        # 看到不在当前可能集合的台 X
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-TKO-BAD2", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["X"],
             "step_outcome": "failed"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "takeover_position_not_possible")
        # 事务回滚：派工仍是 dispatched，正确接管仍可办
        dj = self.c.must("GET", f"/api/rescue/dispatches/{did}")["dispatch"]
        self.assertEqual(dj["status"], "dispatched")
        ok = self.takeover(did, request_no="REQ-TKO-OK", seen="A",
                           outcome="failed")
        self.assertEqual(ok["dispatch"]["status"], "active")

    def test_takeover_matches_preexisting_stayed_report(self):
        sc, did = self._d1()
        # 接管前原回报 stayed -> 训练位置回到 A，t1 记失败
        rep = self.c.must("POST", f"/api/instructions/{sc['iid']}/reports",
                          {"result": "stayed", "reporter": "训练员"})
        self.assertEqual(rep["order"]["position"]["code"], "A")
        # 救援核实 succeeded 与回报冲突
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-TKO-CONF", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["A"],
             "step_outcome": "succeeded"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "takeover_verification_conflict")
        # 相符的 failed + A 接管成功
        tk = self.takeover(did, request_no="REQ-TKO-MATCH", seen="A",
                           outcome="failed")
        self.assertEqual(tk["dispatch"]["status"], "active")

    def test_takeover_after_arrived_report_only_at_still_possible_platform(self):
        sc, did = self._d1(climber="小夏", request_no="REQ-D1B")
        self.c.must("POST", f"/api/instructions/{sc['iid']}/reports",
                    {"result": "arrived", "reporter": "现场"})
        # 位置已确定为 B；再在 A 接管被拒（只能在仍可能位置接管）
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-TKO-A", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["A"],
             "step_outcome": "failed"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "takeover_position_not_possible")
        # 在 B、核实 succeeded 与 arrived 相符 -> 选中 B 备选 EQ-002
        tk = self.takeover(did, request_no="REQ-TKO-B", seen="B",
                           outcome="succeeded")
        dj = tk["dispatch"]
        self.assertEqual(next(o for o in dj["options"] if o["chosen"])
                         ["equipment"]["equip_no"], "EQ-002")
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual([e["equip_no"] for e in res["occupied_equipment"]],
                         ["EQ-002"])

    def test_inplace_exit_option_needs_no_equipment(self):
        sc = self.make_r2_assisted(climber="原地小林")
        body = {
            "request_no": "REQ-DSP-R2", "order_id": sc["order"]["order_id"],
            "team_id": self.w["rt1"], "requested_by": "值班员",
            "options": [
                {"platform_id": self.w["P"]["X"],
                 "exit_platform_id": self.w["P"]["Y"],
                 "equipment_id": self.w["eq6"]},
                {"platform_id": self.w["P"]["Y"],
                 "exit_platform_id": self.w["P"]["Y"],
                 "equipment_id": None},
            ]}
        d = self.create_dispatch(body)
        did = d["dispatch"]["dispatch_id"]
        inplace = next(o for o in d["dispatch"]["options"]
                       if o["platform"]["code"] == "Y")
        self.assertTrue(inplace["in_place_confirmation"])
        self.assertIsNone(inplace["equipment"])
        # 接管看到人在出口 Y、核实 z1 走成
        tk = self.takeover(did, request_no="REQ-TKO-R2", seen="Y",
                           outcome="succeeded")
        self.assertEqual(tk["dispatch"]["status"], "active")
        chosen = next(o for o in tk["dispatch"]["options"] if o["chosen"])
        self.assertEqual(chosen["platform"]["code"], "Y")
        self.assertIsNone(chosen["equipment"])
        # 没有装备因本派工被保留（X 备选 EQ-006 已释放）
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual(res["occupied_equipment"], [])
        # 交到方案指定出口 Y -> 结单
        ho = self.handover(did, request_no="REQ-HO-R2", outcome="delivered")
        self.assertEqual(ho["dispatch"]["status"], "closed")
        self.assertEqual(ho["order"]["status"], "completed")
        self.assertEqual(ho["order"]["position"]["code"], "Y")


    def test_modification_gate_protects_pending_before_takeover_but_not_after(self):
        sc, did = self._d1(request_no="REQ-MG-D1")
        plan = [{"action": "remove", "hole_id": self.w["H"]["H1"],
                 "installation_id": self.w["I"][1]}]
        # 接管前：未决指令 INS 快照的 I1 仍受原改装闸门保护
        ev = self.c.must("POST", "/api/modifications/evaluate", {"items": plan})
        self.assertFalse(ev["allowed"])
        codes = {b["code"] for a in ev["affected_orders"]
                 for b in a["blockers"]}
        self.assertIn("pending_installation_not_guaranteed", codes)
        st, rej = self.c.post("/api/modifications", {"items": plan})
        self.assertEqual(st, 409)
        self.assertEqual(rej["error"]["code"], "modification_rejected")
        holes = self.c.must("GET", "/api/holes")["holes"]
        h1 = next(h for h in holes if h["code"] == "H1")
        self.assertEqual(h1["current_installation"]["id"], self.w["I"][1])

        # 接管核实 t1 没走成：已核实旧步骤不再算在途
        self.takeover(did, request_no="REQ-MG-TKO", seen="A", outcome="failed")
        ev2 = self.c.must("POST", "/api/modifications/evaluate",
                          {"items": plan})
        self.assertTrue(ev2["allowed"],
                        json.dumps(ev2, ensure_ascii=False)[:1200])
        # 普通岩点变化（拆除 t1 专用 H1）不取消救援派工
        mod = self.c.must("POST", "/api/modifications",
                          {"items": plan}, expected=201)
        self.assertEqual(mod["status"], "applied")
        dj = self.c.must("GET", f"/api/rescue/dispatches/{did}")["dispatch"]
        self.assertEqual(dj["status"], "active")

        # 交回 A 后 O1 经不依赖 H1 的 t3->t4 正常结单
        self.handover(did, request_no="REQ-MG-HO", outcome="returned",
                      platform="A")
        cl = self.claim(sc["order"]["order_id"], self.w["t3"])
        self.c.must("POST",
                     f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
                     {"result": "arrived"}, expected=200)
        cl = self.claim(sc["order"]["order_id"], self.w["t4"])
        done = self.c.must(
            "POST",
            f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
            {"result": "arrived"}, expected=200)
        self.assertEqual(done["order"]["status"], "completed")


class TestLateReportReuseAndScoping(RescueBase):
    def test_headline_late_report_retained_and_released_equipment_reused(self):
        # 两张 R1 单先各自请领 t1，再统一登记 H2 故障（两单同时需协助）。
        sc1, sc2 = self.make_r1_assisted_group(["小林", "小夏"])
        # --- D1：O1，A/B 两个备选，EQ-001 / EQ-002 ---
        d1 = self.create_dispatch(
            self.dispatch_body_r1(sc1["order"]["order_id"], self.w["rt1"],
                                  request_no="REQ-D1"))
        did1 = d1["dispatch"]["dispatch_id"]
        # 接管：人在 A，核实 t1 没走成（原回报尚未到）
        self.takeover(did1, request_no="REQ-TKO-1", seen="A", outcome="failed")
        # EQ-002 备选装备即时释放
        eq2 = self.c.must("GET", f"/api/rescue/equipment/{self.w['eq2']}")
        self.assertIsNone(eq2["current_hold"])

        # --- 原训练回报晚于接管到达：stayed 与接管记录相符 ---
        rp = self.c.must("POST",
                          f"/api/instructions/{sc1['iid']}/reports",
                          {"result": "stayed", "reporter": "旧训练终端",
                           "note": "延迟回报：确认未走成"}, expected=200)
        self.assertFalse(rp["duplicated"])
        self.assertTrue(rp["rescue_report"]["matched_takeover"])
        self.assertFalse(rp["rescue_report"]["order_mutated"])
        # 回报已作为原指令回报留存
        ins = self.c.must("GET", f"/api/instructions/{sc1['iid']}")
        self.assertEqual(ins["status"], "reported")
        self.assertEqual(ins["report"]["result"], "stayed")
        # 订单不被旧回报改动：位置仍是 A，无未决指针，t1 已失败
        self.assertEqual(rp["order"]["position"]["code"], "A")
        self.assertIsNone(rp["order"]["pending_instruction"])
        self.assertIn(self.w["t1"], rp["order"]["failed_transition_ids"])
        # 不同结果的冲突回报仍被既有规则拒绝，且不改写已留存回报
        st, d = self.c.post(f"/api/instructions/{sc1['iid']}/reports",
                            {"result": "arrived"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "conflicting_report")

        # --- 已释放的 EQ-002 连同 EQ-003 派给 O2（另一支队 RT-02）---
        d2body = self.dispatch_body_r1(
            sc2["order"]["order_id"], self.w["rt2"],
            a_eq=self.w["eq3"], b_eq=self.w["eq2"], request_no="REQ-D2")
        d2 = self.create_dispatch(d2body)
        did2 = d2["dispatch"]["dispatch_id"]
        res = self.c.must("GET", "/api/rescue/resources")
        held = {e["equip_no"]: e for e in res["occupied_equipment"]}
        self.assertEqual(set(held), {"EQ-001", "EQ-002", "EQ-003"})
        eq2_holder = next(h for e in res["occupied_equipment"]
                          if e["equip_no"] == "EQ-002" for h in e["holds"])
        self.assertEqual(eq2_holder["dispatch_no"], "DSP-0002")
        self.assertEqual(eq2_holder["role"], "reserved_alternative")
        self.assertEqual({t["team_no"] for t in res["occupied_teams"]},
                         {"RT-01", "RT-02"})

        # 派工存活期间普通请领/取消暂停
        st, d = self.c.post(
            f"/api/orders/{sc1['order']['order_id']}/claims",
            {"transition_id": self.w["t3"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_dispatch_active")
        st, d = self.c.post(
            f"/api/orders/{sc1['order']['order_id']}/cancel",
            {"reason": "想取消"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_dispatch_active")

        # 非派出队不能交回 D1
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did1}/handover",
            {"request_no": "REQ-HO-W", "team_id": self.w["rt2"],
             "responder": "石磊", "outcome": "returned"})
        self.assertEqual(st, 403)
        self.assertEqual(d["error"]["code"], "rescue_team_mismatch")

        # D1 在 A 台原地交还 -> 结束、释放 RT-01/EQ-001；D2 不受影响
        ho1 = self.handover(did1, request_no="REQ-HO-1", team=self.w["rt1"],
                            outcome="returned", platform="A",
                            responder="高峰", note="没有移动，A 台交还训练员")
        self.assertEqual(ho1["dispatch"]["status"], "closed")
        self.assertEqual(ho1["order"]["status"], "active")
        self.assertEqual(ho1["order"]["position"]["code"], "A")
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual([t["team_no"] for t in res["occupied_teams"]],
                         ["RT-02"])
        self.assertEqual(sorted(e["equip_no"]
                                for e in res["occupied_equipment"]),
                         ["EQ-002", "EQ-003"])
        self.assertEqual([o["order_no"] for o in res["occupied_orders"]],
                         [sc2["order"]["order_no"]])
        # D1 交回请求重送取回原结果
        st, replay = self.c.post(
            f"/api/rescue/dispatches/{did1}/handover",
            {"request_no": "REQ-HO-1", "team_id": self.w["rt1"],
             "responder": "高峰", "outcome": "returned", "platform_id": self.w["P"]["A"],
             "note": "没有移动，A 台交还训练员"})
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicated"])
        self.assertEqual(replay["dispatch"]["status"], "closed")

        # --- O1 恢复普通训练：t1 永久不可再试，经冗余分支 t3->t4 到 D 结单 ---
        st, d = self.c.post(
            f"/api/orders/{sc1['order']['order_id']}/claims",
            {"transition_id": self.w["t1"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "transition_failed_for_order")
        cl = self.claim(sc1["order"]["order_id"], self.w["t3"])
        self.c.must("POST",
                    f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
                    {"result": "arrived"}, expected=200)
        cl = self.claim(sc1["order"]["order_id"], self.w["t4"])
        done = self.c.must(
            "POST",
            f"/api/instructions/{cl['instruction']['instruction_id']}/reports",
            {"result": "arrived"}, expected=200)
        self.assertEqual(done["order"]["status"], "completed")

        # --- D2 接管 B：核实 t1 走成、人在 B，选中 B->D 的 EQ-002；
        #     交回送到 D 出口结单（EQ-002 正是 D1 接管时释放的备选装备）---
        self.takeover(did2, request_no="REQ-TKO-2", team=self.w["rt2"],
                      seen="B", outcome="succeeded", responder="沈冰")
        ho2 = self.handover(did2, request_no="REQ-HO-2", team=self.w["rt2"],
                            outcome="delivered", responder="沈冰")
        self.assertEqual(ho2["dispatch"]["status"], "closed")
        self.assertEqual(ho2["order"]["status"], "completed")
        self.assertEqual(ho2["order"]["position"]["code"], "D")
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual(res["summary"]["teams_occupied"], 0)
        self.assertEqual(res["summary"]["equipment_pieces_occupied"], 0)
        self.assertEqual(res["summary"]["orders_with_live_dispatch"], 0)

        # EQ-002 的完整归还轨迹：D1 备选释放 -> D2 选中并归还
        ej = self.c.must("GET", f"/api/rescue/equipment/{self.w['eq2']}")
        states = [(h["dispatch_no"], h["state"]) for h in ej["assignment_history"]]
        self.assertIn(("DSP-0001", "released_alternative"), states)
        d2hist = next(h for h in ej["assignment_history"]
                      if h["dispatch_no"] == "DSP-0002")
        self.assertEqual(d2hist["state"], "returned")
        self.assertIsNotNone(d2hist["returned_at"])

        # 操作全序包含救援动作
        ops = self.c.must("GET", "/api/ops?limit=500")["operations"]
        op_names = {op["op"] for op in ops}
        for name in ("rescue_dispatch_created", "rescue_takeover",
                     "rescue_handover"):
            self.assertIn(name, op_names)
        seqs = [op["seq"] for op in ops]
        self.assertEqual(seqs, sorted(seqs))

    def test_old_report_and_replay_of_previous_dispatch_do_not_release_next(self):
        sc1, sc2 = self.make_r1_assisted_group(["前单", "后单"])
        d1 = self.create_dispatch(
            self.dispatch_body_r1(sc1["order"]["order_id"], self.w["rt1"],
                                  request_no="REQ-P1"))
        did1 = d1["dispatch"]["dispatch_id"]
        self.takeover(did1, request_no="REQ-P1-TKO", seen="A", outcome="failed")
        self.handover(did1, request_no="REQ-P1-HO", outcome="returned",
                     platform="A")
        # 第二张派工占用 RT-02 / EQ-002 / EQ-003 / O2
        d2 = self.create_dispatch(
            self.dispatch_body_r1(sc2["order"]["order_id"], self.w["rt2"],
                                  a_eq=self.w["eq3"], b_eq=self.w["eq2"],
                                  request_no="REQ-P2"))
        did2 = d2["dispatch"]["dispatch_id"]

        # 前一张派工的旧训练回报此时才到：留存但不得释放 D2 资源
        rp = self.c.must("POST",
                          f"/api/instructions/{sc1['iid']}/reports",
                          {"result": "stayed"}, expected=200)
        self.assertTrue(rp["rescue_report"]["matched_takeover"])
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual([o["order_no"] for o in res["occupied_orders"]],
                         [sc2["order"]["order_no"]])
        self.assertEqual({t["team_no"] for t in res["occupied_teams"]},
                         {"RT-02"})
        self.assertEqual(sorted(e["equip_no"]
                                for e in res["occupied_equipment"]),
                         ["EQ-002", "EQ-003"])

        # 重放 D1 的接管请求只取回 D1 接管当时的原办理结果（active 快照），
        # 不改变任何当前状态，更不影响 D2
        st, replay = self.c.post(
            f"/api/rescue/dispatches/{did1}/takeover",
            {"request_no": "REQ-P1-TKO", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["A"],
             "step_outcome": "failed"})
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicated"])
        self.assertEqual(replay["dispatch"]["dispatch_id"], did1)
        self.assertEqual(replay["dispatch"]["status"], "active")  # 原接管结果
        # D1 当前已是 closed（交回在先），D2 仍 dispatched 占位
        dj1_now = self.c.must("GET", f"/api/rescue/dispatches/{did1}")["dispatch"]
        self.assertEqual(dj1_now["status"], "closed")
        dj2 = self.c.must("GET", f"/api/rescue/dispatches/{did2}")["dispatch"]
        self.assertEqual(dj2["status"], "dispatched")

    def test_pre_takeover_exit_report_auto_closes_and_frees_resources(self):
        sc = self.make_r2_assisted(climber="出口前回报")
        body = {
            "request_no": "REQ-AUTO-1", "order_id": sc["order"]["order_id"],
            "team_id": self.w["rt1"],
            "options": [
                {"platform_id": self.w["P"]["X"],
                 "exit_platform_id": self.w["P"]["Y"],
                 "equipment_id": self.w["eq6"]},
                {"platform_id": self.w["P"]["Y"],
                 "exit_platform_id": self.w["P"]["Y"], "equipment_id": None},
            ]}
        d = self.create_dispatch(body)
        did = d["dispatch"]["dispatch_id"]
        # 接管前原回报 arrived 到出口 Y -> 结单 + 派工自动结束
        rep = self.c.must("POST", f"/api/instructions/{sc['iid']}/reports",
                          {"result": "arrived"}, expected=200)
        self.assertEqual(rep["order"]["status"], "completed")
        dj = self.c.must("GET", f"/api/rescue/dispatches/{did}")["dispatch"]
        self.assertEqual(dj["status"], "auto_closed")
        self.assertEqual(dj["end_reason"], "original_report_reached_exit")
        self.assertTrue(any(e["event"] == "auto_closed" for e in dj["timeline"]))
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual(res["summary"]["teams_occupied"], 0)
        self.assertEqual(res["summary"]["equipment_pieces_occupied"], 0)
        # 已终结派工不能接管
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-AUTO-TKO", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["Y"],
             "step_outcome": "succeeded"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "dispatch_closed")
        # 释放的队/装备可立即用于另一张 R1 派工
        sc2 = self.make_r1_assisted(climber="复用资源")
        d2 = self.create_dispatch(
            self.dispatch_body_r1(sc2["order"]["order_id"], self.w["rt1"],
                                  request_no="REQ-AUTO-2"))
        self.assertEqual(d2["dispatch"]["status"], "dispatched")


class TestWithdrawHandover(RescueBase):
    def _d1(self, request_no="REQ-WD-D1"):
        sc = self.make_r1_assisted(climber="撤回选手")
        d = self.create_dispatch(
            self.dispatch_body_r1(sc["order"]["order_id"], self.w["rt1"],
                                  request_no=request_no))
        return sc, d["dispatch"]["dispatch_id"]

    def test_withdraw_before_takeover_releases_and_training_continues(self):
        sc, did = self._d1()
        wd = self.c.must("POST", f"/api/rescue/dispatches/{did}/withdraw",
                         {"request_no": "REQ-WD-1", "operator": "值班员小周",
                          "reason": "情况变化，撤回"}, expected=200)
        self.assertEqual(wd["dispatch"]["status"], "withdrawn")
        self.assertEqual(wd["dispatch"]["withdraw"]["by"], "值班员小周")
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual(res["summary"]["teams_occupied"], 0)
        self.assertEqual(res["summary"]["equipment_pieces_occupied"], 0)
        # 撤回请求重送取回原结果；同号异参拒绝
        st, replay = self.c.post(
            f"/api/rescue/dispatches/{did}/withdraw",
            {"request_no": "REQ-WD-1", "operator": "值班员小周",
             "reason": "情况变化，撤回"})
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicated"])
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/withdraw",
            {"request_no": "REQ-WD-1", "operator": "别人", "reason": "x"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "rescue_request_conflict")
        # 训练单按原规则继续：原未决指令仍可如实回报 stayed
        rep = self.c.must("POST", f"/api/instructions/{sc['iid']}/reports",
                         {"result": "stayed"}, expected=200)
        self.assertEqual(rep["order"]["position"]["code"], "A")
        self.assertIn(self.w["t1"], rep["order"]["failed_transition_ids"])
        # t1 不能再试；冗余分支 t3 请领安全闸门通过
        st, d = self.c.post(
            f"/api/orders/{sc['order']['order_id']}/claims",
            {"transition_id": self.w["t1"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "transition_failed_for_order")
        cl = self.claim(sc["order"]["order_id"], self.w["t3"])
        self.assertEqual(cl["instruction"]["transition_id"], self.w["t3"])

    def test_withdraw_after_takeover_blocked_and_handover_validation(self):
        _, did = self._d1(request_no="REQ-HV-D1")
        self.takeover(did, request_no="REQ-HV-TKO", seen="A", outcome="failed")
        st, d = self.c.post(f"/api/rescue/dispatches/{did}/withdraw",
                            {"request_no": "REQ-HV-WD"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "takeover_cannot_withdraw")

        # 非法 outcome
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/handover",
            {"request_no": "REQ-HV-HO-BAD", "team_id": self.w["rt1"],
             "responder": "高峰", "outcome": "fly"})
        self.assertEqual(st, 400)
        self.assertEqual(d["error"]["code"], "bad_handover_outcome")

        # returned 地点必须是接管确认台 A（给 B 拒绝）
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/handover",
            {"request_no": "REQ-HV-HO-MIS", "team_id": self.w["rt1"],
             "responder": "高峰", "outcome": "returned",
             "platform_id": self.w["P"]["B"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "handover_platform_mismatch")

        # 正确原地交回 A
        ho = self.handover(did, request_no="REQ-HV-HO-OK", outcome="returned",
                           platform="A")
        self.assertEqual(ho["dispatch"]["status"], "closed")
        self.assertEqual(ho["order"]["position"]["code"], "A")
        self.assertEqual(ho["order"]["status"], "active")
        # 终态后再交回 -> closed 拒绝
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/handover",
            {"request_no": "REQ-HV-HO-AGAIN", "team_id": self.w["rt1"],
             "responder": "高峰", "outcome": "returned"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "dispatch_closed")

    def test_delivered_handover_completes_order_and_matches_late_arrived_report(self):
        sc, did = self._d1(request_no="REQ-DV-D1")
        # 接管时核实 t1 走成、人在目的台 B，选中 B->D 的 EQ-002 方案
        self.takeover(did, request_no="REQ-DV-TKO", seen="B",
                      outcome="succeeded")
        ho = self.handover(did, request_no="REQ-DV-HO", outcome="delivered",
                           responder="高峰")
        self.assertEqual(ho["dispatch"]["handover"]["outcome"], "delivered")
        self.assertEqual(ho["dispatch"]["handover"]["platform"]["code"], "D")
        self.assertEqual(ho["order"]["status"], "completed")
        self.assertEqual(ho["order"]["completed_at"] is not None, True)
        # 装备 EQ-002 归还
        eq2 = self.c.must("GET", f"/api/rescue/equipment/{self.w['eq2']}")
        last = eq2["assignment_history"][-1]
        self.assertEqual(last["state"], "returned")
        # 此后旧的 arrived 回报到达：与接管核实相符，留存但不改单
        rp = self.c.must("POST", f"/api/instructions/{sc['iid']}/reports",
                         {"result": "arrived"}, expected=200)
        self.assertTrue(rp["rescue_report"]["matched_takeover"])
        self.assertEqual(rp["order"]["status"], "completed")
        ins = self.c.must("GET", f"/api/instructions/{sc['iid']}")
        self.assertEqual(ins["report"]["result"], "arrived")

    def test_handover_before_takeover_rejected(self):
        _, did = self._d1(request_no="REQ-BT-D1")
        st, d = self.c.post(
            f"/api/rescue/dispatches/{did}/handover",
            {"request_no": "REQ-BT-HO", "team_id": self.w["rt1"],
             "responder": "高峰", "outcome": "returned"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "handover_before_takeover")


class TestRestartAndConcurrency(RescueBase):
    def test_rescue_state_survives_restart_and_continues(self):
        sc = self.make_r1_assisted(climber="重启救援")
        d = self.create_dispatch(
            self.dispatch_body_r1(sc["order"]["order_id"], self.w["rt1"],
                                  request_no="REQ-RS-D1"))
        did = d["dispatch"]["dispatch_id"]
        self.takeover(did, request_no="REQ-RS-TKO", seen="A", outcome="failed")
        self.restart_server()

        health = self.c.must("GET", "/api/health")
        self.assertEqual(health["status"], "ok")
        dj = self.c.must("GET", f"/api/rescue/dispatches/{did}")["dispatch"]
        self.assertEqual(dj["status"], "active")
        self.assertEqual(dj["takeover"]["verified_result"], "failed")
        self.assertEqual(dj["takeover"]["responder"], "高峰")
        # 重启后占用推导正确：EQ-001 在用，EQ-002 已释放
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual([e["equip_no"] for e in res["occupied_equipment"]],
                         ["EQ-001"])
        # 接管请求重放仍取回原结果（台账持久）
        st, replay = self.c.post(
            f"/api/rescue/dispatches/{did}/takeover",
            {"request_no": "REQ-RS-TKO", "team_id": self.w["rt1"],
             "responder": "高峰", "seen_platform_id": self.w["P"]["A"],
             "step_outcome": "failed"})
        self.assertEqual(st, 200)
        self.assertTrue(replay["duplicated"])
        # 重启后继续：晚到回报留存 -> 交回 -> 资源释放
        self.c.must("POST", f"/api/instructions/{sc['iid']}/reports",
                    {"result": "stayed"}, expected=200)
        ho = self.handover(did, request_no="REQ-RS-HO", outcome="returned",
                           platform="A")
        self.assertEqual(ho["dispatch"]["status"], "closed")
        res = self.c.must("GET", "/api/rescue/resources")
        self.assertEqual(res["summary"]["teams_occupied"], 0)
        self.assertEqual(res["summary"]["equipment_pieces_occupied"], 0)

    def test_concurrent_same_request_dispatch_single_created(self):
        sc = self.make_r1_assisted(climber="并发派工")
        body = self.dispatch_body_r1(sc["order"]["order_id"], self.w["rt1"],
                                     request_no="REQ-CONC-DSP")

        def send(_):
            return self.c.request("POST", "/api/rescue/dispatches", body)

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(send, range(8)))
        statuses = [s for s, _ in results]
        self.assertEqual(statuses.count(201), 1, results)
        self.assertEqual(statuses.count(200), 7, results)
        nos = {d["dispatch"]["dispatch_no"] for _, d in results}
        self.assertEqual(len(nos), 1)
        self.assertTrue(all(d.get("duplicated") for s, d in results if s == 200))

    def test_concurrent_distinct_requests_same_order_single_dispatch(self):
        sc = self.make_r1_assisted(climber="并发单")

        def send(i):
            body = self.dispatch_body_r1(
                sc["order"]["order_id"], self.w["rt1"],
                request_no=f"REQ-CONC-{i}")
            return self.c.request("POST", "/api/rescue/dispatches", body)

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(send, range(8)))
        self.assertEqual([s for s, _ in results].count(201), 1, results)
        for s, d in results:
            if s != 201:
                self.assertEqual(s, 409)
                self.assertEqual(d["error"]["code"], "order_already_dispatched",
                                 d)

    def test_concurrent_same_takeover_request_one_transition(self):
        sc = self.make_r1_assisted(climber="并发接管")
        d = self.create_dispatch(
            self.dispatch_body_r1(sc["order"]["order_id"], self.w["rt1"],
                                  request_no="REQ-CONC-T-D"))
        did = d["dispatch"]["dispatch_id"]
        body = {"request_no": "REQ-CONC-T", "team_id": self.w["rt1"],
                "responder": "高峰",
                "seen_platform_id": self.w["P"]["A"],
                "step_outcome": "failed"}

        def send(_):
            return self.c.request(
                "POST", f"/api/rescue/dispatches/{did}/takeover", body)

        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(send, range(6)))
        self.assertTrue(all(s == 200 for s, _ in results), results)
        not_dup = [d for _, d in results if not d.get("duplicated")]
        self.assertEqual(len(not_dup), 1)
        dj = self.c.must("GET", f"/api/rescue/dispatches/{did}")["dispatch"]
        self.assertEqual(dj["status"], "active")
        self.assertEqual(dj["takeover"]["verified_result"], "failed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
