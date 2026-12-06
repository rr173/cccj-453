"""HTTP-level tests for the ClimbGym backend.

Run from /workspace:

    python3 -m unittest discover -s tests -v

The suite spins up the real ThreadingHTTPServer on an ephemeral port with a
temporary SQLite file per test, so it exercises routing, transactions and
concurrency exactly like the sample and real deployment.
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
                f"{json.dumps(data, ensure_ascii=False, indent=2)[:2000]}")
        return data


def start_server(db_path: Path):
    httpd = make_server(str(db_path), "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever,
                             kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return httpd, thread, Client(f"http://127.0.0.1:{httpd.server_address[1]}")


def seed_world(c: Client) -> dict:
    """Two routes sharing H2/H5, each with enough alternatives for the
    claim safety rule at every step used in the tests."""
    wall = c.must("POST", "/api/walls",
                  {"code": "W", "name": "测试墙"}, expected=201)
    wid = wall["id"]
    p = {}
    for code, name in [("A", "入口"), ("B", "左台"), ("C", "中台"),
                       ("D", "左出口"), ("E", "右出口")]:
        p[code] = c.must("POST", f"/api/walls/{wid}/platforms",
                        {"code": code, "name": name}, expected=201)["id"]

    h = {}
    for i in range(1, 11):
        code = f"H{i}"
        h[code] = c.must("POST", f"/api/walls/{wid}/holes",
                         {"code": code}, expected=201)["id"]

    hold = {"H1": "hold-h1", "H2": "SHARED-H2", "H3": "hold-h3",
            "H4": "hold-h4", "H5": "SHARED-H5", "H6": "hold-h6",
            "H7": "hold-h7", "H8": "hold-h8", "H9": "hold-h9",
            "H10": "hold-h10-loop"}
    inst = {}
    for hc, code in hold.items():
        row = c.must("POST", f"/api/holes/{h[hc]}/install",
                     {"hold_code": code}, expected=201)
        inst[hc] = row["id"]
        c.must("POST", f"/api/installations/{row['id']}/inspections",
               {"result": "pass", "inspector": "tester"}, expected=201)

    r1 = c.must("POST", "/api/routes", {
        "code": "R1", "name": "红线", "wall_id": wid,
        "entry_platform_id": p["A"], "exit_platform_ids": [p["D"]],
        "transitions": [
            {"code": "t1 A-B", "from_platform_id": p["A"],
             "to_platform_id": p["B"], "hole_ids": [h["H1"], h["H2"]]},
            {"code": "t2 B-D", "from_platform_id": p["B"],
             "to_platform_id": p["D"], "hole_ids": [h["H3"]]},
            {"code": "t3 A-C", "from_platform_id": p["A"],
             "to_platform_id": p["C"], "hole_ids": [h["H4"]]},
            {"code": "t4 C-D", "from_platform_id": p["C"],
             "to_platform_id": p["D"], "hole_ids": [h["H5"]]},
            {"code": "t5 C-A-loop", "from_platform_id": p["C"],
             "to_platform_id": p["A"], "hole_ids": [h["H10"]]},
        ]}, expected=201)
    r2 = c.must("POST", "/api/routes", {
        "code": "R2", "name": "蓝线", "wall_id": wid,
        "entry_platform_id": p["A"], "exit_platform_ids": [p["E"]],
        "transitions": [
            {"code": "u1 A-C", "from_platform_id": p["A"],
             "to_platform_id": p["C"], "hole_ids": [h["H2"], h["H6"]]},
            {"code": "u2 C-E", "from_platform_id": p["C"],
             "to_platform_id": p["E"], "hole_ids": [h["H5"]]},
            {"code": "u3 A-B", "from_platform_id": p["A"],
             "to_platform_id": p["B"], "hole_ids": [h["H7"]]},
            {"code": "u4 B-E", "from_platform_id": p["B"],
             "to_platform_id": p["E"], "hole_ids": [h["H8"]]},
            {"code": "u5 C-B", "from_platform_id": p["C"],
             "to_platform_id": p["B"], "hole_ids": [h["H9"]]},
        ]}, expected=201)
    t1_ids = {t["code"]: t["transition_id"]
              for v in r1["versions"] for t in v["transitions"]}
    t2_ids = {t["code"]: t["transition_id"]
              for v in r2["versions"] for t in v["transitions"]}
    return {"wid": wid, "P": p, "H": h, "I": inst, "r1": r1, "r2": r2,
            "t1": t1_ids["t1 A-B"], "t3": t1_ids["t3 A-C"],
            "u1": t2_ids["u1 A-C"], "u2": t2_ids["u2 C-E"]}


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "climbgym_test.db"
        self.httpd, self.thread, self.c = start_server(self.db_path)
        self.w = seed_world(self.c)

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

    def open_order(self, route_key="r1", climber="选手甲", trainer="教练"):
        return self.c.must("POST", "/api/orders",
                           {"route_id": self.w[route_key]["id"],
                            "climber_code": climber, "trainer": trainer},
                           expected=201)

    def hole_current_install(self, code):
        holes = self.c.must("GET", "/api/holes")["holes"]
        row = next(x for x in holes if x["code"] == code)
        return row["current_installation"]


class TestHealthAndSetup(BaseCase):
    def test_health_and_overview(self):
        h = self.c.must("GET", "/api/health")
        self.assertEqual(h["status"], "ok")
        ov = self.c.must("GET", "/api/overview")
        self.assertEqual(ov["counts"]["walls"], 1)
        self.assertEqual(ov["counts"]["holes"], 10)
        self.assertEqual(ov["counts"]["installations_current"], 10)
        self.assertEqual(ov["counts"]["routes"], 2)
        self.assertEqual(ov["counts"]["faults_active"], 0)

    def test_each_hole_at_most_one_current_install(self):
        st, d = self.c.post(f"/api/holes/{self.w['H']['H1']}/install",
                            {"hold_code": "duplicate"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "hole_occupied")

    def test_issue_order_requires_usable_exit_path(self):
        # 一条只有未检验岩点的线路 -> 开单被拒
        wid = self.w["wid"]
        pa = self.c.must("POST", f"/api/walls/{wid}/platforms",
                          {"code": "Z-A"}, expected=201)["id"]
        pz = self.c.must("POST", f"/api/walls/{wid}/platforms",
                         {"code": "Z-D"}, expected=201)["id"]
        hz = self.c.must("POST", f"/api/walls/{wid}/holes",
                         {"code": "HZ"}, expected=201)["id"]
        self.c.must("POST", f"/api/holes/{hz}/install",
                    {"hold_code": "uninspected"}, expected=201)
        rz = self.c.must("POST", "/api/routes", {
            "code": "R-Z", "name": "坏线路", "wall_id": wid,
            "entry_platform_id": pa, "exit_platform_ids": [pz],
            "transitions": [{"code": "z1", "from_platform_id": pa,
                             "to_platform_id": pz, "hole_ids": [hz]}]},
            expected=201)
        st, d = self.c.post("/api/orders",
                            {"route_id": rz["id"], "climber_code": "x"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "no_exit_path")

    def test_failed_inspection_makes_install_unusable(self):
        iid = self.w["I"]["H1"]
        self.c.must("POST", f"/api/installations/{iid}/inspections",
                    {"result": "fail", "inspector": "q"}, expected=201)
        view = self.c.must("GET", f"/api/installations/{iid}")
        self.assertFalse(view["usable"])
        self.assertEqual(view["unusable_reason"], "latest_inspection_failed")


class TestOrderLifecycle(BaseCase):
    def test_order_pinned_to_route_version(self):
        o = self.open_order()
        v1 = o["route"]["version_id"]
        r1id = self.w["r1"]["id"]
        # 发布 v2（不同的图），老单仍固定 v1
        v2 = self.c.must("POST", f"/api/routes/{r1id}/versions", {
            "entry_platform_id": self.w["P"]["A"],
            "exit_platform_ids": [self.w["P"]["D"]],
            "transitions": [{"code": "v2-direct",
                             "from_platform_id": self.w["P"]["A"],
                             "to_platform_id": self.w["P"]["D"],
                             "hole_ids": [self.w["H"]["H1"]]}]}, expected=201)
        self.assertEqual(v2["current_version_id"], v2["versions"][-1]["version_id"])
        o2 = self.open_order(climber="乙")
        self.assertEqual(o2["route"]["version_id"], v2["versions"][-1]["version_id"])
        got = self.c.must("GET", f"/api/orders/{o['order_id']}")
        self.assertEqual(got["route"]["version_id"], v1)

    def test_full_completion_only_at_exit(self):
        o = self.open_order(route_key="r2", climber="小夏", trainer="陈")
        nxt = self.c.must("GET", f"/api/orders/{o['order_id']}/next")
        u1 = next(t for t in nxt["transitions"] if t["transition_id"] == self.w["u1"])
        self.assertTrue(u1["claimable"])
        claim = self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                            {"transition_id": self.w["u1"]}, expected=201)
        iid = claim["instruction"]["instruction_id"]
        self.assertEqual([h["installation_id"] for h in claim["instruction"]["holds"]],
                         [self.w["I"]["H2"], self.w["I"]["H6"]])
        rep = self.c.must("POST", f"/api/instructions/{iid}/reports",
                          {"result": "arrived", "reporter": "field"})
        self.assertEqual(rep["order"]["position"]["code"], "C")
        self.assertEqual(rep["order"]["status"], "active")

        claim2 = self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                             {"transition_id": self.w["u2"]}, expected=201)
        iid2 = claim2["instruction"]["instruction_id"]
        done = self.c.must("POST", f"/api/instructions/{iid2}/reports",
                           {"result": "arrived"})
        self.assertEqual(done["order"]["status"], "completed")
        self.assertIsNotNone(done["order"]["completed_at"])
        final = self.c.must("GET", f"/api/orders/{o['order_id']}")
        self.assertEqual(len(final["reports"]), 2)
        self.assertEqual(final["pending_instruction"], None)

    def test_stayed_marks_transition_failed_and_report_resend_rules(self):
        o = self.open_order(climber="小林")
        claim = self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                            {"transition_id": self.w["t1"]}, expected=201)
        iid = claim["instruction"]["instruction_id"]

        rep = self.c.must("POST", f"/api/instructions/{iid}/reports",
                          {"result": "stayed", "reporter": "海"})
        self.assertFalse(rep["duplicated"])
        self.assertEqual(rep["order"]["position"]["code"], "A")
        self.assertIn(self.w["t1"], rep["order"]["failed_transition_ids"])

        # 同一张单不能再请领同一条过渡
        st, d = self.c.post(f"/api/orders/{o['order_id']}/claims",
                            {"transition_id": self.w["t1"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "transition_failed_for_order")

        # 同结果重送 -> 取回原结果
        st, d = self.c.post(f"/api/instructions/{iid}/reports",
                            {"result": "stayed"})
        self.assertEqual(st, 200)
        self.assertTrue(d["duplicated"])
        self.assertEqual(d["report"]["result"], "stayed")

        # 冲突回报 -> 拒绝，原结果不变
        st, d = self.c.post(f"/api/instructions/{iid}/reports",
                            {"result": "arrived"})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "conflicting_report")
        ins = self.c.must("GET", f"/api/instructions/{iid}")
        self.assertEqual(ins["report"]["result"], "stayed")

    def test_claim_unsafe_when_failure_strands_order(self):
        o = self.open_order(climber="卡住的选手")
        self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                    {"transition_id": self.w["t1"]}, expected=201)
        o_pending = self.c.must("GET", f"/api/orders/{o['order_id']}")
        iid = o_pending["pending_instruction"]["instruction_id"]
        self.c.must("POST", f"/api/instructions/{iid}/reports",
                    {"result": "stayed"})
        # t3 A->C：成功可到 D；但若 t3 也失败，A 台只剩已禁用的 t1 -> 不安全
        nxt = self.c.must("GET", f"/api/orders/{o['order_id']}/next")
        t3 = next(t for t in nxt["transitions"]
                  if t["transition_id"] == self.w["t3"])
        self.assertFalse(t3["claimable"])
        self.assertEqual(t3["block_reason"], "claim_unsafe")
        st, d = self.c.post(f"/api/orders/{o['order_id']}/claims",
                            {"transition_id": self.w["t3"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "claim_unsafe")


class TestConcurrency(BaseCase):
    def test_concurrent_claims_single_winner(self):
        o = self.open_order(climber="并发选手")
        oid = o["order_id"]
        tid = self.w["t1"]

        def claim(_):
            return self.c.request("POST", f"/api/orders/{oid}/claims",
                                  {"transition_id": tid})

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(claim, range(8)))
        statuses = [s for s, _ in results]
        self.assertEqual(statuses.count(201), 1, results)
        for s, d in results:
            if s != 201:
                self.assertEqual(s, 409)
                self.assertEqual(d["error"]["code"], "step_pending", d)

        order = self.c.must("GET", f"/api/orders/{oid}")
        self.assertIsNotNone(order["pending_instruction"])
        winner = next(d for s, d in results if s == 201)
        self.assertEqual(order["pending_instruction"]["instruction_id"],
                         winner["instruction"]["instruction_id"])

    def test_concurrent_same_report_one_applied_rest_duplicate(self):
        o = self.open_order(climber="回报并发")
        claim = self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                            {"transition_id": self.w["t1"]}, expected=201)
        iid = claim["instruction"]["instruction_id"]

        def report(_):
            return self.c.request("POST", f"/api/instructions/{iid}/reports",
                                 {"result": "stayed", "reporter": "race"})

        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(report, range(6)))
        self.assertTrue(all(s == 200 for s, _ in results), results)
        duplicated = [d["duplicated"] for _, d in results]
        self.assertEqual(duplicated.count(False), 1, duplicated)
        order = self.c.must("GET", f"/api/orders/{o['order_id']}")
        self.assertIsNone(order["pending_instruction"])
        self.assertEqual(order["position"]["code"], "A")
        self.assertIn(self.w["t1"], order["failed_transition_ids"])

    def test_op_log_seq_is_monotonic_total_order(self):
        o = self.open_order()
        self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                    {"transition_id": self.w["t1"]}, expected=201)
        ops = self.c.must("GET", "/api/ops?limit=500")["operations"]
        seqs = [op["seq"] for op in ops]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        health = self.c.must("GET", "/api/health")
        self.assertEqual(health["operation_seq"], seqs[-1])
        self.assertTrue(any(op["op"] == "claim" for op in ops))

    def test_concurrent_order_creation_all_persist_unique(self):
        def create(i):
            return self.c.request("POST", "/api/orders",
                                  {"route_id": self.w["r1"]["id"],
                                   "climber_code": f"并发选手-{i}"})
        with ThreadPoolExecutor(max_workers=10) as ex:
            results = list(ex.map(create, range(10)))
        self.assertTrue(all(s == 201 for s, _ in results), results)
        nos = [d["order_no"] for _, d in results]
        self.assertEqual(len(set(nos)), 10)
        listed = self.c.must("GET", "/api/orders?status=active")["orders"]
        self.assertGreaterEqual(len(listed), 10)


class TestModificationGate(BaseCase):
    def _plan_swap_h2_h3(self):
        return [
            {"action": "remove", "hole_id": self.w["H"]["H2"],
             "installation_id": self.w["I"]["H2"]},
            {"action": "install", "hole_id": self.w["H"]["H2"],
             "hold_code": "NEW-H2"},
            {"action": "remove", "hole_id": self.w["H"]["H3"],
             "installation_id": self.w["I"]["H3"]},
            {"action": "install", "hole_id": self.w["H"]["H3"],
             "hold_code": "NEW-H3"},
        ]

    def test_delayed_report_changes_batch_feasibility_and_full_flow(self):
        o1 = self.open_order(route_key="r1", climber="小林", trainer="周")
        o2 = self.open_order(route_key="r2", climber="小夏", trainer="陈")
        plan = self._plan_swap_h2_h3()

        # 无未决步骤时：两张单都有避开 H2/H3 的备选路径 -> 允许
        ev = self.c.must("POST", "/api/modifications/evaluate", {"items": plan})
        self.assertTrue(ev["allowed"], json.dumps(ev, ensure_ascii=False))
        self.assertEqual(ev["summary"]["open_orders_checked"], 2)

        # O1 请领使用共用 H2 的 t1，然后回报延迟
        claim = self.c.must("POST", f"/api/orders/{o1['order_id']}/claims",
                            {"transition_id": self.w["t1"]}, expected=201)
        iid = claim["instruction"]["instruction_id"]
        self.assertIn(self.w["I"]["H2"],
                      [h["installation_id"] for h in claim["instruction"]["holds"]])

        # 延迟期间同一批次被拒：未决安装不保 + 目的台 B 失去 H3 出口
        ev2 = self.c.must("POST", "/api/modifications/evaluate", {"items": plan})
        self.assertFalse(ev2["allowed"])
        codes = {b["code"] for a in ev2["affected_orders"]
                 for b in a["blockers"]}
        self.assertIn("pending_installation_not_guaranteed", codes)
        self.assertIn("no_exit_path_after_batch", codes)
        self.assertEqual(ev2["pending_instructions"][0]["instruction_id"], iid)

        st, rej = self.c.post("/api/modifications", {"items": plan})
        self.assertEqual(st, 409)
        self.assertEqual(rej["error"]["code"], "modification_rejected")
        mid = rej["error"]["details"]["modification"]["id"]
        rec = self.c.must("GET", f"/api/modifications/{mid}")
        self.assertEqual(rec["status"], "rejected")
        # 现场原样
        h2 = self.hole_current_install("H2")
        self.assertEqual(h2["id"], self.w["I"]["H2"])

        # 故障 H3 -> O1 立即进入协助名单（目的台 B 路径失效）
        fr = self.c.must("POST", "/api/faults",
                          {"installation_id": self.w["I"]["H3"],
                           "reporter": "海"}, expected=201)
        assist = self.c.must("GET", "/api/assistance")
        self.assertIn(o1["order_no"], [o["order_no"] for o in assist["orders"]])

        # 仍可如实回报原未决动作（stayed）
        rep = self.c.must("POST", f"/api/instructions/{iid}/reports",
                          {"result": "stayed"})
        self.assertEqual(rep["order"]["position"]["code"], "A")

        # 修理 + 针对当前安装复检 -> 协助清空
        self.c.must("POST", f"/api/faults/{fr['fault']['id']}/resolve",
                    {"resolver": "吴"})
        self.c.must("POST", f"/api/installations/{self.w['I']['H3']}/inspections",
                    {"result": "pass", "inspector": "林"}, expected=201)
        self.assertEqual(self.c.must("GET", "/api/assistance")["count"], 0)

        # 延迟解除后批次重新允许并应用
        ev3 = self.c.must("POST", "/api/modifications/evaluate", {"items": plan})
        self.assertTrue(ev3["allowed"], json.dumps(ev3, ensure_ascii=False))
        mod = self.c.must("POST", "/api/modifications",
                          {"items": plan, "requester": "吴"}, expected=201)
        self.assertEqual(mod["status"], "applied")
        new_h2 = next(i["installation_id"] for i in mod["item_records"]
                      if i["action"] == "install" and i["hole_id"] == self.w["H"]["H2"])
        new_h3 = next(i["installation_id"] for i in mod["item_records"]
                      if i["action"] == "install" and i["hole_id"] == self.w["H"]["H3"])
        self.assertNotEqual(new_h2, self.w["I"]["H2"])
        view = self.c.must("GET", f"/api/installations/{new_h2}")
        self.assertFalse(view["usable"])
        self.assertEqual(view["unusable_reason"], "not_inspected")

        # 新点未检验 -> O2 的 u1 不能请领
        st, d = self.c.post(f"/api/orders/{o2['order_id']}/claims",
                            {"transition_id": self.w["u1"]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "transition_unavailable")

        # 新安装必须重新检验；合格后 O2 可继续并完成
        for nid in (new_h2, new_h3):
            r = self.c.must("POST", f"/api/installations/{nid}/inspections",
                            {"result": "pass", "inspector": "林"}, expected=201)
            self.assertTrue(r["installation"]["usable"])
        cl = self.c.must("POST", f"/api/orders/{o2['order_id']}/claims",
                        {"transition_id": self.w["u1"]}, expected=201)
        i2 = cl["instruction"]["instruction_id"]
        self.c.must("POST", f"/api/instructions/{i2}/reports", {"result": "arrived"})
        cl2 = self.c.must("POST", f"/api/orders/{o2['order_id']}/claims",
                          {"transition_id": self.w["u2"]}, expected=201)
        i3 = cl2["instruction"]["instruction_id"]
        done = self.c.must("POST", f"/api/instructions/{i3}/reports",
                           {"result": "arrived"})
        self.assertEqual(done["order"]["status"], "completed")

    def test_invalid_batch_is_rejected_without_partial_effect(self):
        st, d = self.c.post("/api/modifications", {"items": [
            {"action": "remove", "hole_id": self.w["H"]["H1"],
             "installation_id": self.w["I"]["H1"]},
            {"action": "install", "hole_id": 999999, "hold_code": "ghost"},
        ]})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "modification_rejected")
        self.assertTrue(d["error"]["details"]["evaluation"]["errors"])
        # 第一项也没有生效
        h1 = self.hole_current_install("H1")
        self.assertEqual(h1["id"], self.w["I"]["H1"])

    def test_batch_swap_creates_new_installation_records(self):
        old = self.w["I"]["H1"]
        mod = self.c.must("POST", "/api/modifications", {"items": [
            {"action": "remove", "hole_id": self.w["H"]["H1"],
             "installation_id": old},
            {"action": "install", "hole_id": self.w["H"]["H1"],
             "hold_code": "SAME-PHYSICAL-HOLD-REINSTALLED"},
        ]}, expected=201)
        new_id = next(i["installation_id"] for i in mod["item_records"]
                      if i["action"] == "install")
        self.assertNotEqual(new_id, old)
        old_view = self.c.must("GET", f"/api/installations/{old}")
        self.assertIsNotNone(old_view["removed_at"])
        # 旧安装不能再拆一次
        st, d = self.c.post(f"/api/installations/{old}/remove", {})
        self.assertEqual(st, 409)
        self.assertEqual(d["error"]["code"], "installation_removed")
        # 同一件岩点重装是新安装，检验不继承
        new_view = self.c.must("GET", f"/api/installations/{new_id}")
        self.assertFalse(new_view["usable"])
        self.assertEqual(new_view["inspections"], [])


class TestFaultAndRecovery(BaseCase):
    def test_pending_install_fault_flags_assistance_and_report_still_works(self):
        o = self.open_order(climber="故障选手")
        claim = self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                            {"transition_id": self.w["t1"]}, expected=201)
        iid = claim["instruction"]["instruction_id"]

        fr = self.c.must("POST", "/api/faults",
                         {"installation_id": self.w["I"]["H2"],
                          "note": "共用点开裂"}, expected=201)
        assist = self.c.must("GET", "/api/assistance")
        self.assertEqual(assist["count"], 1)
        ao = assist["orders"][0]
        self.assertEqual(ao["order_no"], o["order_no"])
        self.assertEqual(ao["climber_code"], "故障选手")  # 协助名单含选手/教练
        self.assertEqual(ao["trainer"], "教练")
        codes = {r["code"] for r in ao["assistance_reasons"]}
        self.assertIn("pending_installation_unusable", codes)
        # 故障上报响应本身也带受影响单
        self.assertTrue(any(x["order_no"] == o["order_no"]
                            for x in fr["assistance_orders"]))

        # 协助状态下仍可如实回报原未决动作
        rep = self.c.must("POST", f"/api/instructions/{iid}/reports",
                          {"result": "stayed"})
        self.assertFalse(rep["order"]["assistance_required"])

        # 修理 + 复检当前安装后恢复
        self.c.must("POST", f"/api/faults/{fr['fault']['id']}/resolve",
                    {"resolver": "维修"})
        self.c.must("POST", f"/api/installations/{self.w['I']['H2']}/inspections",
                    {"result": "pass", "inspector": "复检员"}, expected=201)
        self.assertEqual(self.c.must("GET", "/api/assistance")["count"], 0)

    def test_fault_must_be_accepted_even_when_all_paths_die(self):
        # 单孔线性线路：唯一过渡所需岩点故障 -> 从唯一位置无离场路径
        wid = self.w["wid"]
        pa = self.c.must("POST", f"/api/walls/{wid}/platforms",
                          {"code": "F-A"}, expected=201)["id"]
        pd = self.c.must("POST", f"/api/walls/{wid}/platforms",
                         {"code": "F-D"}, expected=201)["id"]
        hf = self.c.must("POST", f"/api/walls/{wid}/holes",
                         {"code": "HF"}, expected=201)["id"]
        inst = self.c.must("POST", f"/api/holes/{hf}/install",
                           {"hold_code": "critical"}, expected=201)
        self.c.must("POST", f"/api/installations/{inst['id']}/inspections",
                    {"result": "pass"}, expected=201)
        rt = self.c.must("POST", "/api/routes", {
            "code": "R-F", "name": "单线", "wall_id": wid,
            "entry_platform_id": pa, "exit_platform_ids": [pd],
            "transitions": [{"code": "f1", "from_platform_id": pa,
                             "to_platform_id": pd, "hole_ids": [hf]}]},
            expected=201)
        o = self.c.must("POST", "/api/orders",
                        {"route_id": rt["id"], "climber_code": "孤线选手"},
                        expected=201)
        # 上报该当前安装缺陷：必须受理
        st, d = self.c.post("/api/faults",
                            {"installation_id": inst["id"], "note": "断了"})
        self.assertEqual(st, 201, d)
        assist = self.c.must("GET", "/api/assistance")
        self.assertIn(o["order_no"], [x["order_no"] for x in assist["orders"]])
        reason_codes = {r["code"] for x in assist["orders"]
                        if x["order_no"] == o["order_no"]
                        for r in x["assistance_reasons"]}
        self.assertIn("no_exit_path", reason_codes)


class TestRestart(BaseCase):
    def test_state_survives_restart(self):
        o = self.open_order(climber="重启选手")
        claim = self.c.must("POST", f"/api/orders/{o['order_id']}/claims",
                            {"transition_id": self.w["t1"]}, expected=201)
        iid = claim["instruction"]["instruction_id"]
        # t1 的指令快照包含 H1 上的 I1，拆 H1 必须被闸门拒绝并留档
        plan = [{"action": "remove", "hole_id": self.w["H"]["H1"],
                 "installation_id": self.w["I"]["H1"]}]
        st, rej = self.c.post("/api/modifications", {"items": plan})
        self.assertEqual(st, 409)
        mid = rej["error"]["details"]["modification"]["id"]

        self.restart_server()
        health = self.c.must("GET", "/api/health")
        self.assertEqual(health["status"], "ok")
        og = self.c.must("GET", f"/api/orders/{o['order_id']}")
        self.assertEqual(og["status"], "active")
        self.assertEqual(og["pending_instruction"]["instruction_id"], iid)
        ins = self.c.must("GET", f"/api/instructions/{iid}")
        self.assertEqual(ins["status"], "pending")
        mod = self.c.must("GET", f"/api/modifications/{mid}")
        self.assertEqual(mod["status"], "rejected")
        # 重启后仍可回报并推进
        rep = self.c.must("POST", f"/api/instructions/{iid}/reports",
                          {"result": "stayed"})
        self.assertEqual(rep["order"]["position"]["code"], "A")


if __name__ == "__main__":
    unittest.main(verbosity=2)
