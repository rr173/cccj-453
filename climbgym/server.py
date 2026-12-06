"""Local HTTP backend for the climbing-gym modification workflow.

Stdlib ``http.server`` only.  Run::

    python3 -m climbgym.server --db ./climbgym.db --host 127.0.0.1 --port 8000

The API is JSON in / JSON out.  See README.md for the full calling guide.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import booking, coursepack, domain, rescue
from .db import connect as db_connect
from .db import init_db, read_tx, write_tx


class ApiHandler(BaseHTTPRequestHandler):
    DB_PATH: str = "climbgym.db"
    PAY_URL: str | None = None  # 独立模拟付款服务地址（--pay-url）
    daemon_threads = True
    server_version = "ClimbGymBackend/1.0"

    # -- plumbing -----------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # quiet by default
        if os.environ.get("CLIMBGYM_VERBOSE"):
            sys.stderr.write("[http] %s - %s\n" % (self.address_string(),
                                                    fmt % args))

    def _send_json(self, status: int, payload) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2,
                          default=str).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise domain.DomainError(400, "bad_json",
                                     f"请求体不是合法 JSON: {e}")
        if not isinstance(data, dict):
            raise domain.DomainError(400, "bad_body", "JSON 请求体必须是对象")
        return data

    def handle_request(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in
                 urllib.parse.parse_qs(parsed.query).items()}
        body: dict = {}
        if self.command in ("POST", "PUT", "PATCH"):
            try:
                body = self._read_json_body()
            except domain.DomainError as e:
                self._send_json(e.status, {"error": {
                    "code": e.code, "message": e.message,
                    "details": e.details}})
                return

        conn = db_connect(self.DB_PATH)
        try:
            for method, pattern, fn in ROUTES:
                if method != self.command:
                    continue
                m = re.match(pattern, path)
                if not m:
                    continue
                if fn is h_sync_refund:
                    # 该处理器需要本服务实例的 PAY_URL 配置
                    status, payload = fn(conn, m, body, query, self)
                else:
                    status, payload = fn(conn, m, body, query)
                self._send_json(status, payload)
                return
            self._send_json(404, {"error": {
                "code": "not_found",
                "message": f"无此路由: {self.command} {path}"}})
        except domain.DomainError as e:
            self._send_json(e.status, {"error": {
                "code": e.code, "message": e.message,
                "details": e.details}})
        except sqlite3.IntegrityError as e:
            self._send_json(409, {"error": {
                "code": "integrity_error", "message": f"数据库约束冲突: {e}"}})
        except Exception as e:  # noqa: BLE001 - last-resort 500
            sys.stderr.write(f"[server] unhandled: {e!r}\n")
            self._send_json(500, {"error": {
                "code": "internal_error", "message": str(e)}})
        finally:
            conn.close()

    def do_GET(self) -> None:
        self.handle_request()

    def do_POST(self) -> None:
        self.handle_request()


# ---------------------------------------------------------------------------
# Route handlers: each returns (http_status, jsonable_payload)
# ---------------------------------------------------------------------------

def h_index(conn, m, body, q):
    return 200, {
        "service": "climbgym-backend",
        "description": "室内攀岩馆共用岩点改装协调后端（本地模拟，不接设备）",
        "version": "1.0.0",
        "endpoints": sorted({p for _, p in ROUTE_PATHS}),
        "docs": "见 README.md《调用说明》",
    }


def h_health(conn, m, body, q):
    seq = conn.execute("SELECT COALESCE(MAX(seq),0) FROM op_log").fetchone()[0]
    db_file = conn.execute("PRAGMA database_list").fetchone()[2]
    return 200, {"status": "ok", "db_path": db_file or ApiHandler.DB_PATH,
                 "operation_seq": seq}


# -- walls / platforms / holes ---------------------------------------------

def h_create_wall(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.create_wall(conn, body)


def h_list_walls(conn, m, body, q):
    walls = domain._rows(conn, "SELECT * FROM walls ORDER BY id")
    for w in walls:
        w["platform_count"] = conn.execute(
            "SELECT COUNT(*) FROM platforms WHERE wall_id=?", (w["id"],)).fetchone()[0]
        w["hole_count"] = conn.execute(
            "SELECT COUNT(*) FROM holes WHERE wall_id=?", (w["id"],)).fetchone()[0]
    return 200, {"walls": walls}


def h_get_wall(conn, m, body, q):
    return 200, domain.wall_json(conn, int(m.group("wid")))


def h_add_platform(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.add_platform(conn, int(m.group("wid")), body)


def h_add_hole(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.add_hole(conn, int(m.group("wid")), body)


def h_list_platforms(conn, m, body, q):
    return 200, {"platforms": domain._rows(
        conn, """SELECT p.*, w.code AS wall_code, w.name AS wall_name
                 FROM platforms p JOIN walls w ON w.id=p.wall_id ORDER BY p.id""")}


def h_list_holes(conn, m, body, q):
    holes = []
    for h in domain._rows(conn, """
            SELECT h.*, w.code AS wall_code, w.name AS wall_name
            FROM holes h JOIN walls w ON w.id=h.wall_id ORDER BY h.id"""):
        hj = domain.hole_json(conn, h["id"])
        h["current_installation"] = hj.get("current_installation")
        holes.append(h)
    return 200, {"holes": holes}


# -- routes -----------------------------------------------------------------

def h_create_route(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.create_route(conn, body)


def h_list_routes(conn, m, body, q):
    ids = [r["id"] for r in domain._rows(conn, "SELECT id FROM routes ORDER BY id")]
    return 200, {"routes": [domain.route_json(conn, rid) for rid in ids]}


def h_get_route(conn, m, body, q):
    return 200, domain.route_json(conn, int(m.group("rid")))


def h_create_version(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.create_route_version(conn, int(m.group("rid")), body)


def h_get_version(conn, m, body, q):
    vid = int(m.group("vid"))
    g = domain.version_graph(conn, vid)
    pmap = domain.platforms_map(conn)
    hmap = domain.holes_map(conn)
    g["entry_platform"] = domain.platform_view(pmap, g["entry_platform_id"])
    g["exit_platforms"] = [domain.platform_view(pmap, pid)
                           for pid in g["exit_platform_ids"]]
    for t in g["transitions"]:
        t["from_platform"] = domain.platform_view(pmap, t["from_platform_id"])
        t["to_platform"] = domain.platform_view(pmap, t["to_platform_id"])
        t["required_holes"] = [
            {"hole_id": hid, "hole_code": hmap.get(hid, {}).get("code")}
            for hid in t["hole_ids"]]
    return 200, g


# -- installations / inspections / faults ---------------------------------

def h_install_hold(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.install_hold(conn, int(m.group("hid")), body)


def h_remove_installation(conn, m, body, q):
    with write_tx(conn):
        return 200, domain.remove_installation(conn, int(m.group("iid")), body)


def h_list_installations(conn, m, body, q):
    current_only = q.get("current", "") in ("1", "true", "yes")
    hole_id = int(q["hole_id"]) if q.get("hole_id") else None
    return 200, {"installations": domain.list_installations(
        conn, current_only=current_only, hole_id=hole_id)}


def h_get_installation(conn, m, body, q):
    return 200, domain.installation_view(conn, int(m.group("iid")))


def h_add_inspection(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.add_inspection(conn, int(m.group("iid")), body)


def h_report_fault(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.report_fault(conn, body)


def h_list_faults(conn, m, body, q):
    active_only = q.get("active", "") in ("1", "true", "yes")
    return 200, {"faults": domain.list_faults(conn, active_only=active_only)}


def h_resolve_fault(conn, m, body, q):
    with write_tx(conn):
        return 200, domain.resolve_fault(conn, int(m.group("fid")), body)


# -- orders -----------------------------------------------------------------

def h_create_order(conn, m, body, q):
    with write_tx(conn):
        return 201, domain.create_order(conn, body)


def h_list_orders(conn, m, body, q):
    status = q.get("status", "active")
    if status == "all":
        rows = domain._rows(conn, "SELECT id FROM orders ORDER BY id")
    else:
        rows = domain._rows(conn, "SELECT id FROM orders WHERE status=? ORDER BY id",
                            (status,))
    return 200, {"orders": [domain.order_json(conn, conn.execute(
        "SELECT * FROM orders WHERE id=?", (r["id"],)).fetchone()) for r in rows]}


def h_get_order(conn, m, body, q):
    o = conn.execute("SELECT * FROM orders WHERE id=?",
                     (int(m.group("oid")),)).fetchone()
    if o is None:
        raise domain.DomainError(404, "order_not_found", "训练单不存在")
    return 200, domain.order_json(conn, o)


def h_order_next(conn, m, body, q):
    return 200, domain.next_transitions(conn, int(m.group("oid")))


def h_claim(conn, m, body, q):
    tid = body.get("transition_id")
    if tid is None:
        raise domain.DomainError(400, "missing_transition",
                                 "body 需要 transition_id")
    with write_tx(conn):
        return 201, domain.claim_step(conn, int(m.group("oid")), int(tid))


def h_cancel_order(conn, m, body, q):
    with write_tx(conn):
        return 200, domain.cancel_order(conn, int(m.group("oid")), body)


def h_get_instruction(conn, m, body, q):
    return 200, domain.instruction_json(conn, int(m.group("iid")))


def h_report(conn, m, body, q):
    with write_tx(conn):
        return 200, domain.report_step(conn, int(m.group("iid")), body)


# -- modifications ----------------------------------------------------------

def h_evaluate_modification(conn, m, body, q):
    return 200, domain.evaluate_batch(conn, body.get("items"))


def h_submit_modification(conn, m, body, q):
    # submit_modification manages its own IMMEDIATE transaction so that a
    # rejected batch can still be persisted as a rejected record.
    mod = domain.submit_modification(conn, body)
    return 201, mod


def h_list_modifications(conn, m, body, q):
    rows = domain._rows(conn, "SELECT id FROM modifications ORDER BY id DESC")
    return 200, {"modifications": [
        domain.modification_json(conn, conn.execute(
            "SELECT * FROM modifications WHERE id=?", (r["id"],)).fetchone())
        for r in rows]}


def h_get_modification(conn, m, body, q):
    mrow = conn.execute("SELECT * FROM modifications WHERE id=?",
                        (int(m.group("mid")),)).fetchone()
    if mrow is None:
        raise domain.DomainError(404, "modification_not_found", "改装批次不存在")
    return 200, domain.modification_json(conn, mrow)


# -- group classes: sessions / appointments / swap sheets / check-in --------

def h_create_session(conn, m, body, q):
    with write_tx(conn):
        booking.sweep_expired(conn)
        return 201, booking.create_session(conn, body)


def h_list_sessions(conn, m, body, q):
    include_ended = q.get("include_ended", "") in ("1", "true", "yes")
    route_id = int(q["route_id"]) if q.get("route_id") else None
    return 200, {"sessions": booking.list_sessions(
        conn, include_ended=include_ended, route_id=route_id)}


def h_get_session(conn, m, body, q):
    return 200, booking.session_json(conn, int(m.group("sid")))


def h_session_roster(conn, m, body, q):
    return 200, booking.session_roster(conn, int(m.group("sid")))


def h_book_appointment(conn, m, body, q):
    with write_tx(conn):
        booking.sweep_expired(conn)
        return 201, booking.book_appointment(conn, body)


def h_list_appointments(conn, m, body, q):
    status = q.get("status")
    session_id = int(q["session_id"]) if q.get("session_id") else None
    return 200, {"appointments": booking.list_appointments(
        conn, status=status, session_id=session_id)}


def h_get_appointment(conn, m, body, q):
    return 200, booking.appointment_json(conn, int(m.group("aid")))


def h_cancel_appointment(conn, m, body, q):
    with write_tx(conn):
        booking.sweep_expired(conn)
        return 200, booking.cancel_appointment(
            conn, int(m.group("aid")), body)


def h_create_swap_sheet(conn, m, body, q):
    with write_tx(conn):
        booking.sweep_expired(conn)
        result = booking.create_swap_sheet(conn, body)
        # 无组可换：不建单，200 返回评估结果；正常建单 201。
        return (201 if result.get("created") else 200), result


def h_list_swap_sheets(conn, m, body, q):
    status = q.get("status")
    return 200, {"swap_sheets": booking.list_swap_sheets(conn, status=status)}


def h_get_swap_sheet(conn, m, body, q):
    return 200, booking.swap_sheet_json(conn, int(m.group("swid")))


def h_swap_reply(conn, m, body, q):
    with write_tx(conn):
        booking.sweep_expired(conn)
        return 200, booking.reply_swap_sheet(
            conn, int(m.group("swid")), int(m.group("aid")), body)


def h_checkin(conn, m, body, q):
    with write_tx(conn):
        booking.sweep_expired(conn)
        return 201, booking.checkin(conn, body)


def h_list_checkins(conn, m, body, q):
    session_id = int(q["session_id"]) if q.get("session_id") else None
    arrangement_id = int(q["arrangement_id"]) if q.get("arrangement_id") else None
    return 200, {"checkins": booking.list_checkins(
        conn, session_id=session_id, arrangement_id=arrangement_id)}


# -- 家庭课包：家庭账户 / 购买批次 / 扣课回执 / 退款 --------------------------

def h_create_family(conn, m, body, q):
    with write_tx(conn):
        return 201, coursepack.create_family(conn, body)


def h_list_families(conn, m, body, q):
    return 200, {"families": coursepack.list_families(conn)}


def h_get_family(conn, m, body, q):
    code = urllib.parse.unquote(m.group("fcode"))
    return 200, coursepack.family_json(
        conn, coursepack.family_row(conn, code)["id"])


def h_register_batch(conn, m, body, q):
    code = urllib.parse.unquote(m.group("fcode"))
    with write_tx(conn):
        created, view = coursepack.register_batch(conn, code, body)
        # 同原付款编号同内容重送：200 取回原登记；新登记 201。
        if not created:
            view = {**view, "duplicated": True}
        return (201 if created else 200), view


def h_get_batch(conn, m, body, q):
    return 200, coursepack.batch_json(conn, int(m.group("bid")))


def h_apply_refund(conn, m, body, q):
    with write_tx(conn):
        created, view = coursepack.apply_refund(conn, body)
        if not created:
            view = {**view, "duplicated": True}
        return (201 if created else 200), view


def h_list_refunds(conn, m, body, q):
    family_id = int(q["family_id"]) if q.get("family_id") else None
    status = q.get("status")
    return 200, {"refunds": coursepack.list_refunds(
        conn, family_id=family_id, status=status)}


def h_get_refund(conn, m, body, q):
    return 200, coursepack.refund_json(conn, int(m.group("rid")))


def h_sync_refund(conn, m, body, q, api):
    # sync_refund 自行管理事务：调用付款服务时不持有数据库锁，
    # 等待期间其他家庭照常签到/退款。
    return 200, coursepack.sync_refund(conn, int(m.group("rid")),
                                       api.PAY_URL)


# -- 救援派工：救援队 / 装备 / 派工 / 接管 / 撤回 / 交回 ----------------------

def h_rescue_create_team(conn, m, body, q):
    with write_tx(conn):
        return 201, rescue.create_team(conn, body)


def h_rescue_list_teams(conn, m, body, q):
    with read_tx(conn):
        return 200, {"teams": rescue.list_teams(conn)}


def h_rescue_create_equipment(conn, m, body, q):
    with write_tx(conn):
        return 201, rescue.create_equipment(conn, body)


def h_rescue_list_equipment(conn, m, body, q):
    with read_tx(conn):
        return 200, {"equipment": rescue.list_equipment(conn)}


def h_rescue_get_equipment(conn, m, body, q):
    with read_tx(conn):
        return 200, rescue.equipment_json(conn, int(m.group("eid")))


def h_rescue_add_cover(conn, m, body, q):
    with write_tx(conn):
        return 201, rescue.add_cover(conn, int(m.group("eid")), body)


def h_rescue_create_dispatch(conn, m, body, q):
    with write_tx(conn):
        payload, duplicated = rescue.create_dispatch(conn, body)
    # 同请求号原样重送返回 200 + duplicated:true；首次发派工 201。
    return (200 if duplicated else 201), payload


def h_rescue_list_dispatches(conn, m, body, q):
    with read_tx(conn):
        return 200, {"dispatches": rescue.list_dispatches(
            conn, status=q.get("status"),
            order_id=int(q["order_id"]) if q.get("order_id") else None,
            team_id=int(q["team_id"]) if q.get("team_id") else None)}


def h_rescue_get_dispatch(conn, m, body, q):
    with read_tx(conn):
        return 200, {"dispatch": rescue.dispatch_json(
            conn, int(m.group("did")))}


def h_rescue_takeover(conn, m, body, q):
    with write_tx(conn):
        payload, _dup = rescue.takeover(conn, int(m.group("did")), body)
    return 200, payload


def h_rescue_withdraw(conn, m, body, q):
    with write_tx(conn):
        payload, _dup = rescue.withdraw(conn, int(m.group("did")), body)
    return 200, payload


def h_rescue_handover(conn, m, body, q):
    with write_tx(conn):
        payload, _dup = rescue.handover(conn, int(m.group("did")), body)
    return 200, payload


def h_rescue_resources(conn, m, body, q):
    with read_tx(conn):
        return 200, rescue.resource_overview(conn)


# -- admin ------------------------------------------------------------------

def h_assistance(conn, m, body, q):
    orders = []
    for o in conn.execute("SELECT * FROM orders WHERE status='active' ORDER BY id"):
        oj = domain.order_json(conn, o)
        if oj["assistance_required"]:
            live = rescue.live_dispatch_for_order(conn, o["id"])
            if live is not None:
                oj["rescue_dispatch"] = {
                    "dispatch_id": live["id"],
                    "dispatch_no": live["dispatch_no"],
                    "status": live["status"],
                    "team_id": live["team_id"]}
            orders.append(oj)
    return 200, {"count": len(orders),
                 "message": "以下训练单需要现场协助（含训练员/选手信息；"
                            "已派救援工的单带 rescue_dispatch）",
                 "orders": orders}


def h_overview(conn, m, body, q):
    def count(sql, args=()):
        return conn.execute(sql, args).fetchone()[0]
    active_faults = domain.list_faults(conn, active_only=True)
    # 救援接管已核实的旧步骤不再算普通在途指令（其正式回报若晚到仍可留存，
    # 见 rescue.maybe_accept_rescue_late_report）；派工未接管时仍计入。
    pending = domain._rows(
        conn, """SELECT i.id, i.instr_no, i.order_id, o.order_no, o.climber_code
                 FROM instructions i JOIN orders o ON o.id=i.order_id
                 WHERE i.status='pending'
                   AND NOT EXISTS (
                       SELECT 1 FROM rescue_dispatches d
                       WHERE d.source_instruction_id = i.id
                         AND d.verified_result IS NOT NULL)
                 ORDER BY i.id""")
    assisted = [o["order_no"] for o in conn.execute(
        "SELECT * FROM orders WHERE status='active'")
        if domain.order_json(conn, o)["assistance_required"]]
    return 200, {
        "counts": {
            "walls": count("SELECT COUNT(*) FROM walls"),
            "platforms": count("SELECT COUNT(*) FROM platforms"),
            "holes": count("SELECT COUNT(*) FROM holes"),
            "installations_total": count("SELECT COUNT(*) FROM installations"),
            "installations_current": count(
                "SELECT COUNT(*) FROM installations WHERE removed_at IS NULL"),
            "inspections": count("SELECT COUNT(*) FROM inspections"),
            "faults_active": count(
                "SELECT COUNT(*) FROM faults WHERE resolved_at IS NULL"),
            "routes": count("SELECT COUNT(*) FROM routes"),
            "route_versions": count("SELECT COUNT(*) FROM route_versions"),
            "orders_active": count("SELECT COUNT(*) FROM orders WHERE status='active'"),
            "orders_completed": count(
                "SELECT COUNT(*) FROM orders WHERE status='completed'"),
            "orders_cancelled": count(
                "SELECT COUNT(*) FROM orders WHERE status='cancelled'"),
            "instructions_pending": count(
                """SELECT COUNT(*) FROM instructions WHERE status='pending'
                   AND NOT EXISTS (
                       SELECT 1 FROM rescue_dispatches d
                       WHERE d.source_instruction_id=instructions.id
                         AND d.verified_result IS NOT NULL)"""),
            "rescue_verified_unreported": count(
                """SELECT COUNT(*) FROM instructions i
                   WHERE i.status='pending' AND EXISTS (
                       SELECT 1 FROM rescue_dispatches d
                       WHERE d.source_instruction_id=i.id
                         AND d.verified_result IS NOT NULL)"""),
            "modifications_applied": count(
                "SELECT COUNT(*) FROM modifications WHERE status='applied'"),
            "modifications_rejected": count(
                "SELECT COUNT(*) FROM modifications WHERE status='rejected'"),
            "sessions_total": count("SELECT COUNT(*) FROM sessions"),
            "sessions_upcoming": count(
                "SELECT COUNT(*) FROM sessions WHERE start_at > datetime('now')"),
            "appointments_booked": count(
                "SELECT COUNT(*) FROM appointments WHERE status='booked'"),
            "appointments_cancelled": count(
                "SELECT COUNT(*) FROM appointments WHERE status='cancelled'"),
            "arrangements_active": count(
                "SELECT COUNT(*) FROM arrangements WHERE status='active'"),
            "swap_sheets_pending": count(
                "SELECT COUNT(*) FROM swap_sheets WHERE status='pending'"),
            "swap_sheets_effective": count(
                "SELECT COUNT(*) FROM swap_sheets WHERE status='effective'"),
            "swap_sheets_failed": count(
                "SELECT COUNT(*) FROM swap_sheets WHERE status='failed'"),
            "checkins_total": count("SELECT COUNT(*) FROM checkins"),
            "family_accounts": count("SELECT COUNT(*) FROM family_accounts"),
            "purchase_batches": count("SELECT COUNT(*) FROM purchase_batches"),
            "session_debits": count("SELECT COUNT(*) FROM session_debits"),
            "refunds_pending": count(
                "SELECT COUNT(*) FROM refunds WHERE status='pending'"),
            "refunds_success": count(
                "SELECT COUNT(*) FROM refunds WHERE status='success'"),
            "refunds_failed": count(
                "SELECT COUNT(*) FROM refunds WHERE status='failed'"),
            "rescue_teams": count("SELECT COUNT(*) FROM rescue_teams"),
            "rescue_equipment": count("SELECT COUNT(*) FROM rescue_equipment"),
            "rescue_covers": count(
                "SELECT COUNT(*) FROM rescue_equipment_covers"),
            "rescue_dispatches_dispatched": count(
                "SELECT COUNT(*) FROM rescue_dispatches WHERE status='dispatched'"),
            "rescue_dispatches_active": count(
                "SELECT COUNT(*) FROM rescue_dispatches WHERE status='active'"),
            "rescue_dispatches_closed": count(
                "SELECT COUNT(*) FROM rescue_dispatches WHERE status='closed'"),
            "rescue_dispatches_withdrawn": count(
                "SELECT COUNT(*) FROM rescue_dispatches WHERE status='withdrawn'"),
            "rescue_dispatches_auto_closed": count(
                "SELECT COUNT(*) FROM rescue_dispatches WHERE status='auto_closed'"),
            "op_log_seq": count("SELECT COALESCE(MAX(seq),0) FROM op_log"),
        },
        "active_faults": active_faults,
        "pending_instructions": pending,
        "assistance_order_nos": assisted,
    }


def h_ops(conn, m, body, q):
    limit = min(int(q.get("limit", "100")), 1000)
    rows = domain._rows(conn,
                        "SELECT * FROM op_log ORDER BY seq DESC LIMIT ?", (limit,))
    return 200, {"total_seq": conn.execute(
        "SELECT COALESCE(MAX(seq),0) FROM op_log").fetchone()[0],
        "operations": list(reversed(rows))}


# -- route table ------------------------------------------------------------

ROUTES = [
    ("GET", r"^/$", h_index),
    ("GET", r"^/api/health$", h_health),

    ("POST", r"^/api/walls$", h_create_wall),
    ("GET", r"^/api/walls$", h_list_walls),
    ("GET", r"^/api/walls/(?P<wid>\d+)$", h_get_wall),
    ("POST", r"^/api/walls/(?P<wid>\d+)/platforms$", h_add_platform),
    ("POST", r"^/api/walls/(?P<wid>\d+)/holes$", h_add_hole),
    ("GET", r"^/api/platforms$", h_list_platforms),
    ("GET", r"^/api/holes$", h_list_holes),

    ("POST", r"^/api/routes$", h_create_route),
    ("GET", r"^/api/routes$", h_list_routes),
    ("GET", r"^/api/routes/(?P<rid>\d+)$", h_get_route),
    ("POST", r"^/api/routes/(?P<rid>\d+)/versions$", h_create_version),
    ("GET", r"^/api/route-versions/(?P<vid>\d+)$", h_get_version),

    ("POST", r"^/api/holes/(?P<hid>\d+)/install$", h_install_hold),
    ("POST", r"^/api/installations/(?P<iid>\d+)/remove$", h_remove_installation),
    ("GET", r"^/api/installations$", h_list_installations),
    ("GET", r"^/api/installations/(?P<iid>\d+)$", h_get_installation),
    ("POST", r"^/api/installations/(?P<iid>\d+)/inspections$", h_add_inspection),

    ("POST", r"^/api/faults$", h_report_fault),
    ("GET", r"^/api/faults$", h_list_faults),
    ("POST", r"^/api/faults/(?P<fid>\d+)/resolve$", h_resolve_fault),

    ("POST", r"^/api/orders$", h_create_order),
    ("GET", r"^/api/orders$", h_list_orders),
    ("GET", r"^/api/orders/(?P<oid>\d+)$", h_get_order),
    ("GET", r"^/api/orders/(?P<oid>\d+)/next$", h_order_next),
    ("POST", r"^/api/orders/(?P<oid>\d+)/claims$", h_claim),
    ("POST", r"^/api/orders/(?P<oid>\d+)/cancel$", h_cancel_order),

    ("GET", r"^/api/instructions/(?P<iid>\d+)$", h_get_instruction),
    ("POST", r"^/api/instructions/(?P<iid>\d+)/reports$", h_report),

    ("POST", r"^/api/modifications/evaluate$", h_evaluate_modification),
    ("POST", r"^/api/modifications$", h_submit_modification),
    ("GET", r"^/api/modifications$", h_list_modifications),
    ("GET", r"^/api/modifications/(?P<mid>\d+)$", h_get_modification),

    ("GET", r"^/api/assistance$", h_assistance),
    ("GET", r"^/api/overview$", h_overview),
    ("GET", r"^/api/ops$", h_ops),

    # 团体课：班次 / 团体预约 / 联组换班 / 按名单签到
    ("POST", r"^/api/sessions$", h_create_session),
    ("GET", r"^/api/sessions$", h_list_sessions),
    ("GET", r"^/api/sessions/(?P<sid>\d+)$", h_get_session),
    ("GET", r"^/api/sessions/(?P<sid>\d+)/roster$", h_session_roster),

    ("POST", r"^/api/appointments$", h_book_appointment),
    ("GET", r"^/api/appointments$", h_list_appointments),
    ("GET", r"^/api/appointments/(?P<aid>\d+)$", h_get_appointment),
    ("POST", r"^/api/appointments/(?P<aid>\d+)/cancel$", h_cancel_appointment),

    ("POST", r"^/api/swap-sheets$", h_create_swap_sheet),
    ("GET", r"^/api/swap-sheets$", h_list_swap_sheets),
    ("GET", r"^/api/swap-sheets/(?P<swid>\d+)$", h_get_swap_sheet),
    ("POST", r"^/api/swap-sheets/(?P<swid>\d+)/entries/(?P<aid>\d+)/reply$",
     h_swap_reply),

    ("POST", r"^/api/checkins$", h_checkin),
    ("GET", r"^/api/checkins$", h_list_checkins),

    # 家庭课包：家庭账户 / 购买批次 / 退款
    ("POST", r"^/api/family-accounts$", h_create_family),
    ("GET", r"^/api/family-accounts$", h_list_families),
    ("GET", r"^/api/family-accounts/(?P<fcode>[^/]+)$", h_get_family),
    ("POST", r"^/api/family-accounts/(?P<fcode>[^/]+)/batches$", h_register_batch),
    ("GET", r"^/api/batches/(?P<bid>\d+)$", h_get_batch),

    ("POST", r"^/api/refunds$", h_apply_refund),
    ("GET", r"^/api/refunds$", h_list_refunds),
    ("GET", r"^/api/refunds/(?P<rid>\d+)$", h_get_refund),
    ("POST", r"^/api/refunds/(?P<rid>\d+)/sync$", h_sync_refund),

    # 救援派工：救援队 / 按件装备与覆盖组合 / 派工与生命周期 / 资源占用
    ("POST", r"^/api/rescue/teams$", h_rescue_create_team),
    ("GET", r"^/api/rescue/teams$", h_rescue_list_teams),
    ("POST", r"^/api/rescue/equipment$", h_rescue_create_equipment),
    ("GET", r"^/api/rescue/equipment$", h_rescue_list_equipment),
    ("GET", r"^/api/rescue/equipment/(?P<eid>\d+)$", h_rescue_get_equipment),
    ("POST", r"^/api/rescue/equipment/(?P<eid>\d+)/covers$", h_rescue_add_cover),
    ("GET", r"^/api/rescue/resources$", h_rescue_resources),
    ("POST", r"^/api/rescue/dispatches$", h_rescue_create_dispatch),
    ("GET", r"^/api/rescue/dispatches$", h_rescue_list_dispatches),
    ("GET", r"^/api/rescue/dispatches/(?P<did>\d+)$", h_rescue_get_dispatch),
    ("POST", r"^/api/rescue/dispatches/(?P<did>\d+)/takeover$",
     h_rescue_takeover),
    ("POST", r"^/api/rescue/dispatches/(?P<did>\d+)/withdraw$",
     h_rescue_withdraw),
    ("POST", r"^/api/rescue/dispatches/(?P<did>\d+)/handover$",
     h_rescue_handover),
]

ROUTE_PATHS = [(method, pattern) for method, pattern, _ in ROUTES]


def make_server(db_path: str, host: str = "127.0.0.1", port: int = 0,
                pay_url: str | None = None) -> ThreadingHTTPServer:
    init_conn = init_db(db_path)
    # 重启后继续处理有效的待确认单：已到期的单立即失效、不再占位。
    with write_tx(init_conn):
        booking.sweep_expired(init_conn)
    init_conn.close()
    handler = type("BoundApiHandler", (ApiHandler,),
                   {"DB_PATH": str(db_path), "PAY_URL": pay_url})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ClimbGym local HTTP backend")
    parser.add_argument("--db", default=os.environ.get("CLIMBGYM_DB", "climbgym.db"),
                        help="SQLite 数据库路径（默认 ./climbgym.db 或 $CLIMBGYM_DB）")
    parser.add_argument("--host", default=os.environ.get("CLIMBGYM_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("CLIMBGYM_PORT", "8000")))
    parser.add_argument("--pay-url", default=os.environ.get("CLIMBGYM_PAY_URL"),
                        help="独立模拟付款服务地址，如 http://127.0.0.1:8100"
                             "（或 $CLIMBGYM_PAY_URL）；不配置则退款同步不可用")
    args = parser.parse_args(argv)

    httpd = make_server(args.db, args.host, args.port, pay_url=args.pay_url)
    host, port = httpd.server_address[:2]
    print(f"ClimbGym backend listening on http://{host}:{port}  (db={args.db})")
    print(f"模拟付款服务: {args.pay_url or '未配置（退款同步不可用）'}")
    print("API 说明见 README.md；按 Ctrl+C 停止。")
    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n shutting down ...")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
